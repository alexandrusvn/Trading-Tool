# Trading Tool V1.0 — Higher-Timeframe Market Notifier

Personal, read-only intraday market-monitoring assistant built with Python, FastAPI, and MetaTrader 5.

## Purpose
- Monitors higher-timeframe structure and points of interest (`W1`, `D1`, `H4`, `H1`).
- Detects active `H1`/`H4` Fair Value Gaps, session liquidity ranges, and key daily/weekly levels.
- Sends real-time Telegram notifications with market context and an objective checklist so discretionary analysis can be performed on `M15`, `M5`, and `M3`.
- **Read-only by design:** never places, modifies, or automates live trades.

## Usage & License
This repository is public for reading, downloading, and running locally. Modification and redistribution are not permitted (see `LICENSE`).
