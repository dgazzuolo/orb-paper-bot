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


def test_pair_state_persistence_and_restore() -> None:
    print("=== 4. LIVE PAIR STATE -> bot_state.db -> RESTORE / HUD CHECK ===")
    import sqlite3
    from datetime import datetime
    import bot_state_store as store

    sym = "EUR_USD"
    cfg = config.SYMBOLS[sym]
    now = datetime.now(strategy.NY_TZ)
    today = now.strftime("%Y-%m-%d")

    # Engine mid-trade: range locked, long breakout, TP1 hit, stop at BE
    fake = _FakeClient("T9", 7000, bid=1.08250, ask=1.08252)
    engine = strategy.ORBStrategyEngine(client=fake, risk=risk.AccountRiskState(), symbols={sym: cfg})
    s = engine.sessions[sym]
    s.session_date, s.state = today, 5
    s.range_hi, s.range_lo, s.bk_dir, s.bk_close = 1.07950, 1.07750, 1, 1.07980
    s.pos_status = "OPEN"
    s.active_pos = strategy.ActivePosition(
        instrument=sym, trade_id="T9", direction=1, entry_price=1.08000, stop_price=1.08000,
        r_distance=0.00200, initial_units=10000, remaining_units=7000,
        tp_hits=[True, False, False], moved_to_be=True, entry_time=now,
    )
    s.events.append(f"[{now.strftime('%Y-%m-%d %H:%M:%S')} ET] [{sym}] TP1 hit")

    conn = sqlite3.connect(":memory:")
    store.init_pair_state_table(conn)
    store.save_pair_states(conn, [engine.snapshot(sym)])
    saved = store.load_pair_states(conn)
    row = saved[sym]
    assert row["pos_status"] == "OPEN" and row["trade_id"] == "T9"
    assert [t["hit"] for t in row["targets"]] == [True, False, False]
    assert abs(row["targets"][2]["price"] - 1.08400) < 1e-9
    assert row["moved_to_be"] is True and not store.is_stale(row)

    # Restart while trade still open at OANDA -> position re-attached and keeps managing
    engine2 = strategy.ORBStrategyEngine(client=fake, risk=risk.AccountRiskState(), symbols={sym: cfg})
    engine2.restore(saved, today)
    s2 = engine2.sessions[sym]
    assert s2.active_pos is not None and s2.active_pos.tp_hits == [True, False, False]
    assert s2.state == 5 and s2.range_hi == 1.07950
    fake.bid, fake.ask = 1.08300, 1.08302  # +1.5R after restart -> TP2 must still fire
    post_bar = {"time_ny": now, "high": 1.08250, "low": 1.08200}
    engine2._manage_active_position(sym, cfg, post_bar)
    assert fake.closed == [3000], fake.closed

    # Restart after the trade was stopped out while offline -> shown as closed, not re-attached
    fake.units = 0
    engine3 = strategy.ORBStrategyEngine(client=fake, risk=risk.AccountRiskState(), symbols={sym: cfg})
    engine3.restore(saved, today)
    assert engine3.sessions[sym].active_pos is None
    assert engine3.sessions[sym].pos_status == "CLOSED"

    # Yesterday's row must not be restored
    old = dict(row, session_date="2000-01-01")
    engine4 = strategy.ORBStrategyEngine(client=fake, risk=risk.AccountRiskState(), symbols={sym: cfg})
    engine4.restore({sym: old}, today)
    assert engine4.sessions[sym].state == 0 and engine4.sessions[sym].active_pos is None

    # HUD overlays the bot's range/breakout over its own calculation
    import web_hud
    market = {
        "instrument": sym, "decimals": 5, "pricing": {"bid": 1.0825, "ask": 1.0825, "mid": 1.0825, "spread": 0.0},
        "orb_high": 1.1, "orb_low": 1.0, "orb_date": today, "orb_avg_pips": 20.0, "candles": [],
        "orb_quality": "PENDING", "proximity_pct": 0.0,
    }
    m = web_hud.apply_bot_state(market, row, now)
    assert m["range_source"] == "BOT" and m["orb_high"] == 1.07950 and m["orb_low"] == 1.07750
    assert m["breakout_active"] is True and m["bot_live"] is True
    assert web_hud.describe_pair_status(m) == "LONG OPEN TP1/3 BE"
    m_off = web_hud.apply_bot_state(market, None, now)
    assert m_off["range_source"] == "HUD CALC" and m_off["orb_high"] == 1.1
    print("  Saved -> reloaded -> restored open trade (TP2 still fired after restart); HUD shows bot range.\n")


