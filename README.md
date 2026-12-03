# Pump Bot for Binance USDⓈ-M Perps

A Python-based pump scanner for Binance USDⓈ-M perpetual futures, built on the CCXT library. It
polls every linear perp each cycle, tracks per-symbol price and volume deltas, and prints the top
movers by tick count, total price change, relative price change and total volume change, with
clickable links to each symbol's Binance futures page.

Public data only — no API key, and the bot never trades.

## Screenshot

![Screenshot](screenshots/screenshot1.png)

## Proxy requirement

Binance blocks this host directly (HTTP 451, geo-block), so **every market-data call goes through a
SOCKS5 proxy**. The default is `socks5h://127.0.0.1:1080`; override with `PUMPBOT_PROXY`:

```bash
export PUMPBOT_PROXY=socks5h://127.0.0.1:1080   # scheme required, socks5h = remote DNS
```

Without the proxy nothing connects. `python-socks` must be installed for ccxt to honour the
`socksProxy` option.

## How to Run

1. Clone this repository:
   ```bash
   https://github.com/bpawnzZ/MEXC-Pump-Bot.git
   ```

2. Navigate to the project directory:
   ```bash
   cd MEXC-Pump-Bot
   ```

3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

4. Run the bot:
   ```bash
   python pumpBot.py
   ```

5. Self-check — takes two samples ~2 s apart, prints `Processed N USDT perp tickers, M groups
   formed` plus any groups, and exits 0:
   ```bash
   python pumpBot.py --once
   ```

Continuous mode sleeps 10 seconds between cycles. A group only forms when a symbol moves more than
`min_perc` (0.05%) on **both** price and volume versus the previous sample — which is why `--once`
takes two samples rather than one: a first sample has nothing to compare against.

## Configuration

Constants at the top of `pumpBot.py`:

| Name | Meaning |
|---|---|
| `show_only_pair` | Settlement asset filter (`USDT`) |
| `show_limit` | Entries per group |
| `min_perc` | Minimum percentage change for price and volume |

## Query API (agents, scripts, CandleDesk)

Running the scanner also starts a small HTTP surface — standard library only, no extra install. It
publishes the same snapshot the terminal prints, and evaluates **filters** against every sample so a
condition can fire an alert instead of waiting for a human to read the log.

```
GET  /health                        cycles, symbol/rule/event counts, whether a webhook is set
GET  /state[?symbol=BTC]            one row per tracked symbol (or a prefix / exact match)
GET  /top?by=ticks|price|rel|volume&limit=10
GET  /filters                       the alert rules
POST /filters                       replace all rules: {"rules":[...]}
POST /filters                       add/replace one:  {"id":"x","symbol":"*","field":"price_change_pct","op":">=","value":1.0,"cooldown_s":300}
DELETE /filters/<id>
GET  /events?since=<id>&limit=200   fired alerts, oldest first, with a cursor
GET  /stream?since=<id>             text/event-stream — one `data:` frame per fired alert
```

Each `/state` row:

```json
{"symbol":"BTC/USDT","at":"2026-12-03T05:05:16","last":58509.9,"prev":58509.9,"open":60092.2,
 "price_change_pct":0.0,"volume_change_pct":0.0,"volume":172270.498,"ticks":0,
 "total_price_change_pct":0.0,"relative_price_change_pct":0.0,"total_volume_change_pct":0.0}
```

`price_change_pct` / `volume_change_pct` are the move since the previous sample; `ticks` and the
`total_*` fields are the running group (0 until the symbol has tripped `min_perc`). Fields usable in
a filter: any of the numeric ones above.

Three rules ship on a fresh checkout — a >=1% move, a >=50% volume surge, and three consecutive
moves — each with a per-symbol cooldown, so a symbol that keeps moving does not spam:

```bash
# what is moving right now
curl -s 'http://127.0.0.1:8791/top?by=price&limit=5' | jq '.rows[] | {symbol, total_price_change_pct}'

# ask for something else: alert me on a 3% 1-sample move, per symbol, every 10 minutes
curl -s -X POST http://127.0.0.1:8791/filters -H 'content-type: application/json' \
  -d '{"id":"big-move","symbol":"*","field":"price_change_pct","op":">=","value":3,"cooldown_s":600}'

# one symbol only
curl -s -X POST http://127.0.0.1:8791/filters -H 'content-type: application/json' \
  -d '{"id":"btc-tick","symbol":"BTC/USDT","field":"ticks","op":">=","value":2,"cooldown_s":60}'

# poll for alerts since a cursor
curl -s 'http://127.0.0.1:8791/events?since=0&limit=20' | jq '.events[] | {rule, symbol, value}'

# or consume the stream
curl -sN http://127.0.0.1:8791/stream | while read -r line; do echo "${line#data: }"; done
```

Rules persist in `filters.json` beside the script (runtime state, gitignored). Env:

| Variable | Default | Meaning |
|---|---|---|
| `PUMPBOT_API_PORT` | `8791` | HTTP port; `0` disables the API |
| `PUMPBOT_API_HOST` | `127.0.0.1` | bind address — loopback unless you say otherwise |
| `PUMPBOT_API_TOKEN` | *(unset)* | when set, requires `Authorization: Bearer <token>` |
| `PUMPBOT_WEBHOOK` | *(unset)* | POST each fired alert here (best effort, in a thread) |

`--no-api` runs the scanner without the HTTP surface.

## Requirements

- Python 3.8+
- CCXT (4.5.x)
- Termcolor
- python-dotenv
- python-socks (SOCKS5 proxy support)

## License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.
