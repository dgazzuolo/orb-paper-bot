from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import config  # noqa: E402
import risk    # noqa: E402
import strategy  # noqa: E402

from dataclasses import dataclass, field


@dataclass
class SimulatedTrade:
    symbol: str
    side: str  # "BUY" or "SELL"
    entry: float
    stop: float
    total_units: int
    daily_loss_cap_r: float = 2.0
    max_open_trades: int = 3
    be_trigger_r: float = 1.0
    be_buffer_r: float = 0.05
    scale_weights: tuple[float, float, float, float] = (0.30, 0.30, 0.30, 0.10)

    remaining_units: int = field(init=False)
    realized_r: float = 0.0
    be_moved: bool = False
    current_stop: float = field(init=False)
    tranches_closed: int = 0

    def __post_init__(self) -> None:
        self.remaining_units = self.total_units
        self.current_stop = self.stop

    @property
    def risk_per_unit(self) -> float:
        return abs(self.entry - self.stop)

    def r_multiple_at(self, price: float) -> float:
        if self.risk_per_unit == 0:
            return 0.0
        if self.side == "BUY":
            return (price - self.entry) / self.risk_per_unit
        return (self.entry - price) / self.risk_per_unit

    def check_variable_breakeven(self, price: float) -> None:
        r_now = self.r_multiple_at(price)
        if not self.be_moved and r_now >= self.be_trigger_r:
            buffer_dist = self.be_buffer_r * self.risk_per_unit
            if self.side == "BUY":
                self.current_stop = self.entry + buffer_dist
            else:
                self.current_stop = self.entry - buffer_dist
            self.be_moved = True
            print(
                f"  [BE TRIGGERED @ +{r_now:.2f}R] Stop moved from {self.stop:.5f} "
                f"-> {self.current_stop:.5f} (+{self.be_buffer_r:.2f}R lock)"
            )

    def scale_out_next_tranche(self, exit_price: float, label: str) -> None:
        self.check_variable_breakeven(exit_price)
        if self.tranches_closed >= len(self.scale_weights) or self.remaining_units <= 0:
            print(f"  [SKIP {label}] No remaining tranches to close.")
            return

        weight = self.scale_weights[self.tranches_closed]
        # Close proportional units from the original position size; cap at remaining
        units_to_close = min(self.remaining_units, max(1, round(self.total_units * weight)))
        if self.tranches_closed == len(self.scale_weights) - 1:
            units_to_close = self.remaining_units

        r_at_exit = self.r_multiple_at(exit_price)
        tranche_share_of_total = units_to_close / self.total_units
        tranche_r = tranche_share_of_total * r_at_exit

        self.remaining_units -= units_to_close
        self.realized_r += tranche_r
        self.tranches_closed += 1

        print(
            f"  [SCALE {self.tranches_closed}/4 - {label} @ {exit_price:.5f}] "
            f"Closed {units_to_close} units ({weight*100:.0f}%) at +{r_at_exit:.2f}R "
            f"| +{tranche_r:.3f}R realized | Remaining: {self.remaining_units} units "
            f"| Cumulative R: {self.realized_r:+.3f}R"
        )


def test_risk_gates() -> None:
    print("=== 1. RISK LIMIT GATES CHECK ===")
    daily_realized_r = -2.0
    open_trades = 3
    max_open_trades = 3
    daily_loss_cap_r = -2.0

    can_open_at_cap = (daily_realized_r > daily_loss_cap_r) and (open_trades < max_open_trades)
    print(f"  Daily R: {daily_realized_r:+.2f}R | Cap: {daily_loss_cap_r:+.2f}R | Open: {open_trades}/{max_open_trades}")
    print(f"  New trade allowed? {can_open_at_cap} (Expected: False)")
    assert can_open_at_cap is False

    daily_realized_r_ok = -1.0
    open_trades_ok = 1
    can_open_now = (daily_realized_r_ok > daily_loss_cap_r) and (open_trades_ok < max_open_trades)
    print(f"  Daily R: {daily_realized_r_ok:+.2f}R | Cap: {daily_loss_cap_r:+.2f}R | Open: {open_trades_ok}/{max_open_trades}")
    print(f"  New trade allowed? {can_open_now} (Expected: True)\n")
    assert can_open_now is True


def test_scale_out_and_be() -> None:
    print("=== 2. 30/30/30/10 SCALE-OUT & VARIABLE BREAK-EVEN CHECK ===")
    # BUY EUR_USD: Entry 1.08000, Stop 1.07800 (risk = 0.00200 / 20 pips), 10,000 units
    trade = SimulatedTrade(
        symbol="EUR_USD",
        side="BUY",
        entry=1.08000,
        stop=1.07800,
        total_units=10000,
        be_trigger_r=1.0,
        be_buffer_r=0.05,
    )
    print(f"  Opened {trade.side} {trade.symbol} | Entry: {trade.entry:.5f} | Stop: {trade.stop:.5f} | Units: {trade.total_units}")

    # Price reaches +1.0R (1.08200) -> triggers variable BE, then takes first 30%
    trade.scale_out_next_tranche(1.08200, "TP1 (+1.0R)")
    # Price reaches +1.5R (1.08300) -> takes second 30%
    trade.scale_out_next_tranche(1.08300, "TP2 (+1.5R)")
    # Price reaches +2.0R (1.08400) -> takes third 30%
    trade.scale_out_next_tranche(1.08400, "TP3 (+2.0R)")
    # Runner hits +3.0R (1.08600) -> closes final 10%
    trade.scale_out_next_tranche(1.08600, "Runner (+3.0R)")

    assert trade.be_moved is True
    assert trade.remaining_units == 0
    assert abs(trade.realized_r - 1.65) < 1e-6, f"Unexpected realized R: {trade.realized_r}"
    print(f"  Final Realized R: {trade.realized_r:+.3f}R (0.30*1.0 + 0.30*1.5 + 0.30*2.0 + 0.10*3.0 = +1.650R)\n")


if __name__ == "__main__":
    test_risk_gates()
    test_scale_out_and_be()
    print("ALL DRY-RUN ASSERTIONS PASSED.")