def test_all_pairs_usd_risk() -> None:
    print("=== 5. ALL PAIRS: QUOTE->USD CONVERSION & 0.3% RISK SIZING CHECK ===")
    from broker_oanda import OandaPracticeClient

    # Mid prices for every pair the bot can need (OANDA has no JPY_USD / CHF_USD / CAD_USD)
    mids = {
        "EUR_USD": 1.0800, "GBP_USD": 1.2700, "USD_JPY": 150.00, "AUD_USD": 0.6600,
        "NZD_USD": 0.6000, "USD_CAD": 1.3600, "USD_CHF": 0.8800, "EUR_GBP": 0.8500,
        "EUR_JPY": 162.00, "GBP_JPY": 190.50,
    }

    client = object.__new__(OandaPracticeClient)  # no network / .env needed

    def fake_pricing(instrument):
        if instrument not in mids:
            raise RuntimeError(f"OANDA API error 400: Invalid instrument {instrument}")
        m = mids[instrument]
        return {"bid": m, "ask": m, "mid": m, "spread": 0.0}

    client.get_pricing = fake_pricing

    assert set(config.SYMBOLS) == set(mids), "test needs a price for every configured pair"
    acct = risk.AccountRiskState()  # $15,000 -> 0.3% = $45 max risk per trade
    for sym, cfg in config.SYMBOLS.items():
        usd_per_unit = client.get_usd_conversion_rate(sym)
        entry = mids[sym]
        range_mid = entry - 20 * cfg.pip_size  # long trade, stop ~23 pips away incl. 3-pip buffer
        ok, units, stop, risk_usd, reason = acct.calculate_position(
            direction=1, entry_price=entry, range_mid=range_mid, spread_px=0.0,
            pip_size=cfg.pip_size, buffer_pips=cfg.buffer_pips, usd_per_price_unit=usd_per_unit,
            min_units=cfg.min_units,
        )
        assert ok, f"{sym}: {reason}"
        # Independently computed USD loss at the stop must be <= $45 and close to it
        quote = sym.split("_")[1]
        quote_to_usd = 1.0 if quote == "USD" else (
            mids[f"{quote}_USD"] if f"{quote}_USD" in mids else 1.0 / mids[f"USD_{quote}"]
        )
        true_loss = units * (entry - stop) * quote_to_usd
        assert 44.0 <= true_loss <= 45.0 + 1e-6, f"{sym}: loss at stop ${true_loss:.2f}"
        print(f"  {sym}: {units:>7} units | stop {entry - stop:.{cfg.price_decimals}f} away | loss at stop ${true_loss:.2f}")
    print()


def test_daily_limits() -> None:
    print("=== 6. DAILY LOSS LIMIT (3.9% OF PREV CLOSE) & DAILY RISK CAP (1% OF 08:00 EQUITY) ===")
    assert risk.DAILY_LOSS_LIMIT_PCT == 0.039
    assert risk.DAILY_RISK_CAP_PCT == 0.010

    # Daily loss limit vs previous day's closing balance of $15,000 -> $585.00
    st = risk.AccountRiskState(prev_day_close_balance=15000.0)
    ok, _ = st.evaluate_equity_limits(15000.0 - 584.99)
    assert ok and not st.daily_halted, "-$584.99 must NOT halt"
    ok, reason = st.evaluate_equity_limits(15000.0 - 585.00)
    assert not ok and st.daily_halted and "3.9%" in reason, f"-$585.00 must halt: {reason}"
    print(f"  prev close $15,000: -$584.99 keeps trading, -$585.00 halts -> {reason[:60]}...")

    # Limit follows the previous close, not the starting equity
    st2 = risk.AccountRiskState(prev_day_close_balance=16000.0)
    assert st2.evaluate_equity_limits(16000.0 - 623.99)[0] is True
    ok, reason2 = st2.evaluate_equity_limits(16000.0 - 624.00)
    assert ok is False and "DAILY LOSS LIMIT" in reason2 and not st2.account_blown
    print("  prev close $16,000: halts at -$624.00 (3.9%)")

    # Daily risk cap: 1% of 08:00 equity, shared across trades
    st3 = risk.AccountRiskState()
    st3.reset_new_day(20000.0)                # 08:00 equity -> cap $200
    st3.risk_used_today_usd = 150.0           # $50 of headroom left
    kw = dict(direction=1, entry_price=1.1000, spread_px=0.0, pip_size=0.0001, buffer_pips=3.0)
    ok, units, _, risk_usd, reason = st3.calculate_position(range_mid=1.0977, **kw)  # ~$60 risk (0.3%)
    assert not ok and "Daily risk cap" in reason, reason
    st3.risk_used_today_usd = 140.0           # $60 headroom -> 0.3% trade ($60) fits
    ok, units, _, risk_usd, reason = st3.calculate_position(range_mid=1.0977, **kw)
    assert ok and risk_usd <= 60.0 + 1e-9, reason
    print(f"  08:00 equity $20,000 -> cap $200: blocked with $50 left, allowed ${risk_usd:.2f} with $60 left\n")


