"""HTTP + alert surface for the Binance perp pump scanner.

One process, two jobs: the scanner samples tickers in a loop, this module keeps the latest snapshot
queryable over HTTP and fires filters against every sample. Standard library only — the bot stays a
`python pumpBot.py` with no install step.

    GET  /health                     liveness, cycle count, rule/event counts
    GET  /state[?symbol=BTC]         every tracked symbol, or one
    GET  /top?by=ticks|price|rel|volume&limit=10
    GET  /filters                    the alert rules
    POST /filters   {rules:[...]} | {id,symbol,field,op,value,cooldown_s}
    DELETE /filters/<id>
    GET  /events?since=<id>&limit=200   fired alerts, oldest first, with a cursor
    GET  /stream?since=<id>          text/event-stream — each fired alert as one `data:` frame

Bind is 127.0.0.1 only unless PUMPBOT_API_HOST says otherwise. PUMPBOT_API_TOKEN, when set, is
required as `Authorization: Bearer <token>`; without it the loopback bind is the whole guard.
Filters persist in filters.json beside the script so a restart keeps them.
"""
import json
import math
import os
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_PORT = 8791
HERE = Path(__file__).resolve().parent
FILTERS = HERE / "filters.json"
TOKEN = os.getenv("PUMPBOT_API_TOKEN", "")
WEBHOOK = os.getenv("PUMPBOT_WEBHOOK", "")

# The three rules shipped on a fresh checkout. They are ordinary rules — edit or delete them over
# HTTP exactly like any other; the file is just where they live between runs.
DEFAULT_RULES = [
    {"id": "spike-1pct", "symbol": "*", "field": "price_change_pct", "op": ">=", "value": 1.0, "cooldown_s": 300,
     "note": "a symbol moved >=1% in one sample"},
    {"id": "vol-surge", "symbol": "*", "field": "volume_change_pct", "op": ">=", "value": 50.0, "cooldown_s": 300,
     "note": "base volume up >=50% between two samples"},
    {"id": "sustained", "symbol": "*", "field": "ticks", "op": ">=", "value": 3, "cooldown_s": 600,
     "note": "three consecutive moves past min_perc"},
]

OPS = {
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}

