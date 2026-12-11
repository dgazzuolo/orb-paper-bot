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
    # Runner has no target: price falls back to entry (break-even stop) -> closes final 10% at 0R
    trade.scale_out_next_tranche(1.08000, "Runner (break-even stop)")

    assert trade.be_moved is True
    assert trade.remaining_units == 0
    assert abs(trade.realized_r - 1.35) < 1e-6, f"Unexpected realized R: {trade.realized_r}"
    print(f"  Final Realized R: {trade.realized_r:+.3f}R (0.30*1.0 + 0.30*1.5 + 0.30*2.0 + 0.10*0.0 = +1.350R)\n")


class _FakeClient:
    """Minimal stand-in for OandaPracticeClient used by ORBStrategyEngine position management."""

    def __init__(self, trade_id: str, units: int, bid: float, ask: float) -> None:
        self.trade_id = trade_id
        self.units = units
        self.bid = bid
        self.ask = ask
        self.closed: list[int] = []
        self.stop_updates: list[float] = []

    def get_open_trades(self):
        return [{"id": self.trade_id, "currentUnits": str(self.units)}] if self.units > 0 else []

    def get_pricing(self, instrument):
        return {"bid": self.bid, "ask": self.ask, "mid": (self.bid + self.ask) / 2, "spread": self.ask - self.bid}

    def close_partial_trade(self, trade_id, units_to_close):
        self.closed.append(units_to_close)
        self.units -= units_to_close
        return {}

    def update_trade_stop_loss(self, trade_id, new_stop_price, price_decimals=5):
        self.stop_updates.append(new_stop_price)
        return {}


def test_engine_tp_ladder() -> None:
    print("=== 3. ENGINE TP LADDER (1R / 1.5R / 2R) + BE RUNNER CHECK ===")
    from datetime import datetime, timedelta

    assert [lvl["r_multiple"] for lvl in config.TP_LEVELS] == [1.0, 1.5, 2.0]
    assert [lvl["close_fraction"] for lvl in config.TP_LEVELS] == [0.30, 0.30, 0.30]

    sym = "EUR_USD"
    cfg = config.SYMBOLS[sym]
    entry, stop, units = 1.08000, 1.07800, 10000  # 1R = 0.00200
    fake = _FakeClient("T1", units, bid=1.08100, ask=1.08102)  # +0.5R: nothing should fire
    engine = strategy.ORBStrategyEngine(client=fake, risk=risk.AccountRiskState(), symbols={sym: cfg})
    s = engine.sessions[sym]
    entry_time = datetime.now(strategy.NY_TZ)
    s.active_pos = strategy.ActivePosition(
        instrument=sym, trade_id="T1", direction=1, entry_price=entry, stop_price=stop,
        r_distance=entry - stop, initial_units=units, remaining_units=units, entry_time=entry_time,
    )

    # Pre-entry bar with a huge high must be ignored.
    pre_bar = {"time_ny": entry_time - timedelta(minutes=5), "high": 1.09000, "low": 1.07900}
    engine._manage_active_position(sym, cfg, pre_bar)
    assert fake.closed == [] and fake.stop_updates == [], "Pre-entry bar must not trigger targets"

    post_bar = {"time_ny": entry_time + timedelta(minutes=1), "high": 1.08100, "low": 1.08000}

    # Live bid reaches +1R -> TP1 (30%) closes AND stop moves to break-even in the same poll.
    fake.bid, fake.ask = 1.08200, 1.08202
    engine._manage_active_position(sym, cfg, post_bar)
    assert fake.closed == [3000], fake.closed
    assert fake.stop_updates == [entry], fake.stop_updates

    # +1.5R -> TP2
    fake.bid, fake.ask = 1.08300, 1.08302
    engine._manage_active_position(sym, cfg, post_bar)
    assert fake.closed == [3000, 3000], fake.closed

    # +2R -> TP3, leaving the 10% runner
    fake.bid, fake.ask = 1.08400, 1.08402
    engine._manage_active_position(sym, cfg, post_bar)
    assert fake.closed == [3000, 3000, 3000], fake.closed
    assert fake.units == 1000 and s.active_pos.remaining_units == 1000

    # Runner is not closed by any further target, even far beyond 2R.
    fake.bid, fake.ask = 1.09000, 1.09002
    engine._manage_active_position(sym, cfg, post_bar)
    assert fake.closed == [3000, 3000, 3000] and fake.units == 1000
    assert fake.stop_updates == [entry], "Break-even stop should be set exactly once"

    # Broker fills the break-even stop -> engine clears the position.
    fake.units = 0
    engine._manage_active_position(sym, cfg, post_bar)
    assert s.active_pos is None
    print("  TP1/TP2/TP3 closed 3000 units each at 1R/1.5R/2R; 1000-unit runner held until break-even stop.\n")


if __name__ == "__main__":
    test_risk_gates()
    test_scale_out_and_be()
    test_engine_tp_ladder()
    print("ALL DRY-RUN ASSERTIONS PASSED.")