def test_london_filter() -> None:
    print("=== 7. LONDON-DIRECTION FILTER ===")
    from datetime import datetime

    assert strategy.london_agrees(1, 1.0850, 1.0800) is True      # long above London open
    assert strategy.london_agrees(1, 1.0790, 1.0800) is False     # long below London open
    assert strategy.london_agrees(-1, 1.0790, 1.0800) is True     # short below London open
    assert strategy.london_agrees(-1, 1.0850, 1.0800) is False    # short above London open
    assert strategy.london_agrees(1, 1.0850, None) is False       # no data -> no trade

    class _CandleClient:
        calls = 0

        def get_candles(self, sym, granularity="M15", count=40, only_complete=True):
            _CandleClient.calls += 1
            day = datetime(2026, 12, 16)
            mk = lambda h, m, o: {"time_ny": strategy.NY_TZ.localize(day.replace(hour=h, minute=m)), "open": o}
            # 03:00 bar missing: the first bar at/after 03:00 (03:15) is used
            return [mk(2, 45, 1.0700), mk(3, 15, 1.0750), mk(3, 30, 1.0760)]

    sym = "EUR_USD"
    engine = strategy.ORBStrategyEngine(client=_CandleClient(), risk=risk.AccountRiskState(),
                                        symbols={sym: config.SYMBOLS[sym]})
    assert engine._london_open(sym, "2026-12-16") == 1.0750
    assert engine._london_open(sym, "2026-12-16") == 1.0750 and _CandleClient.calls == 1, "cached per day"
    print("  long needs close > London open, short needs close < it; open cached, fallback bar used\n")


def test_ranked_entries() -> None:
    print("=== 8. RANKED ENTRIES + ONE TRADE PER CURRENCY/DIRECTION ===")
    from datetime import datetime

    syms = ["EUR_USD", "GBP_USD", "USD_JPY", "EUR_JPY", "AUD_USD"]
    engine = strategy.ORBStrategyEngine(client=None, risk=risk.AccountRiskState(),
                                        symbols={s: config.SYMBOLS[s] for s in syms})
    entered = []
    engine._enter = lambda sym: entered.append(sym) or True
    day = datetime(2026, 12, 16)
    at = lambda h, m, sec=0: strategy.NY_TZ.localize(day.replace(hour=h, minute=m, second=sec))

    setups = {  # symbol: (direction, strength)
        "EUR_USD": (1, 0.20),   # long EUR / short USD
        "GBP_USD": (1, 0.50),   # long GBP / short USD  <- strongest short-USD trade
        "USD_JPY": (-1, 0.30),  # short USD / long JPY  -> clashes on short USD
        "EUR_JPY": (-1, 0.10),  # short EUR / long JPY  -> no clash with GBP_USD
    }
    for sym, (d, strength) in setups.items():
        s = engine.sessions[sym]
        s.state, s.bk_dir = 5, d
        engine.pending[sym] = strength
    engine.sessions["AUD_USD"].state = 3  # still awaiting its 09:50 confirmation

    engine.execute_pending(now_ny=at(9, 50, 20))
    assert entered == [], "must wait while a pair is undecided"
    engine.sessions["AUD_USD"].state = 6  # it failed to confirm
    engine.execute_pending(now_ny=at(9, 50, 35))
    assert entered == ["GBP_USD", "EUR_JPY"], entered
    assert engine.sessions["USD_JPY"].pos_status == "SKIPPED"
    assert "short USD" in engine.sessions["EUR_USD"].exit_reason
    assert engine.pending == {}

    # The wait is capped: an undecided pair can't hold entries past RANKING_WAIT_SECONDS
    entered.clear()
    engine.sessions["AUD_USD"].state = 3
    engine.pending = {"EUR_USD": 0.2}
    engine.sessions["EUR_USD"].pos_status = "FLAT"
    engine.execute_pending(now_ny=at(9, 51, 0))
    assert entered == []
    engine.execute_pending(now_ny=at(9, 51, 31))  # 09:50 + 90s has passed
    assert entered == ["EUR_USD"], entered  # no open positions recorded, so no clash
    print("  GBP_USD (0.50) entered first; EUR_USD and USD_JPY skipped (short USD); EUR_JPY entered\n")