_lock = threading.Condition()
_rows = []                      # latest snapshot, one dict per symbol
_events = deque(maxlen=1000)    # fired alerts
_event_id = 0
_rules = []
_last_fired = {}                # (rule_id, symbol) -> monotonic seconds
_cycles = 0
_last_cycle = None


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _num(value):
    """Everything numeric goes through here: a NaN or a string would sort into the top list and
    read as a signal."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


# ----------------------------------------------------------------------------- rules

def load_rules():
    global _rules
    if FILTERS.exists():
        try:
            data = json.loads(FILTERS.read_text())
            _rules = [normalise_rule(r) for r in data.get("rules", []) if normalise_rule(r)]
        except Exception as exc:  # a corrupt file must not stop the scanner
            print(f"[api] filters.json unreadable ({exc}); using the defaults")
            _rules = [normalise_rule(r) for r in DEFAULT_RULES]
    else:
        _rules = [normalise_rule(r) for r in DEFAULT_RULES]
        save_rules()
    return _rules


def save_rules():
    try:
        FILTERS.write_text(json.dumps({"rules": _rules}, indent=2))
    except Exception as exc:
        print(f"[api] could not persist filters: {exc}")


def normalise_rule(rule):
    if not isinstance(rule, dict):
        return None
    field = str(rule.get("field") or "").strip()
    op = str(rule.get("op") or "").strip()
    value = _num(rule.get("value"))
    if not field or op not in OPS or value is None:
        return None
    rid = str(rule.get("id") or f"{field}-{op}-{value}").strip()[:48]
    return {
        "id": rid,
        "symbol": str(rule.get("symbol") or "*").strip().upper(),
        "field": field,
        "op": op,
        "value": value,
        "cooldown_s": max(0.0, _num(rule.get("cooldown_s")) or 0.0),
        "note": str(rule.get("note") or "")[:160],
    }


def set_rules(rules):
    global _rules
    cleaned = [normalise_rule(r) for r in rules if normalise_rule(r)]
    _rules = cleaned
    save_rules()
    return _rules


def upsert_rule(rule):
    new = normalise_rule(rule)
    if not new:
        raise ValueError("a rule needs field, op (>,>=,<,<=,==,!=) and a numeric value")
    global _rules
    _rules = [r for r in _rules if r["id"] != new["id"]] + [new]
    save_rules()
    return new


def delete_rule(rid):
    global _rules
    before = len(_rules)
    _rules = [r for r in _rules if r["id"] != rid]
    if len(_rules) == before:
        return False
    save_rules()
    return True


def _fire(rule, row, now_mono):
    """Append one event unless this (rule, symbol) pair is still cooling down."""
    key = (rule["id"], row["symbol"])
    cooldown = rule["cooldown_s"]
    last = _last_fired.get(key)
    if last is not None and cooldown > 0 and now_mono - last < cooldown:
        return None
    _last_fired[key] = now_mono
    return {
        "id": None,  # filled in by publish, under the lock
        "at": _now(),
        "rule": rule["id"],
        "note": rule["note"],
        "symbol": row["symbol"],
        "field": rule["field"],
        "op": rule["op"],
        "threshold": rule["value"],
        "value": row.get(rule["field"]),
        "last": row.get("last"),
        "price_change_pct": row.get("price_change_pct"),
        "volume_change_pct": row.get("volume_change_pct"),
        "ticks": row.get("ticks"),
    }


def evaluate(rows, now_mono=None):
    """Every rule against every matching row. Returns the events that fired (not yet published)."""
    now_mono = time.monotonic() if now_mono is None else now_mono
    fired = []
    for rule in _rules:
        for row in rows:
            if rule["symbol"] != "*" and row.get("symbol") != rule["symbol"]:
                continue
            value = _num(row.get(rule["field"]))
            if value is None:
                continue
            if OPS[rule["op"]](value, rule["value"]):
                event = _fire(rule, row, now_mono)
                if event:
                    fired.append(event)
    return fired


# ----------------------------------------------------------------------------- publish

def publish(rows, cycle=None):
    """Called once per scanner sample: swap the snapshot, evaluate rules, wake the stream clients."""
    global _rows, _cycles, _last_cycle, _event_id
    fired = evaluate(rows)
    with _lock:
        _rows = rows
        _cycles = _cycles + 1 if cycle is None else cycle
        _last_cycle = _now()
        for event in fired:
            _event_id += 1
            event["id"] = _event_id
            _events.append(event)
        if fired:
            _lock.notify_all()
    for event in fired:
        post_webhook(event)
    return fired


def post_webhook(event):
    """Best effort, in a thread: a slow listener must never stall the scan loop."""
    if not WEBHOOK:
        return

    def send():
        try:
            body = json.dumps(event).encode()
            req = urllib.request.Request(
                WEBHOOK, data=body, headers={"content-type": "application/json"}, method="POST"
            )
            urllib.request.urlopen(req, timeout=3).read()
        except Exception as exc:
            print(f"[api] webhook failed ({exc})")

    threading.Thread(target=send, daemon=True).start()


def snapshot():
    with _lock:
        return list(_rows)


def events_since(since=0, limit=200):
    with _lock:
        rows = [e for e in _events if e["id"] > since]
    return rows[: max(0, int(limit))]


def top(by="ticks", limit=10):
    field = {
        "ticks": "ticks",
        "price": "total_price_change_pct",
        "total_price": "total_price_change_pct",
        "rel": "relative_price_change_pct",
        "volume": "total_volume_change_pct",
        "change": "price_change_pct",
    }.get(by)
    if field is None:
        raise ValueError(f"unknown by={by} (ticks|price|rel|volume|change)")
    rows = [r for r in snapshot() if _num(r.get(field)) is not None]
    rows.sort(key=lambda r: abs(_num(r.get(field))), reverse=True)
    return rows[: max(1, min(int(limit), 100))]


def stats():
    with _lock:
        return {
            "ok": True,
            "at": _now(),
            "cycles": _cycles,
            "lastCycle": _last_cycle,
            "symbols": len(_rows),
            "rules": len(_rules),
            "events": len(_events),
            "nextEventId": _event_id,
            "webhook": bool(WEBHOOK),
            "auth": bool(TOKEN),
        }


# ----------------------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "pumpapi/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the scanner's log readable
        pass

    def _send(self, code, payload, ctype="application/json"):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        if not TOKEN:
            return True
        header = self.headers.get("authorization", "")
        return header.startswith("Bearer ") and header[7:].strip() == TOKEN

    def _path(self):
        raw = self.path.split("?", 1)
        query = {}
        if len(raw) > 1:
            for part in raw[1].split("&"):
                if not part:
                    continue
                k, _, v = part.partition("=")
                query[k] = v
        return raw[0].rstrip("/") or "/", query

    def do_GET(self):
        path, query = self._path()
        if path == "/health":
            return self._send(200, stats())
        if not self._authed():
            return self._send(401, {"ok": False, "error": "missing or wrong bearer token"})
        try:
            if path == "/state":
                want = (query.get("symbol") or "").strip().upper()
                rows = snapshot()
                if want:
                    rows = [r for r in rows if r["symbol"].startswith(want) or r["symbol"] == want]
                    if not rows:
                        return self._send(404, {"ok": False, "error": f"no symbol {want}"})
                return self._send(200, {"ok": True, "at": _last_cycle, "rows": rows})
            if path == "/top":
                by = query.get("by", "ticks")
                limit = _num(query.get("limit")) or 10
                return self._send(200, {"ok": True, "by": by, "rows": top(by, limit)})
            if path == "/filters":
                return self._send(200, {"ok": True, "rules": _rules})
            if path == "/events":
                since = int(_num(query.get("since")) or 0)
                limit = int(_num(query.get("limit")) or 200)
                return self._send(200, {"ok": True, "events": events_since(since, limit), "next": _event_id})
            if path == "/stream":
                return self._stream(int(_num(query.get("since")) or 0))
            return self._send(404, {"ok": False, "error": f"no route GET {path}"})
        except Exception as exc:
            return self._send(400, {"ok": False, "error": str(exc)[:300]})

    def do_POST(self):
        path, _ = self._path()
        if not self._authed():
            return self._send(401, {"ok": False, "error": "missing or wrong bearer token"})
        try:
            length = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            if path == "/filters":
                if isinstance(body, dict) and "rules" in body:
                    rules = set_rules(body["rules"])
                    return self._send(200, {"ok": True, "rules": rules})
                rule = upsert_rule(body)
                return self._send(200, {"ok": True, "rule": rule, "rules": _rules})
            return self._send(404, {"ok": False, "error": f"no route POST {path}"})
        except ValueError as exc:
            return self._send(400, {"ok": False, "error": str(exc)[:300]})
        except Exception as exc:
            return self._send(400, {"ok": False, "error": str(exc)[:300]})

    def do_DELETE(self):
        path, _ = self._path()
        if not self._authed():
            return self._send(401, {"ok": False, "error": "missing or wrong bearer token"})
        if path.startswith("/filters/"):
            rid = path.split("/", 2)[2]
            if delete_rule(rid):
                return self._send(200, {"ok": True, "rules": _rules})
            return self._send(404, {"ok": False, "error": f"no rule {rid}"})
        return self._send(404, {"ok": False, "error": f"no route DELETE {path}"})

    def _stream(self, since):
        """text/event-stream. One `data:` frame per event, a comment every 15 s so a client can tell
        a quiet market from a dead socket."""
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.send_header("connection", "keep-alive")
        self.end_headers()
        cursor = since
        try:
            self.wfile.write(b": pump scanner stream\n\n")
            self.wfile.flush()
            while True:
                with _lock:
                    fresh = [e for e in _events if e["id"] > cursor]
                    if not fresh:
                        _lock.wait(timeout=15)
                        fresh = [e for e in _events if e["id"] > cursor]
                if fresh:
                    for event in fresh:
                        cursor = event["id"]
                        self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                else:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return


def serve(port=None, host=None):
    """Start the API in daemon threads. Returns the server so a caller can shut it down."""
    port = int(port if port is not None else os.getenv("PUMPBOT_API_PORT", DEFAULT_PORT))
    if port == 0:
        return None
    host = host or os.getenv("PUMPBOT_API_HOST", "127.0.0.1")
    if not _rules:
        load_rules()
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    scope = "loopback" if host in ("127.0.0.1", "::1") else "REACHABLE FROM THE NETWORK"
    print(f"[api] http://{host}:{port} ({scope}, {len(_rules)} rules)")
    return server


# ----------------------------------------------------------------------------- self-check

def _selftest():
    import tempfile

    global FILTERS, _rules, _events, _event_id, _last_fired
    with tempfile.TemporaryDirectory() as tmp:
        FILTERS = Path(tmp) / "filters.json"
        _rules, _events, _event_id, _last_fired = [], deque(maxlen=1000), 0, {}
        load_rules()
        assert len(_rules) == 3, _rules
        assert FILTERS.exists(), "defaults must be written so they are editable"

        row = {"symbol": "BTC/USDT", "last": 100.0, "price_change_pct": 1.5, "volume_change_pct": 60.0, "ticks": 3}

        # Every rule matches at once; each fires once.
        fired = evaluate([row], now_mono=1000.0)
        assert len(fired) == 3, f"expected 3 fires, got {[e['rule'] for e in fired]}"

        # Inside the cooldown nothing fires again.
        assert evaluate([row], now_mono=1001.0) == [], "cooldown must suppress a repeat"

        # Past the 300 s cooldown the two short rules fire again, and the 600 s one still may not.
        again = {e["rule"] for e in evaluate([row], now_mono=1400.0)}
        assert again == {"spike-1pct", "vol-surge"}, f"per-rule cooldowns: {again}"
        # At 600 s the sustained rule is due as well.
        later = {e["rule"] for e in evaluate([row], now_mono=1700.0)}
        assert later == {"spike-1pct", "vol-surge", "sustained"}, f"600 s cooldown: {later}"

        # A value under every threshold is silent.
        calm = {"symbol": "ETH/USDT", "last": 10.0, "price_change_pct": 0.1, "volume_change_pct": 1.0, "ticks": 0}
        assert evaluate([calm], now_mono=2000.0) == [], "a calm symbol must not alert"

        # A NaN or a missing field is skipped, not sorted into the top list.
        broken = {"symbol": "BAD/USDT", "price_change_pct": float("nan"), "volume_change_pct": None, "ticks": None}
        assert evaluate([broken], now_mono=3000.0) == [], "a NaN must not fire"
        publish([row, calm, broken], cycle=1)
        assert stats()["symbols"] == 3
        assert len(events_since(0)) >= 3, "published events must be readable"
        assert [r["symbol"] for r in top("change", 1)] == ["BTC/USDT"], "top sorts by magnitude"
        assert "BAD/USDT" not in [r["symbol"] for r in top("change", 10)], "a NaN never ranks"

        # Rule CRUD persists.
        upsert_rule({"id": "only-eth", "symbol": "ETH/USDT", "field": "price_change_pct", "op": ">", "value": 5})
        assert any(r["id"] == "only-eth" for r in _rules)
        assert delete_rule("only-eth")
        saved = json.loads(FILTERS.read_text())
        assert not any(r["id"] == "only-eth" for r in saved["rules"]), "a delete must persist"

    print("PUMPAPI_SELFTEST_OK")


if __name__ == "__main__":
    import sys

    if "--selftest" in sys.argv:
        _selftest()
    else:
        srv = serve()
        print("PUMPAPI_READY" if srv else "api disabled (PUMPBOT_API_PORT=0)")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            srv and srv.shutdown()
