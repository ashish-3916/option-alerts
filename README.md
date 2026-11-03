# OptionsRec

Option **suggestions** for Indian markets on top of Zerodha Kite Connect, with a local dashboard, a paper-trading simulator and a backtester.

> **This app never places, modifies or cancels a real order.** It sends alerts, simulates paper trades and replays history. You decide and trade yourself, at your own risk. Nothing here is investment advice, and backtest results are not a prediction.

It watches **NIFTY, BANKNIFTY, SENSEX** (NSE/BSE) and **GOLD, SILVER, CRUDEOIL** (MCX), turns live ticks into candles, runs three strategies on every closed candle, and suggests the matching at-the-money option.

Each strategy runs on **5-minute and 1-minute candles at the same time**. Every combination (a "lane") has its own suggestions and its own paper account, shown as tabs on the Suggestions and Paper trading pages. Lanes are keyed `bbrsi`, `st2` (5-minute) and `bbrsi@1`, `st2@1` (1-minute); the indicator settings are the same on both sizes, so on 1-minute candles they cover a shorter stretch of time.

## What you get

| Page | What it shows |
|---|---|
| **Suggestions** (`/`) | Alerts, one section per strategy. Click a row for contract, premium, levels and a mini chart. |
| **Live charts** (`/chart`) | Candles per index with Bollinger Bands, Supertrend lines and support/resistance. |
| **Paper trading** (`/paper`) | Simulated accounts, one per strategy: open positions, equity curve, closed trades, skipped alerts, side-by-side comparison. |
| **Backtesting** (`/backtest`) | Last 7 days on 5-minute candles, per strategy. |
| **Strategy setup** (`/strategy`) | The rules and your current settings, in plain language. |

Alerts also go to a desktop notification, and to Telegram if you configure it.

## The two strategies

**Strategy 1: Bollinger + RSI** (mean reversion, 5-minute candles)
- Buy a **CE** when a candle closes below the lower Bollinger Band(20, 2) and RSI(14) is below 30. Buy a **PE** when it closes above the upper band and RSI is above 70.
- Only the first candle of an excursion counts. A trend filter (read on the candle before the setup) keeps you from fading a trend: on 5-minute candles both Supertrend(13, 2) and (13, 4) must agree with the trade (CE needs both green, PE both red); on 1-minute candles both Supertrend(10, 2) and (10, 3) must agree. Another candle size would use the single Supertrend(10, 3) (`ST_PERIOD`, `ST_MULT`).
- Optional confirmation: the first 1-minute candle after the setup must be green (CE) or red (PE). Off by default.
- Every alert carries a stop and a target (the middle band), on the index price, plus estimated option levels.

**Strategy 2: Dual Supertrend** (trend following)
- Supertrend(13, 2) and Supertrend(13, 4). Both green: buy a **CE**. Both red: buy a **PE**. Colours differ: **exit** the position, or do nothing if there is none.
- It acts only when the state *changes*. No fixed stop or target; the signal is the exit.

**Strategy 3: Dual Supertrend, fast** is Strategy 2 with faster lines: fast Supertrend(7, 2) and slow Supertrend(10, 3). Same rules, own alerts, own paper account, own backtest (`python -m optalerts.backtest_st2 --strategy st3`). Settings: `ST3_FAST_PERIOD`, `ST3_FAST_MULT`, `ST3_SLOW_PERIOD`, `ST3_SLOW_MULT`; turn off with `STRATEGY_ST3=0`.

**All strategies**
- **No new suggestions in the first and last 10 minutes** of each session (`NO_TRADE_MINUTES`). Exits are never held back.
- Alerts, paper accounts and backtests are kept separate per strategy, and alerts and paper accounts also per candle size.
- After a restart the engine picks up a Strategy 2 position it left open earlier the same day, so its exit still fires.

## Setup