def test_spread_limit() -> None:
    print("=== 9. SPREAD LIMIT (skip entries costing more than 5% of 1R) ===")
    from datetime import datetime

    assert config.MAX_SPREAD_FRACTION_OF_R == 0.05
    assert strategy.spread_cost_ok(0.00010, 0.0020) == (True, 0.05)    # exactly at the limit
    assert strategy.spread_cost_ok(0.00011, 0.0020)[0] is False
    assert strategy.spread_cost_ok(0.0, 0.0)[0] is False

    class _Broker:
        def __init__(self, spreads):
            self.spreads, self.orders = spreads, []

        def get_pricing(self, sym):
            sp = self.spreads[sym]
            return {"bid": 1.1000 - sp / 2, "ask": 1.1000 + sp / 2, "mid": 1.1000, "spread": sp}

        def get_usd_conversion_rate(self, sym):
            return 1.0

        def place_market_order(self, instrument, direction, units, stop_loss_price, price_decimals):
            self.orders.append(instrument)
            px = self.get_pricing(instrument)["ask" if direction == 1 else "bid"]
            return {"orderFillTransaction": {"price": str(px), "tradeOpened": {"tradeID": "1"}}}

    at = strategy.NY_TZ.localize(datetime(2026, 12, 16, 9, 50, 20))

    def run(spreads, direction):
        broker = _Broker(spreads)
        eng = strategy.ORBStrategyEngine(client=broker, risk=risk.AccountRiskState(),
                                         symbols={s: config.SYMBOLS[s] for s in spreads})
        for i, sym in enumerate(spreads):  # first pair listed = strongest breakout
            s = eng.sessions[sym]
            mid = 1.1000 - direction * 0.0020  # stop roughly 24 pips from entry
            s.state, s.bk_dir, s.range_hi, s.range_lo = 5, direction, mid + 0.0010, mid - 0.0010
            eng.pending[sym] = 1.0 - i / 10
        eng.execute_pending(now_ny=at)
        return broker, eng

    for direction in (1, -1):
        # Strongest pair is too expensive: it must not block the cheaper short/long-USD pair
        broker, eng = run({"GBP_USD": 0.00020, "EUR_USD": 0.00008}, direction)
        assert broker.orders == ["EUR_USD"], broker.orders
        gbp = eng.sessions["GBP_USD"]
        assert gbp.pos_status == "SKIPPED" and "SPREAD LIMIT" in gbp.exit_reason and gbp.active_pos is None
        assert eng.sessions["EUR_USD"].pos_status == "OPEN" and eng.risk.trades_today == 1
        # Everything too expensive: no trades and no risk used
        broker, eng = run({"GBP_USD": 0.00020}, direction)
        assert broker.orders == [] and eng.risk.trades_today == 0 and eng.risk.risk_used_today_usd == 0

    original = strategy.MAX_SPREAD_FRACTION_OF_R
    try:
        strategy.MAX_SPREAD_FRACTION_OF_R = None  # disabled -> trades as before
        assert run({"GBP_USD": 0.00020}, 1)[0].orders == ["GBP_USD"]
    finally:
        strategy.MAX_SPREAD_FRACTION_OF_R = original
    print("  expensive pair skipped without using a slot; cheaper pair entered instead\n")


