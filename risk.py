import math


# OANDA US 50:1 leverage -> 2% (0.02) initial margin requirement
OANDA_LEVERAGE = 50.0
MARGIN_SAFETY_UTILIZATION = 0.85  # Use at most 85% of available margin across open trades


def calculate_position_units(
    instrument: str,
    entry_price: float,
    stop_price: float,
    account_equity: float,
    risk_pct: float = 0.005,
    margin_available: float | None = None,
    leverage: float = OANDA_LEVERAGE,
    min_units: int = 1000,
) -> int:
    """
    Calculate exact OANDA position size in whole units with:
      1. Accurate quote-to-USD stop-loss valuation (including USD_JPY).
      2. 50x OANDA leverage margin ceiling.
      3. Multiples of 10 units so 30/30/30/10 partial exits divide cleanly.
    """
    stop_distance = abs(entry_price - stop_price)
    if entry_price <= 0 or stop_distance <= 0 or account_equity <= 0:
        return 0

    risk_usd = account_equity * risk_pct

    # 1. Exact USD loss per 1 unit if stop_price is hit
    if instrument.endswith("_USD"):
        # Quote currency is USD (EUR_USD, GBP_USD)
        usd_risk_per_unit = stop_distance
        usd_notional_per_unit = entry_price
    elif instrument.startswith("USD_"):
        # Base currency is USD (USD_JPY): convert JPY stop distance into USD
        usd_risk_per_unit = stop_distance / entry_price
        usd_notional_per_unit = 1.0
    else:
        usd_risk_per_unit = stop_distance
        usd_notional_per_unit = entry_price

    raw_risk_units = risk_usd / usd_risk_per_unit

    # 2. Enforce 50x OANDA margin ceiling
    usable_margin = margin_available if (margin_available is not None and margin_available > 0) else account_equity
    max_buying_power_usd = usable_margin * leverage * MARGIN_SAFETY_UTILIZATION
    max_margin_units = max_buying_power_usd / usd_notional_per_unit

    final_units = min(raw_risk_units, max_margin_units)

    # Round down to nearest 10 units so 30% / 30% / 30% / 10% tranches execute cleanly
    sized_units = int(math.floor(final_units / 10.0) * 10)

    if sized_units < min_units:
        return 0

    return sized_units
from dataclasses import dataclass
from typing import Tuple

# ==============================================================================
# HARD RISK & ACCOUNT LIMITS (ENFORCED IN CODE)
# ==============================================================================
STARTING_EQUITY_USD: float = 15000.00
MAX_RISK_PER_TRADE_PCT: float = 0.003     # 0.3% of current equity ($45.00 at start)
DAILY_RISK_CAP_PCT: float = 0.010         # 1.0% of 08:00 ET equity ($150.00 at start)
MAX_TRADES_PER_DAY: int = 3
DAILY_LOSS_LIMIT_PCT: float = 0.039       # 3.9% of previous day's closing balance ($585.00 at start)
MAX_DRAWDOWN_PCT: float = 0.100           # 10.0% of starting equity ($1,500.00 -> $13,500.00 floor)
BLOWN_ACCOUNT_FLOOR_USD: float = STARTING_EQUITY_USD * (1.0 - MAX_DRAWDOWN_PCT)


