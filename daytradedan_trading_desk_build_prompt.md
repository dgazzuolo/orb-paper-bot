# DayTradeDan Trading Desk — Paper-First Build Prompt (Index ETFs on Alpaca)

Copy everything inside the box below and use it as the build prompt.

> **Your confirmed risk rules:** long only, each trade uses at most 0.3% of the total account balance, at most 1% of the total balance used per day, at most 3 trades per day, -1% stop per trade, profit-taking in R measured from the stop loss in dollars (1R = the dollar amount lost if the stop is hit; 1R is reached when profit in dollars equals that amount): 30% of the position at 0.25R, 30% at 0.5R, 30% at 1R, and the last 10% held as a runner until 15:55 ET or until another rule closes it, everything closed by 15:55 ET (no overnight holds), a daily drawdown cap of 4% of the previous day's closing balance (4% of the starting balance on day one), and a total drawdown cap of 10% of the starting balance. Values marked **STARTING VALUE** (one position per ETF, slippage, market-mode thresholds) were accepted by you as starting values and can be adjusted by you later. Only you change them, in risk.py or settings.py.

```
You are building me a private paper-trading desk called DayTradeDan Trading Desk.
It trades US index ETFs only. I do not code. You do every step for me in plain
words, one step at a time. Show me real proof after every step and wait for my
"ok" before continuing.

══════════════════════════════════════════════════════════
GUIDING RULE: HONESTY ABOUT GUARANTEES
══════════════════════════════════════════════════════════
Mark every behavior as one of:
  [ENFORCED]    = code makes it impossible to bypass
  [BEST-EFFORT] = the desk tries, but markets, brokers or networks can defeat it
  [SIMULATED]   = paper result, not a real fill
Never invent a number. If a value did not come from a real output, write "unknown".
Never ask for my passwords or 2FA codes. Never ask me to paste an API key in chat.
Keys go only into .env on the server. Never change a risk number yourself.

══════════════════════════════════════════════════════════
THE DESK
══════════════════════════════════════════════════════════
One Python service on a small Ubuntu cloud server (2 vCPU, 4 GB RAM).
systemd restarts it after a crash. A separate watchdog script checks it every
30 seconds and pings me on Telegram if it is down. [BEST-EFFORT]
Eight modules, one job each. Modules never call each other directly.
They talk only through one queue table in desk.sqlite.

BROKER: Alpaca, PAPER account only.
  - The paper API base URL is hard-coded. On startup, the service refuses to run
    if the configured URL is anything else. [ENFORCED]
  - No live-trading key, live URL or live order code exists in this build. [ENFORCED]
  - Paper API key and secret are read from .env only and never printed or logged. [ENFORCED]

MARKET DATA: Alpaca market data API.
  - Note in the README which data feed is in use. The free feed may cover only part
    of total market volume, so volume-based signals are approximate. Label them so.
VIX: Yahoo Finance ^VIX chart data (https://finance.yahoo.com/chart/%5EVIX),
  15-minute bars. Unofficial and may be delayed. If unavailable, VIX = unknown and
  market mode is CAREFUL at best. [BEST-EFFORT]
ECONOMIC CALENDAR: Forex Factory (https://www.forexfactory.com/calendar), read from
  its public weekly JSON export, filtered to USD high-impact events. Cached, fetched
  at most about once an hour, no retry loops. If blocked or unreadable, GUARD G05
  kills every setup (safe default). [BEST-EFFORT]

INSTRUMENTS (watchlist in settings.py):
  Tradable:      SPY, QQQ, IWM, DIA
  Breadth only:  XLK, XLF, XLV, XLY, XLP, XLE, XLI, XLB, XLU, XLRE, XLC (never traded)
Direction: LONG ONLY in this version. No shorting, no options, no margin,
no leverage. [ENFORCED]

TRADING HOURS (US Eastern Time, from Alpaca's market clock and calendar):
  - Regular session only, 09:30–16:00 ET. No pre-market or after-hours orders. [ENFORCED]
  - No new entries before 09:35 or after 15:45 ET. (settings.py)
  - FLATTEN_TIME = 15:55 ET: every open position is closed. No overnight holds. [BEST-EFFORT]
  - Holidays and early closes come from Alpaca's calendar. If the calendar can't be
    read, the desk opens nothing that day.

══════════════════════════════════════════════════════════
THE 8 MODULES
══════════════════════════════════════════════════════════

1 SCOUT — finds setups
  Every 60 seconds during the session, checks each tradable ETF on 5-minute bars.
  Flags a setup when ALL of these are true:
    - Price is above the high of the first 30 minutes of the session (opening range)
    - 5-min volume ≥ 1.5× that ETF's 20-day average volume for the same time of day
    - Price is above the session VWAP
  Writes flags to the queue. Never trades. Never writes to an order table. [ENFORCED]
  Also computes MARKET MODE every 60 seconds (see below).

2 GUARD — kills bad setups
  Runs these 8 checks on every flag. Any failed check OR any unknown value = KILL.
  Every kill is logged to the graveyard with the check, the observed value, and a timestamp.
    G01  Market is open (Alpaca clock)
    G02  ETF is not halted and is tradable (Alpaca asset status)
    G03  Bid-ask spread ≤ 0.05% of price (latest quote)
    G04  Quote is fresh: latest quote ≤ 5 seconds old
    G05  No high-impact economic release within 30 minutes before or after now
         (CPI, PPI, jobs report, FOMC decision and press conference, GDP).
         Calendar source: Forex Factory (settings.py). If it can't be read = KILL.
    G06  Time is inside the entry window (09:35–15:45 ET)
    G07  Market mode is not STAND DOWN
    G08  Order would not break any limit in risk.py (size per trade, open positions,
         capital used today, trades today, buying power, daily drawdown,
         total drawdown, loss streak)

3 SNIPER — the only module that sends orders
  Sends orders only to the Alpaca PAPER account. [ENFORCED]
  Entry: marketable limit order, limit = ask × (1 + MAX_SLIPPAGE_PCT).
  If not filled within 3 seconds: cancel. Before treating it as cancelled, confirm
  the order status with Alpaca to catch partial or late fills. [BEST-EFFORT]
  As soon as a fill is confirmed, place the protective stop as a real stop order
  at the broker. [BEST-EFFORT: a fast move or gap can fill a stop worse than its price]
  Every order and every fill is reconciled against Alpaca's records after a restart,
  so a crash never creates a duplicate order. [ENFORCED]
  Alpaca's paper fills are idealized, so the desk ALSO logs its own estimated
  slippage and fees next to each fill, labeled [SIMULATED].

4 BREADTH — replaces WHALE (there is no public live whale data for stocks)
  Every 60 seconds, counts how many of the 11 sector ETFs trade above their own
  session VWAP. Writes the count to the queue. Never triggers a trade alone.

5 TRIP — position monitor
  Checks every open position every 5 seconds (poll interval in settings.py).
  Writes an EXIT signal to the queue for SNIPER when any of these is true:
    T01  Market mode turns STAND DOWN
    T02  Price falls back below session VWAP AND below the opening-range high
    T03  No fresh quote for 30 seconds (stale data)
    T04  ETF halted
    T05  Time reaches FLATTEN_TIME
  The broker-side stop stays in place the whole time as the backstop.

6 BANKER — profit-taking (values set by me, in risk.py)
  R is measured from the STOP LOSS, in DOLLARS (set by me):
    1R (risk $) = quantity × (actual entry fill price − initial stop price)
                = the dollars I lose if the stop is hit.
    A tier at k R is reached when the position's profit in dollars = k × 1R.
    Target price = entry fill + k × (entry fill − initial stop price),
    rounded UP to the cent. R is fixed at entry from the ACTUAL fill and ACTUAL
    stop; later stop moves (breakeven/trailing) do not change it.
  All percentages are of the ORIGINAL entry size, not the remaining size.
  Tier 1: sell 30% at 0.25R (profit $ = ¼ of risk $) → move stop to entry price (breakeven)
  Tier 2: sell 30% at 0.5R  (profit $ = ½ of risk $) → stop trails 0.50% below the highest price
                                        since entry
  Tier 3: sell 30% at 1R    (profit $ = risk $)    → trailing stop stays on the rest
  Runner: the last 10% stays open until FLATTEN_TIME (15:55 ET), or until another
          rule closes it first: the trailing/broker stop, a TRIP exit, the kill
          switch, or STAND DOWN.
  Stop management applies to everything still open, including the 10% runner:
  breakeven after tier 1; trailing 0.50% below the highest price after tier 2.
  Shares: FRACTIONAL (my Alpaca paper account has Fractional Trading ON).
    Quantities round DOWN to 6 decimals; any leftover stays in the runner.
    Fractional orders are DAY orders (fine: everything closes by 15:55 ET).
  Fractions + runner must add up to exactly 100%; risk.py refuses to load if not.
    [ENFORCED]
  Profit-taking orders are placed at the broker as limit orders. [BEST-EFFORT]
  Every stop change cancels and replaces the broker stop and confirms the new one
  is live before logging success.

7 PULSE — news sentiment
  Scores 0.0–1.0 from market news headlines (Alpaca news API, or another source set
  in settings.py). Contributes at most 10% of the score. Never triggers a trade alone.
  If the source is unavailable, pulse = 0.5 (neutral) and the log says "unknown". [ENFORCED]

8 BOSS — reports and veto
  Holds NO broker keys. Has no code path to place, change or cancel orders. [ENFORCED]
  Talks to me on Telegram using the bot token in .env.
  Accepts commands only from my Telegram user ID (set in settings.py). Commands from
  any other ID are logged and ignored. [ENFORCED]
  Allowed commands: /status, /pause, /resume, /skip <symbol>, /kill, restart
  /kill and /pause write a flag to desk.sqlite; SNIPER and risk.py act on it.

══════════════════════════════════════════════════════════
THE 5D SCORE
══════════════════════════════════════════════════════════
Fire only when score ≥ 0.75 AND GUARD returned PASS.

score = 0.25 × setup + 0.25 × volume + 0.20 × speed + 0.20 × breadth + 0.10 × pulse

Every input is mapped to 0.0–1.0 and capped at both ends:
  setup:   (price − opening-range high) ÷ ATR(14, 5-min bars)
           0 ATR = 0.0, ≥ 0.5 ATR = 1.0, linear
  volume:  5-min volume ÷ 20-day average for the same time of day
           1.0× = 0.0, ≥ 3.0× = 1.0, linear
  speed:   15-minute return ÷ ATR(14, 5-min bars) expressed in %
           0 = 0.0, ≥ 1.0 = 1.0, linear; negative = 0.0
  breadth: sector ETFs above VWAP, out of 11
           ≤ 5 = 0.0, ≥ 10 = 1.0, linear
  pulse:   from PULSE (0.0–1.0)
Log one reason for every FILL, every KILL and every SKIP.
SKIP = passed GUARD but scored below 0.75. Every log row stores all 5 inputs.

══════════════════════════════════════════════════════════
HARD LIMITS (constants in risk.py — only I change them)
══════════════════════════════════════════════════════════
MAX_POSITION_PCT      = 0.003   # one trade uses at most 0.3% of total balance (set by me)
MAX_DAILY_CAPITAL_PCT = 0.01    # all trades in one day together ≤ 1% of total balance (set by me)
MAX_OPEN_POSITIONS    = 3       # kept from original
ONE_POSITION_PER_ETF  = True    # never two open trades in the same ETF  (STARTING VALUE)
STOP_LOSS_PCT         = 0.010   # initial stop -1.0% from entry           (set by me)
R (risk $)            = qty × (entry fill − initial stop)  # 1R = profit $ equal to stop-loss $ (set by me)
USE_FRACTIONAL_SHARES = True    # Alpaca paper account has fractional trading ON
TAKE_PROFIT_TIERS_R   = (0.25, 0.50, 1.00)  # targets at +0.25R, +0.5R, +1R  (set by me)
TAKE_PROFIT_FRACTIONS = (0.30, 0.30, 0.30)  # 30% of ORIGINAL size at each   (set by me)
RUNNER_FRACTION       = 0.10    # last 10% held until 15:55 ET or another exit (set by me)
TRAIL_STOP_PCT        = 0.005   # after tier 2: trail 0.50% below highest price (kept)
# sanity check: sum(TAKE_PROFIT_FRACTIONS) + RUNNER_FRACTION must equal 1.00
MAX_SLIPPAGE_PCT      = 0.0010  # entry limit at most 0.10% above ask     (STARTING VALUE)
DAILY_DRAWDOWN_PCT    = 0.04    # -4% of PREVIOUS day's closing balance = kill switch (set by me)
FIRST_DAY_DRAWDOWN_PCT= 0.04    # day one: -4% of STARTING balance = kill switch      (set by me)
MAX_TOTAL_DRAWDOWN_PCT= 0.10    # equity at or below 90% of STARTING balance = full stop (set by me)
STARTING_BALANCE      = <recorded once, at the first session, from the Alpaca paper account>
LOSS_STREAK_COUNT     = 3       # 3 losing trades in a row ...             (kept)
LOSS_STREAK_PAUSE_S   = 1800    # ... = 30-minute pause                    (kept)
MAX_TRADES_PER_DAY    = 3       # at most 3 trades per day                (set by me)
FLATTEN_TIME          = 15:55 ET  # everything closed, no overnight holds  (set by me)

DRAWDOWN RULES:
  - Previous day's balance = account equity at the 16:00 ET close of the previous
    trading day, recorded by the desk and checked against Alpaca's reported equity.
  - On day one there is no previous close, so the daily cap is 4% of STARTING_BALANCE.
  - STARTING_BALANCE is written once, at the first session, and never changes unless
    I edit it in risk.py. [ENFORCED]
  - Both drawdowns count open (unrealized) losses as well as closed ones, and are
    checked every 5 seconds and after every fill.
  - Daily cap hit  → kill switch; no new trades until the next trading day AND I send
    "restart".
  - Total cap hit  → kill switch AND permanent halt. "restart" does NOT resume trading.
    The desk stays halted until I personally change risk.py. [ENFORCED]
  - GUARD G08 blocks any entry whose -1% stop, if hit, would push equity past either
    cap. [ENFORCED]
A stop is a target, not a guaranteed maximum loss, and a drawdown cap can be
overshot by a fast move or a gap before positions close. [BEST-EFFORT]

ACCOUNT RULES TO RESPECT:
  - Pattern day-trader rules and settlement rules depend on account type and current
    regulations. Before any future live version, check the current rules with the
    broker. The paper desk logs how many day trades it makes per rolling 5 days so
    I can see whether it would be affected.

══════════════════════════════════════════════════════════
MARKET MODE (computed by SCOUT every 60 seconds)
══════════════════════════════════════════════════════════
Inputs: SPY 1-hour change (Alpaca), and VIX level (Yahoo Finance ^VIX, settings.py).
  ARMED:      VIX < 20 AND SPY 1h change > -1.0%   → normal limits
  CAREFUL:    VIX 20–30 OR SPY 1h ≤ -1.0%          → MAX_POSITION_PCT drops to 0.0015 (half)
  STAND DOWN: VIX > 30 OR SPY 1h ≤ -2.0%           → nothing opens; stops tighten to -0.5%
  If VIX is unknown, the desk uses CAREFUL at best. [ENFORCED]
  (all thresholds are STARTING VALUES, adjustable by me)
BOSS tells me every time the mode changes.

══════════════════════════════════════════════════════════
HUMAN LOCK
══════════════════════════════════════════════════════════
Any order I submit by hand through Telegram goes through GUARD and risk.py exactly
like the desk's own setups. If GUARD kills it, BOSS blocks it and tells me which
check failed. [ENFORCED]
Lock window: the whole regular session by default (settings.py).
The lock can only be turned off in settings.py. Never from chat or Telegram. [ENFORCED]

══════════════════════════════════════════════════════════
KILL SWITCH
══════════════════════════════════════════════════════════
Triggered by: daily drawdown cap, total drawdown cap, /kill from my Telegram ID, KILL_SWITCH=1 in
desk.sqlite, or an unhandled error inside risk.py.
On trigger:
  1. SNIPER stops accepting new entries immediately. [ENFORCED]
  2. All open orders are cancelled and all positions closed at market through the
     broker. [BEST-EFFORT: target under 3 seconds; not guaranteed if the broker or
     network is slow, or the market is closed or halted]
  3. BOSS sends "KILL SWITCH ACTIVE" with the reason and the result of each close.
  4. The desk stays HALTED until I send exactly: restart
     (after the total drawdown cap, "restart" is refused; only a change in risk.py
     by me can resume)
If the main service has crashed, the watchdog (a separate process) runs the same
cancel-and-close steps using its own paper key. [BEST-EFFORT]

══════════════════════════════════════════════════════════
GRAVEYARD + LESSONS
══════════════════════════════════════════════════════════
Every GUARD kill is saved: symbol, check, observed value, time, market mode.
Every losing trade writes one lesson: what happened, and one new check that would
have blocked it. Lessons can only ADD blocking checks. They never relax one. [ENFORCED]
New lesson-checks are proposed to me on Telegram and switched on only after I reply "ok".

══════════════════════════════════════════════════════════
PAPER PHASE
══════════════════════════════════════════════════════════
Real prices, Alpaca paper orders, plus the desk's own [SIMULATED] slippage and fees.
Paper equity: whatever the Alpaca paper account shows (I set it in Alpaca).
Minimum before any live discussion: 10 clean trading sessions.
A clean session = no crash, no data gap over 60 seconds during the session, no
unreconciled order, ledger delivered on time.
BOSS sends a ledger at 16:30 ET every trading day:
  - Setups flagged, killed (by check), skipped, fired
  - Each trade: entry, exits, P&L, the reason it fired
  - Daily P&L vs. simply holding SPY the same day
  - Kill-switch events, mode changes, lessons proposed
  - Rolling 5-day day-trade count
And a weekly summary every Friday comparing three things over the same period:
  (a) the desk's trades, (b) the same setups with NO score filter, (c) buying and
  holding SPY. This shows whether the score adds anything.

══════════════════════════════════════════════════════════
GOING LIVE (NOT part of this build)
══════════════════════════════════════════════════════════
Live trading is locked out of this build. [ENFORCED]
A live version would be a separate, later build after I review the paper results.
Its only activation phrase would be: go live, max $X
It would repeat the amount back and ask once more. Anything else = stay on paper.

══════════════════════════════════════════════════════════
NEVER, IN ANY VERSION
══════════════════════════════════════════════════════════
- No code that withdraws or transfers money out of the brokerage account.
- No printing, logging or echoing of any key, token or secret.
- No risk-limit changes from Telegram or chat.
- No broker key, order path or cancel path inside BOSS.
- No kill-switch changes anywhere except risk.py.

══════════════════════════════════════════════════════════
BUILD ORDER — show real proof after each step and wait for my "ok"
══════════════════════════════════════════════════════════
STEP 1:  Project setup, .env with Alpaca PAPER keys (I enter them myself), and a
         connection check showing the paper-URL guard, paper account status, market
         clock, a live ^VIX reading and this week's USD high-impact events.
         (Cloud server + systemd come in STEP 11.)
STEP 2:  desk.sqlite schema with queue, orders, fills, logs, graveyard, lessons.
STEP 3:  SCOUT + market mode. Show real flags and the current mode from live data.
STEP 4:  GUARD. Run it on today's flags and show the pass/kill log with values.
STEP 5:  risk.py with every limit, plus tests proving each limit blocks an order.
STEP 6:  SNIPER on paper. Show one real paper order, its fill, and the broker stop.
STEP 7:  TRIP and BANKER. Show a paper trade's tiers and stop moves.
STEP 8:  BREADTH and PULSE. Show their live values.
STEP 9:  The 5D score. Show one scored setup with all five inputs.
STEP 10: BOSS on Telegram: commands, ID check, test ledger.
STEP 11: Kill switch, human lock, systemd restart, watchdog, crash-recovery test.
STEP 12: Run 10 paper sessions. Review each daily ledger and the weekly summary
         with me before anything else changes.
```