def test_activity_log() -> None:
    print("--- Activity log: plain English, oldest first, newest last ---")
    import tempfile
    from pathlib import Path

    import event_log

    def ev(t, pair, msg, day="2026-12-22"):
        return f"[{day} {t} ET] [{pair}] {msg}\n"

    raw = [
        "[2026-12-20] New trading session initialized at 08:00 ET | Equity: $14,873.16\n",
        ev("15:55:12", "USD_CHF", "EOD flatten (15:55 ET): closed remaining runner/position.", "2026-12-21"),
        "[2026-12-22] New trading session initialized at 08:00 ET | Equity: $15,030.10\n",
        ev("09:30:14", "EUR_USD", "Range locked (08:00-09:30 ET): Hi=1.07028, Lo=1.06915, Mid=1.06971"),
        ev("09:30:14", "EUR_USD", "Range filter: range OK: 0.92x the 20-day median"),
        ev("09:30:15", "GBP_USD", "Range locked (08:00-09:30 ET): Hi=1.28059, Lo=1.27881, Mid=1.27970"),
        ev("09:30:16", "USD_CHF", "Range locked (08:00-09:30 ET): Hi=0.86479, Lo=0.86332, Mid=0.86406"),
        ev("09:45:13", "EUR_USD", "BREAKOUT LONG on 09:45 15m close (1.07062 > 1.07028)"),
        ev("09:45:14", "GBP_USD", "No breakout: 09:45 15m close (1.27937) stayed inside range."),
        ev("09:45:16", "USD_CHF", "BREAKOUT SHORT on 09:45 15m close (0.86298 < 0.86332)"),
        ev("09:50:13", "USD_CHF", "Queued for ranking: breakout strength 0.35x range height."),
        ev("09:50:14", "EUR_USD", "Entry skipped: currency exposure, already short USD."),
        ev("09:50:14", "USD_CHF", "ORDER FILLED (SHORT): 21552 units @ 0.86270 | Stop: 0.86450 | 1R: 0.00180 | Risk: $45.09 | Trade ID: 13360"),
        "<html>an OANDA error page</html>\n",
        ev("13:02:53", "USD_CHF", "TP1 (+1.00R @ 0.86090) hit: closed 6465 units (30%). Remaining: 15087 units."),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "bot.log"
        reader = event_log.LogReader(path)
        assert reader.lines() == []  # no log file yet
        last = ev("13:10:00", "USD_CHF", "Trade 13360 closed at break-even stop (15087 remaining units incl. runner).")
        path.write_bytes(("".join(raw) + last[:40]).encode())
        got = event_log.build_events(reader.lines(), "2026-12-22", 3)
        assert got["day"] == "2026-12-22"
        assert [(e["time"], e["text"]) for e in got["events"]] == [
            ("8:00 AM", "New trading day. Account balance $15,030.10."),
            ("9:30 AM", "Morning price range is set for all 3 pairs."),
            ("9:45 AM", "EUR/USD broke above the morning range. Possible buy."),
            ("9:45 AM", "GBP/USD stayed inside the morning range. No trade."),
            ("9:45 AM", "USD/CHF broke below the morning range. Possible sell."),
            ("9:50 AM", "Sold USD/CHF at 0.86270. Stop-loss 0.86450, risking $45.09."),
            ("9:50 AM", "Skipped EUR/USD: another trade is already selling USD."),
            ("1:02 PM", "USD/CHF hit profit target 1. Closed 30% of the trade."),
        ], got["events"]

        # A half-written line is picked up once finished; the saved copy of it is not shown twice
        with open(path, "ab") as f:
            f.write(last[40:].encode())
        lines = reader.lines() + [event_log.parse_line(last)]
        texts = [e["text"] for e in event_log.build_events(reversed(lines), "2026-12-22", 3)["events"]]
        assert texts[-1] == "The rest of the USD/CHF trade closed at its entry price." and len(texts) == 9, texts
        # Before anything happens the next morning, the last active day stays on screen
        assert event_log.build_events(lines, "2026-12-23", 3)["day"] == "2026-12-22"
        path.write_bytes(raw[3].encode())  # log cleared
        assert len(reader.lines()) == 1
    assert event_log.build_events([], "2026-12-23", 3) == {"day": "2026-12-23", "events": []}
    print("  events translated, merged and in time order\n")


if __name__ == "__main__":
    test_risk_gates()
    test_scale_out_and_be()
    test_engine_tp_ladder()
    test_pair_state_persistence_and_restore()
    test_all_pairs_usd_risk()
    test_daily_limits()
    test_london_filter()
    test_ranked_entries()
    test_spread_limit()
    test_activity_log()
    print("ALL DRY-RUN ASSERTIONS PASSED.")