Requires Python 3.9+ and a [Kite Connect](https://developers.kite.trade/apps) app (API key and secret).

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
pip install -e .            # makes `python -m optalerts...` work from anywhere

cp .env.example .env        # then fill in KITE_API_KEY and KITE_API_SECRET
```

`.env` holds your secrets and is git-ignored. Never commit it or paste it anywhere.

## Running

Run these in two terminals, from the project folder, with the venv active:

```bash
python -m optalerts.main    # the live engine: ticks -> candles -> alerts -> paper trades
python -m optalerts.web     # the dashboard at http://localhost:8000  (--port to change)
```

**Daily login.** Kite access tokens expire at about 6 AM. On the first run of the day the engine prints a login URL. Open it, log in, and paste the full redirect URL (or just the `request_token`) back into the terminal. The token is cached in `.token.json` (git-ignored) for the rest of the day.

The dashboard only reads the database, and it is bound to `localhost`. It caches the HTML at start-up, so restart it after editing a page.

## Cheat sheet

Everything is run from the project folder with the virtual environment active.

```bash
cd ~/Desktop/option-alerts
. .venv/bin/activate
```

**Start the engine** (alerts, paper trades, 5-min and 1-min candles). Use `-u` so its messages appear in the log straight away:

```bash
nohup python -u -m optalerts.main > /tmp/engine.log 2>&1 &     # in the background
python -u -m optalerts.main                                     # or in the foreground (Ctrl+C stops it)
```

**Stop the engine:** `pkill -f optalerts.main` (open paper positions and alerts are saved and picked up again on the next start).

**Start / stop the dashboard** (http://localhost:8000; restart it after editing a page or `.env`):

```bash
nohup python -m optalerts.web > /tmp/web.log 2>&1 &
pkill -f optalerts.web
```

**Check what is running / watch the log:**

```bash
pgrep -fl "optalerts"            # engine and dashboard processes
tail -f /tmp/engine.log          # live engine messages (Ctrl+C leaves the engine running)
```

**Daily login (the token):**
- Kite tokens expire every day at about **06:00 AM**. Log in once each morning before the engine needs data.
- The engine asks for it when it starts: it prints a login URL, you open it, log in, and paste the full redirect URL (or just the `request_token`) back. If you started it in the background there is nobody to paste into, so log in first:

```bash
python -m optalerts.auth '<redirect URL or request_token>'      # caches the token in .token.json until 06:00 tomorrow
```

- The engine does not refresh its own token. If it is left running past 06:00 it will stop getting data, so stop it in the evening and start it fresh after the morning login. Backtests also need today's login.

**Backtests (need today's login):**

```bash
python -m optalerts.backtest     --days 7 --lots 2 --candle-minutes 5     # Strategy 1 (try 3 or 1 too)
python -m optalerts.backtest_st2 --days 7 --lots 2 --candle-minutes 5     # Strategy 2
python -m optalerts.backtest_st2_points --index NIFTY --days 365          # a year, in index points (feeds the Trade charts)
```

**Tests:** `python -m pytest -q`

**Starting fresh** (back up first; both keep the database file itself):

```bash
sqlite3 data/signals.db ".backup 'data/signals.backup.db'"
sqlite3 data/signals.db "delete from paper_trades; delete from signals;"
```

### If the engine was not running (restart, crash, laptop asleep)

Strategies 2 and 3 catch up on their own, with no flags needed. On start-up the engine replays today's candles through the same rules
and, for anything that happened while it was down, records the alert and paper trade labelled **caught up**, priced at that candle's
historical option price: a position still open is picked up (so its exit fires), and trades that began and ended during the gap are
recorded. If the laptop sleeps or the feed drops while running, the missed candles are fetched from Kite on the next tick and run through
the strategies the same way. Strategy 1 (Bollinger + RSI) signals missed this way are only logged, because their stop and target are stale.
Positions never carry over a day.

To start fresh and rebuild today's trades from the candles (after clearing the trades): `python -u -m optalerts.main --replay-from 08:00`.

## Backtesting

Backtests need today's Kite login and use the last 7 days of 5-minute data. Results are saved to `data/` and shown on the Backtesting page.

```bash
python -m optalerts.backtest     --days 7 --lots 2 --candle-minutes 5   # Strategy 1 (compares the four filter variants)
python -m optalerts.backtest_st2 --days 7 --lots 2                      # Strategy 2
```

What a backtest leaves out: brokerage, taxes, slippage and liquidity. Setups with no option price are skipped. Seven days is one market phase, so treat the numbers as a sanity check, not as evidence.

## Paper trading

Every alert opens a **simulated** position in the suggested option, filled at the live price made 0.5% worse. Each strategy has its own account.

- Strategy 1 exits at its stop or target, watched on the index price. Strategy 2 exits on its signal.
- Everything is squared off 5 minutes before the close. Positions are stored in SQLite and survive a restart; a position left from an earlier day is closed at its last known price.
- Charges: flat ₹20 per order. Taxes and exchange fees are **not** modelled, so real results would be worse.
- An alert is recorded as *skipped* when there is no contract or price, the index already has a position, it is too close to the close, or the cash would not cover it.

## Configuration

All settings live in `.env` (see `.env.example` for every option and its default). The main ones:

| Setting | Default | Meaning |
|---|---|---|
| `UNDERLYINGS` | all six | Which markets to watch. |
| `CANDLE_MINUTES` | 5 | Strategy candle size. |
| `SUPERTREND` / `ST_PERIOD` / `ST_MULT` | on / 10 / 3 | Strategy 1 trend filter. |
| `CONFIRM_CANDLE` / `CONFIRM_MINUTES` | off / 1 | Strategy 1 confirmation candle. |
| `STRATEGY_ST2`, `ST2_PERIOD`, `ST2_FAST_MULT`, `ST2_SLOW_MULT` | on / 13 / 2 / 4 | Strategy 2. |
| `NO_TRADE_MINUTES` | 10 | No new suggestions this close to the open or close. |
| `PAPER_TRADING`, `PAPER_CAPITAL`, `PAPER_LOTS` | on / 10,00,000 / 2 | Paper account. |
| `PAPER_SLIPPAGE_PCT`, `PAPER_BROKERAGE`, `PAPER_SQUAREOFF_MINUTES` | 0.5 / 20 / 5 | Paper fills and costs. |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | empty | Optional Telegram alerts. |

Restart the engine and the dashboard after changing `.env`.

## Commodities (MCX): please read

- MCX options are options on a **futures** contract. The engine streams the future that expires on or after the nearest option expiry.
- Kite lists every MCX `lot_size` as 1, so the rupee value per lot comes from multipliers set in `src/optalerts/config.py`: **GOLD 100, SILVER 30, CRUDEOIL 100**. These are my reading of the contract specs. **Verify them with Zerodha**; paper and backtest rupee amounts scale directly with them.
- Session hours in `config.py` are MCX 09:00 to 23:30. MCX closes at 23:55 when US daylight saving is off (as since 1 Nov 2026), so check and adjust this, otherwise ticks from 23:30 are ignored and paper positions are squared off early.
- Check MCX option exercise and expiry rules with Zerodha before relying on any commodity suggestion.

## Project layout

```
src/optalerts/
  main.py           live engine (ticks -> candles -> strategies -> alerts, paper trades)
  strategy.py       Strategy 1: Bollinger + RSI, Supertrend filter, confirmation candle
  strategy_st2.py   Strategy 2: dual Supertrend state machine
  levels.py         stop / target and estimated option levels
  candles.py        tick-to-candle builder
  indicators.py     Bollinger, RSI, Supertrend
  instruments.py    contract and underlying lookup, ATM option picking
  paper.py          paper-trading engine and payloads
  backtest.py       Strategy 1 backtest (four filter variants)
  backtest_st2.py   Strategy 2 backtest
  store.py          SQLite storage (signals, candles, paper trades)
  web.py            local dashboard (read-only, localhost)
  auth.py           daily Kite login
  notifier.py       desktop and Telegram alerts
  static/           dashboard pages and theme
tests/              pytest suite
data/               SQLite database and backtest results (git-ignored)
```

## Tests

```bash
python -m pytest -q
```

## Behaviours worth knowing

- Only **closed** candles are evaluated, never the one still forming.
- Alerts are per index and can fire together or not at all. Quiet hours are normal.
- After a restart the engine does not re-alert for candles it already handled; each alert is de-duplicated by strategy, index, candle and side.
- Ticks outside the session are ignored, so after-hours price repeats never become candles.
- Option levels shown in rupees are **estimates** (assumed delta 0.5, no time decay), not guarantees.
