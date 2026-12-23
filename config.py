from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass(frozen=True)
class SymbolConfig:
    instrument: str           # e.g., "EUR_USD"
    pip_size: float           # 0.0001 for most FX, 0.01 for JPY pairs
    price_decimals: int       # 5 for most FX, 3 for JPY pairs
    buffer_pips: float = 3.0  # Pine Script default: 3.0 pips
    min_units: int = 1        # OANDA supports 1-unit precision


SYMBOLS: Dict[str, SymbolConfig] = {
    "EUR_USD": SymbolConfig(instrument="EUR_USD", pip_size=0.0001, price_decimals=5, buffer_pips=3.0),
    "GBP_USD": SymbolConfig(instrument="GBP_USD", pip_size=0.0001, price_decimals=5, buffer_pips=3.0),
    "USD_JPY": SymbolConfig(instrument="USD_JPY", pip_size=0.01, price_decimals=3, buffer_pips=3.0),
    # Other USD majors
    "AUD_USD": SymbolConfig(instrument="AUD_USD", pip_size=0.0001, price_decimals=5, buffer_pips=3.0),
    "NZD_USD": SymbolConfig(instrument="NZD_USD", pip_size=0.0001, price_decimals=5, buffer_pips=3.0),
    "USD_CAD": SymbolConfig(instrument="USD_CAD", pip_size=0.0001, price_decimals=5, buffer_pips=3.0),
    "USD_CHF": SymbolConfig(instrument="USD_CHF", pip_size=0.0001, price_decimals=5, buffer_pips=3.0),
    # EUR crosses (no USD leg: position size uses a live quote->USD conversion rate)
    "EUR_GBP": SymbolConfig(instrument="EUR_GBP", pip_size=0.0001, price_decimals=5, buffer_pips=3.0),
    "EUR_JPY": SymbolConfig(instrument="EUR_JPY", pip_size=0.01, price_decimals=3, buffer_pips=3.0),
    # GBP cross
    "GBP_JPY": SymbolConfig(instrument="GBP_JPY", pip_size=0.01, price_decimals=3, buffer_pips=3.0),
}
# The web HUD shows every pair listed here, in this order (keys 1-9, then 0, select them).

# Session & Strategy Timing (America/New_York)
TIMEZONE = "America/New_York"
RANGE_START_HHMM = "08:00"
RANGE_END_HHMM = "09:30"
BREAKOUT_CLOSE_HHMM = "09:45"
CONFIRM_CLOSE_HHMM = "09:50"
CONF_BARS = 1
LAST_ENTRY_HHMM = "11:00"
EOD_FLATTEN_HHMM = "15:55"
DIRECTION = "BOTH"  # "BOTH", "LONG_ONLY", or "SHORT_ONLY"

# London-direction filter: take a 09:45 breakout only if it agrees with the move since
# the London open (the first 15m bar at/after LONDON_OPEN_HHMM ET today): longs only
# when the breakout close is above that bar's open, shorts only when below.
LONDON_FILTER_ENABLED = True
LONDON_OPEN_HHMM = "03:00"

# Ranked entries: pairs that confirm at 09:50 are ranked by breakout strength (how far
# the confirmation close is beyond the range edge, as a fraction of the range height)
# and entered strongest first, instead of in SYMBOLS order.
# A pair is skipped if it would put more than this many trades on the same currency in
# the same direction (1 = e.g. only one trade that is short USD).
MAX_TRADES_PER_CURRENCY_DIRECTION = 1
# Wait up to this long after the 09:50 confirmation close for every pair to report
# before ranking (normally ranking happens within one poll, once no pair is undecided).
RANKING_WAIT_SECONDS = 90

# Spread cost limit: skip an entry when the live spread is more than this fraction of 1R
# (the distance from entry to stop). 0.05 = 5%. None disables it. A skipped pair doesn't
# use up a currency slot or one of the day's trades.
# Why: a 2020-2026 replay showed no edge before costs, so the spread was the whole loss.
# The limit brought ORB CLASSIC to about break-even; it does not create a profit.
MAX_SPREAD_FRACTION_OF_R: Optional[float] = 0.05

# Partial Take-Profit Ladder: 30% @ +1R, 30% @ +1.5R, 30% @ +2R.
# The 10% runner has no target: it closes when the break-even stop is hit or at EOD flatten.
TP_LEVELS = [
    {"r_multiple": 1.00, "close_fraction": 0.30},
    {"r_multiple": 1.50, "close_fraction": 0.30},
    {"r_multiple": 2.00, "close_fraction": 0.30},
]
RUNNER_FRACTION = 0.10

# Variable Break-Even Trigger (in R-multiples; set to 0.25, 0.60, 1.00, or None to disable)
BE_TRIGGER_R: float = 1.00

# News Blackout Windows (ET HH:MM strings)
NEWS_BLACKOUT_TIMES: List[str] = []
NEWS_BLACKOUT_WINDOW_MINS = 5

# Spoken name for the trade alerts on the Linux PC speakers (trade_alerts.py)
BOT_SPOKEN_NAME = "Orb classic"