## What changed from the Solana version

| Part | Solana desk | Index desk |
|---|---|---|
| Market | New Solana tokens, 24/7 | SPY, QQQ, IWM, DIA, regular US hours |
| Execution | Swap transactions from a burner wallet | Alpaca paper orders; real broker-side stops |
| GUARD | 13 rug-pull checks | 8 market-condition checks (hours, halts, spread, data freshness, economic calendar) |
| WHALE | Top on-chain wallets | BREADTH: sector ETFs above VWAP |
| PULSE | Social hype | News headline sentiment |
| Market mode | SOL 1-hour move | VIX plus SPY 1-hour move |
| Risk numbers | -5% stop, +25/60/120% targets, -15% daily | 0.3% of balance per trade, 1% per day, max 3 trades/day, -1% stop, take 30%/30%/30% at 0.25R/0.5R/1R + 10% runner, -4% daily (vs. previous close), -10% total (vs. starting balance) |
| Overnight | Always on | Flat by 15:55 ET, no overnight holds |
| Paper phase | 3 clean nights | 10 clean sessions plus a with/without-filter comparison |

## Decisions (confirmed by Dan)

1. **Name.** "DayTradeDan Trading Desk" — confirmed.
2. **Long only.** Confirmed. No shorting, options, margin or leverage in version 1.
3. **No overnight holds.** Confirmed. Everything is closed by 15:55 ET (America/New_York).
4. **Sizing.** Each trade uses at most 0.3% of the total balance; at most 1% of the total balance is used per day; at most 3 trades per day.
5. **Starting values.** One position per ETF, slippage and the market-mode thresholds are starting values, not tested ones. You can adjust them later in risk.py / settings.py.
6. **Data sources.** VIX from Yahoo Finance ^VIX (unofficial, may be delayed; unknown → CAREFUL at best). Economic calendar from Forex Factory, USD high-impact events (unreadable → GUARD kills every setup).
7. **Total drawdown = permanent halt.** Hitting -10% of the starting balance stops the desk until you edit risk.py yourself; a Telegram "restart" won't bring it back.
