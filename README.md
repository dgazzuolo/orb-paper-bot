# Opening Range Breakout (ORB) Paper Trading Bot — OANDA v20 Practice

Automated paper-trading engine implementing a **15-minute Opening Range Breakout + 5-minute Confirmation** strategy on OANDA's v20 Practice API, with strict risk controls, partial profit scale-outs, SQLite state persistence, and daily email summaries.

## Strategy & Risk Rules
- **Instruments (`SYMBOLS` in `config.py`):** EUR_USD, GBP_USD, USD_JPY, AUD_USD, NZD_USD, USD_CAD, USD_CHF, EUR_GBP, EUR_JPY, GBP_JPY. The web HUD shows every pair listed there (keys 1–9, then 0 for the 10th). The daily trade limit and risk cap are shared across all pairs; when several confirm at once, the strongest breakout is entered first (see Ranked entries).
- **Session Window (`America/New_York`):**
  - **08:00–09:30 ET:** Builds Opening Range (`rangeHi`, `rangeLo`, `rangeMid`) from 15m candle closes.
  - **09:45 ET:** Evaluates 15m breakout close above `rangeHi` (Long) or below `rangeLo` (Short).
  - **09:50 ET:** Confirms on the first 5m candle closing beyond the breakout level (subject to `11:00 ET` entry cutoff and news blackout filter).
  - **15:55 ET:** Flattens all open positions and emails a daily summary.
- **London-direction filter (`LONDON_FILTER_ENABLED`):** a 09:45 breakout is taken only if it agrees with the move since the London open (first 15m bar at/after `03:00 ET`): longs need the breakout close above that bar's open, shorts below it.
- **Ranked entries:** pairs that confirm at 09:50 are entered strongest breakout first (confirmation close beyond the range edge ÷ range height), not in `SYMBOLS` order. A pair is skipped if it would put more than `MAX_TRADES_PER_CURRENCY_DIRECTION` (1) trades on the same currency in the same direction, e.g. a second "short USD" trade.
- **Spread limit:** an entry is skipped if the live spread is more than `MAX_SPREAD_FRACTION_OF_R` (5%) of 1R. The skipped pair doesn't use a currency slot or a daily trade.
- **Stop-Loss:** `rangeMid ± (spread + buffer pips)`.
- **Profit Taking & Runner:**
  - Close **30%** at **+1.00R**
  - Close **30%** at **+1.50R**
  - Close **30%** at **+2.00R**
  - Leave **10% runner** open with no target; it closes at the break-even stop (moved to entry at +1R) or the `15:55 ET` flatten, whichever comes first.
  - Adjustable break-even stop trigger (`BE_TRIGGER_R` in `config.py`).
- **Hard Risk Guardrails (`risk.py`):**
  - **Max Risk Per Trade:** `0.3%` of current equity
  - **Daily Risk Cap:** `1.0%` of `08:00 ET` starting balance (max 3 trades/day)
  - **Daily Loss Limit:** `3.9%` of previous day's closing balance, checked against live equity (incl. open trades) every poll; on breach all trades are closed and trading halts for the day
  - **Blown Account Kill Switch:** `10.0%` cumulative loss from `$15,000.00` starting equity (`$13,500.00` floor) — halts the bot until reset with `--reset-account`.

## Local Setup & Verification
1. Copy `.env.example` to `.env` and fill in your OANDA practice token, account ID, and Gmail App Password.
2. Install dependencies:
   ```bash
   python -m venv .venv
   source .venv/bin/activate   # Windows: .venv\Scripts\activate
   pip install -r requirements.txt