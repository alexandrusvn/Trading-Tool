# Trading Tool V1.0 — Higher-Timeframe Market Notifier

A personal, **read-only** intraday market-monitoring assistant built with Python, FastAPI, SQLite, and MetaTrader 5.

Trading Tool eliminates the need to watch charts continuously throughout the day. It monitors higher-timeframe structure (`W1`, `D1`, `H4`, `H1`), detects key points of interest (`H1`/`H4` Fair Value Gaps and session liquidity sweeps), and sends real-time Telegram notifications with structured market context so you can perform discretionary entry analysis on `M15`, `M5`, and `M3`.

> **Read-Only by Design:** This application never places, modifies, or automates live trades. Every notification is an invitation to review the chart—not a buy or sell signal.

---

## Key Features

- **Multi-Asset Watchlist:** Monitors `EURUSD`, `GBPUSD`, `XAUUSD`, `NQ` (`USTEC` CFD), and `ES` (`US500` CFD) with configurable broker symbol mappings and asset toggles.
- **DST-Safe Timezone Engine:** Uses `UTC` internally, `America/New_York` for ICT session windows (London Killzone `02:00–05:00 NY`, New York Morning `07:00–12:00 NY`), and `Europe/Rome` for all user-facing timestamps.
- **Higher-Timeframe Context (`W1`, `D1`, `H4`, `H1`):** Separates provisional forming candle direction from confirmed closed-candle market structure (`BOS`, `MSS`, `CHoCH`, confirmed 3-bar swing pivots) and calculates Discount / Equilibrium / Premium range positions.
- **Real-Time Alerts & Deduplication:**
  - **H1 & H4 Fair Value Gaps:** Tracks untouched, approaching, partially mitigated, CE reached, fully mitigated, and invalidated zones, bundling overlapping `H1 + H4` touches into a single `HIGH` priority alert.
  - **Liquidity Sweeps & Reclaims:** Detects confirmed closed-`M5` sweeps and reclaims of **Asian High/Low**, **London High/Low**, and **PDH/PDL**.
  - **Persistent State:** SQLite persistence prevents duplicate notifications while price remains inside a zone or after restarting the bot.
- **Telegram Notifications & Controls:** Clean emoji checklist (`✅` / `❌` / `⏳` / `⚪`), TradingView chart button, and authenticated inline buttons (**Acknowledge**, **Snooze 30m**, **Watch Level**, **Mute Asset**).
- **Liquid Glass Dashboard (`/trading-tool`):** Responsive FastAPI + WebSocket web interface with live TradingView Lightweight Charts (`H4`, `H1`, `M15`, `M5`, `M3`), FVG/liquidity overlays, custom horizontal levels, and a manual discretionary trade journal.

---

## Project Structure

```text
Trading-Tool/
├── main.py                    # Entry point (--mode all | scanner | api)
├── requirements.txt           # Python dependencies
├── .env.example               # Environment variable template
├── config/                    # YAML configs (assets, sessions, alert rules) & settings loader
├── core/                      # Data models & DST-safe UTC/NY/Rome clock
├── data/                      # Read-only MT5 adapter, correlated Mock simulator, candle cache
├── analysis/                  # Candle context, market structure, FVGs, liquidity sweeps & checklist
├── monitoring/                # Live tick scanner, touch detector, deduplication, PID lock
├── notifications/             # Telegram formatter, retry sender & authenticated callback poller
├── storage/                   # Thread-safe SQLite database & migrations
├── news/                      # Future economic news interface (disabled in V1.0)
├── api/                       # FastAPI REST endpoints & WebSocket server
├── web/                       # Liquid Glass dashboard (trading_tool.html)
└── tests/                     # Automated pytest suite
```

---

## Prerequisites

- **Python 3.11 or 3.12**
- **Windows + MetaTrader 5 Demo** (required only for live `mt5` mode; **Mock Mode** runs on Windows, macOS, or Linux without MT5 or Telegram credentials)

---

## Quick Start (Offline Mock Mode)

You can install, test, and preview the full dashboard without any API keys or MetaTrader 5 connection:

1. **Clone the repository:**
   ```bash
   git clone https://github.com/alexandrusvn/Trading-Tool.git
   cd Trading-Tool
   ```

2. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

3. **Run the automated test suite:**
   ```bash
   python -m pytest -v
   ```
   All 7 tests (DST transitions, candle context, market structure conflicts, FVG invalidation, overlap deduplication, restart recovery, and M5 liquidity-sweep detection) should pass.

4. **Start the bot in Mock Mode:**
   ```bash
   python main.py --mode all --provider mock
   ```

5. **Open the dashboard:**
   Visit **`http://127.0.0.1:8000/trading-tool`** in your browser.

---

## Live Setup (MetaTrader 5 Demo + Telegram)

### 1. Create Your Telegram Bot & Get Your Chat ID
1. Open Telegram, message **`@BotFather`**, send `/newbot`, and copy the **Bot API Token**.
2. Open your new bot's chat in Telegram and press **Start** (or send `hi`).
3. Message **`@userinfobot`** in Telegram and press **Start** to get your personal numeric **Chat ID** (`Id: ...`).

### 2. Configure `.env`
Copy `.env.example` to `.env` (this file is ignored by Git and must never be committed):

```cmd
copy .env.example .env
```

Edit `.env` with your credentials (make sure there are **no spaces after `=`**):

```ini
DATA_PROVIDER=mt5
BROKER_TZ_MODE=NY_PLUS_7
BROKER_FIXED_UTC_OFFSET=2

TELEGRAM_BOT_TOKEN=your_bot_token_here
TELEGRAM_CHAT_ID=your_personal_chat_id_here
TELEGRAM_ALLOWED_CHAT_IDS=your_personal_chat_id_here

TRADING_TOOL_API_KEY=your_private_passphrase
DISPLAY_TIMEZONE=Europe/Rome
SCAN_INTERVAL_SECONDS=1.0
STALE_DATA_SECONDS=90

NEWS_ENABLED=false
DB_PATH=data_store/trading_tool.sqlite
LOG_LEVEL=INFO
```

### 3. Prepare MetaTrader 5 Demo
1. Open **MetaTrader 5** on Windows and log in to your **Demo** account.
2. Press **`Ctrl+M`** (Market Watch) → right-click → **Show All** so `EURUSD`, `GBPUSD`, `XAUUSD`, `USTEC`, and `US500` are active.
3. Keep **Algo Trading** turned **OFF** for extra safety.

### 4. Run Trading Tool on Live MT5 Data
From Windows Command Prompt (`cmd.exe`) or PowerShell:

```cmd
python main.py --mode all --provider mt5
```

- Open **`http://127.0.0.1:8000/trading-tool`**.
- Click **API Key** in the top-right header, enter your `TRADING_TOOL_API_KEY`, and click **Send Test Alert** to verify Telegram delivery.

---

## Run Modes

| Command | Description |
| :--- | :--- |
| `python main.py --mode all --provider mt5` | Runs both the background market scanner and the web dashboard together. |
| `python main.py --mode scanner --provider mt5` | Runs **only** the background scanner and Telegram alerts (no web server). |
| `python main.py --mode api --provider mt5` | Runs **only** the FastAPI dashboard and REST/WebSocket endpoints. |
| `python main.py --mode all --provider mock` | Runs the full stack offline using correlated simulated market data. |

---

## Usage & License

This repository is public for reading, downloading, and running locally for personal, non-commercial use. Modification, redistribution, and commercial use are not permitted without prior written permission (see `LICENSE`).