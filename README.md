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

## Requirements

- Python 3.8+
- CCXT (4.5.x)
- Termcolor
- python-dotenv
- python-socks (SOCKS5 proxy support)

## License

This project is licensed under the MIT License. See the [LICENSE](LICENSE) file for details.