@dataclass
class AccountRiskState:
    starting_equity: float = STARTING_EQUITY_USD
    prev_day_close_balance: float = STARTING_EQUITY_USD
    current_equity: float = STARTING_EQUITY_USD
    day_start_equity: float = STARTING_EQUITY_USD
    trades_today: int = 0
    risk_used_today_usd: float = 0.0
    daily_halted: bool = False
    account_blown: bool = False
    halt_reason: str = ""

    def record_eod_close(self, closing_balance: float) -> None:
        """Records the end-of-day closing balance used to compute tomorrow's daily loss limit."""
        self.prev_day_close_balance = closing_balance

    def reset_new_day(self, equity_at_0800: float) -> None:
        if self.account_blown:
            return
        self.current_equity = equity_at_0800
        self.day_start_equity = equity_at_0800
        self.trades_today = 0
        self.risk_used_today_usd = 0.0
        self.daily_halted = False
        self.halt_reason = ""

    def evaluate_equity_limits(self, latest_equity: float) -> Tuple[bool, str]:
        """Checks 10% blown-account floor first, then the previous-day-balance daily loss limit."""
        self.current_equity = latest_equity

        # 1. Blown Account Check: 10% cumulative loss from starting equity ($13,500.00 floor)
        if self.current_equity <= BLOWN_ACCOUNT_FLOOR_USD:
            self.account_blown = True
            self.daily_halted = True
            self.halt_reason = (
                f"BLOWN ACCOUNT: Equity ${self.current_equity:,.2f} breached 10.0% max loss "
                f"floor (${BLOWN_ACCOUNT_FLOOR_USD:,.2f}). Account blown — reset required to start over."
            )
            return False, self.halt_reason

        # 2. Daily Loss Limit Check: DAILY_LOSS_LIMIT_PCT of previous day's closing balance.
        #    Rounded to cents so float noise (15000 * 0.039 = 585.0000000000001) can't
        #    let a loss of exactly the limit slip through.
        max_daily_loss_usd = round(self.prev_day_close_balance * DAILY_LOSS_LIMIT_PCT, 2)
        daily_pnl = round(self.current_equity - self.prev_day_close_balance, 2)
        if daily_pnl <= -max_daily_loss_usd:
            self.daily_halted = True
            self.halt_reason = (
                f"DAILY LOSS LIMIT: P&L vs prev close (${daily_pnl:,.2f}) hit -{DAILY_LOSS_LIMIT_PCT:.1%} limit "
                f"(-${max_daily_loss_usd:,.2f} on ${self.prev_day_close_balance:,.2f}). Halted for today."
            )
            return False, self.halt_reason

        return True, "OK"

    def calculate_position(
        self,
        direction: int,  # +1 for LONG, -1 for SHORT
        entry_price: float,
        range_mid: float,
        spread_px: float,
        pip_size: float,
        buffer_pips: float,
        usd_per_price_unit: float = 1.0,
        min_units: int = 1,
    ) -> Tuple[bool, int, float, float, str]:
        """
        Calculates symmetric rangeMid stop, unit size (capped at 0.3% risk), and validates
        against the 1.0% daily risk cap and 3-trade daily limit.
        Returns: (allowed, units, stop_price, risk_usd, reason)
        """
        if direction not in (1, -1):
            return False, 0, 0.0, 0.0, "Direction must be +1 (LONG) or -1 (SHORT)"

        ok, status = self.evaluate_equity_limits(self.current_equity)
        if not ok:
            return False, 0, 0.0, 0.0, status

        if self.trades_today >= MAX_TRADES_PER_DAY:
            return False, 0, 0.0, 0.0, f"Max trades per day ({MAX_TRADES_PER_DAY}) reached"

        # Stop rule: rangeMid - (spread + buffer pips) for LONG; rangeMid + (spread + buffer pips) for SHORT
        offset = spread_px + buffer_pips * pip_size
        stop_price = (range_mid - offset) if direction == 1 else (range_mid + offset)
        stop_distance = (entry_price - stop_price) if direction == 1 else (stop_price - entry_price)

        if stop_distance <= 0:
            return False, 0, stop_price, 0.0, "Invalid stop: entry price is on the wrong side of stop_price"

        loss_per_unit = stop_distance * usd_per_price_unit
        max_trade_risk_usd = self.current_equity * MAX_RISK_PER_TRADE_PCT
        units = math.floor(max_trade_risk_usd / loss_per_unit)

        if units < min_units:
            return False, 0, stop_price, 0.0, f"Calculated units ({units}) below minimum ({min_units})"

        actual_risk_usd = units * loss_per_unit
        daily_cap_usd = self.day_start_equity * DAILY_RISK_CAP_PCT

        if self.risk_used_today_usd + actual_risk_usd > daily_cap_usd + 1e-9:
            return (
                False,
                0,
                stop_price,
                actual_risk_usd,
                f"Daily risk cap (1.0% = ${daily_cap_usd:,.2f}) would be exceeded",
            )

        return True, units, stop_price, actual_risk_usd, "APPROVED"