import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
import pytz

from broker_oanda import OandaPracticeClient
from config import (
    BE_TRIGGER_R,
    BREAKOUT_CLOSE_HHMM,
    CONF_BARS,
    CONFIRM_CLOSE_HHMM,
    DIRECTION,
    EOD_FLATTEN_HHMM,
    LAST_ENTRY_HHMM,
    LONDON_FILTER_ENABLED,
    LONDON_OPEN_HHMM,
    MAX_SPREAD_FRACTION_OF_R,
    MAX_TRADES_PER_CURRENCY_DIRECTION,
    NEWS_BLACKOUT_TIMES,
    NEWS_BLACKOUT_WINDOW_MINS,
    RANGE_END_HHMM,
    RANGE_START_HHMM,
    RANKING_WAIT_SECONDS,
    SymbolConfig,
    TP_LEVELS,
)
from risk import AccountRiskState

NY_TZ = pytz.timezone("America/New_York")


def _hhmm_to_min(hhmm: str) -> int:
    h, m = map(int, hhmm.strip().split(":"))
    return h * 60 + m


def _in_news_blackout(close_min: int) -> bool:
    for item in NEWS_BLACKOUT_TIMES:
        t = _hhmm_to_min(item)
        if abs(close_min - t) <= NEWS_BLACKOUT_WINDOW_MINS:
            return True
    return False


def compute_opening_range(
    m15_candles: List[Dict], day_str: str
) -> Tuple[Optional[float], Optional[float]]:
    """
    Opening range exactly as the bot trades it: highest / lowest 15m CLOSE of the
    candles starting in [RANGE_START_HHMM, RANGE_END_HHMM) ET on `day_str`.
    Shared with the web HUD so both always draw the same range.
    """
    start_min = _hhmm_to_min(RANGE_START_HHMM)
    end_min = _hhmm_to_min(RANGE_END_HHMM)
    bars = [
        c
        for c in m15_candles
        if c["time_ny"].strftime("%Y-%m-%d") == day_str
        and start_min <= (c["time_ny"].hour * 60 + c["time_ny"].minute) < end_min
    ]
    if not bars:
        return None, None
    return max(c["close"] for c in bars), min(c["close"] for c in bars)


def currency_legs(instrument: str, direction: int) -> List[Tuple[str, int]]:
    """Currency exposure of a trade: LONG EUR_USD -> [("EUR", +1), ("USD", -1)]."""
    base, quote = instrument.split("_")
    return [(base, direction), (quote, -direction)]


def london_agrees(direction: int, breakout_close: float, london_open: Optional[float]) -> bool:
    """True if the breakout points the same way as the move since the London open."""
    if london_open is None:
        return False
    return (breakout_close - london_open) * direction > 0


def spread_cost_ok(spread: float, r_distance: float) -> Tuple[bool, float]:
    """(allowed, spread as a fraction of 1R) for the MAX_SPREAD_FRACTION_OF_R limit."""
    if r_distance <= 0:
        return False, 0.0
    # Rounded so float noise can't flip a spread that is exactly at the limit.
    cost = round(spread / r_distance, 4)
    return MAX_SPREAD_FRACTION_OF_R is None or cost <= MAX_SPREAD_FRACTION_OF_R, cost


@dataclass
class ActivePosition:
    instrument: str
    trade_id: str
    direction: int          # +1 = LONG, -1 = SHORT
    entry_price: float
    stop_price: float
    r_distance: float
    initial_units: int
    remaining_units: int
    tp_hits: List[bool] = field(default_factory=lambda: [False, False, False])
    moved_to_be: bool = False
    entry_time: Optional[datetime] = None  # NY time of fill; bars starting earlier are ignored


@dataclass
class SymbolSessionState:
    instrument: str
    session_date: str = ""
    state: int = 0          # Mirrors Pine Script states 0..6
    range_hi: Optional[float] = None
    range_lo: Optional[float] = None
    bk_dir: int = 0         # +1 = LONG, -1 = SHORT
    bk_close: Optional[float] = None
    london_open: Optional[float] = None
    active_pos: Optional[ActivePosition] = None
    # Last position today (kept after it closes so the HUD can still show it)
    last_pos: Optional[ActivePosition] = None
    pos_status: str = "FLAT"            # FLAT | OPEN | CLOSED | SKIPPED
    exit_reason: Optional[str] = None   # why the trade closed / entry was skipped
    events: List[str] = field(default_factory=list)

    @property
    def range_mid(self) -> Optional[float]:
        if self.range_hi is None or self.range_lo is None:
            return None
        return (self.range_hi + self.range_lo) / 2.0


class ORBStrategyEngine:
    def __init__(
        self,
        client: OandaPracticeClient,
        risk: AccountRiskState,
        symbols: Dict[str, SymbolConfig],
    ) -> None:
        self.client = client
        self.risk = risk
        self.symbols = symbols
        self.sessions: Dict[str, SymbolSessionState] = {
            sym: SymbolSessionState(instrument=sym) for sym in symbols
        }

        self.range_start_min = _hhmm_to_min(RANGE_START_HHMM)
        self.range_end_min = _hhmm_to_min(RANGE_END_HHMM)
        self.bk_close_min = _hhmm_to_min(BREAKOUT_CLOSE_HHMM)
        self.cf_close_min = _hhmm_to_min(CONFIRM_CLOSE_HHMM)
        self.last_entry_min = _hhmm_to_min(LAST_ENTRY_HHMM)
        self.eod_min = _hhmm_to_min(EOD_FLATTEN_HHMM)
        self.london_open_min = _hhmm_to_min(LONDON_OPEN_HHMM)
        # Confirmed setups waiting to be ranked: symbol -> breakout strength
        self.pending: Dict[str, float] = {}

    def _log(self, sym: str, msg: str) -> None:
        ts = datetime.now(NY_TZ).strftime("%Y-%m-%d %H:%M:%S ET")
        line = f"[{ts}] [{sym}] {msg}"
        print(line)
        self.sessions[sym].events.append(line)

    def _reset_symbol_if_new_day(self, sym: str, today_str: str) -> None:
        s = self.sessions[sym]
        if s.session_date != today_str:
            self.sessions[sym] = SymbolSessionState(instrument=sym, session_date=today_str, state=1)

    def _close_position(self, sym: str, reason: str) -> None:
        s = self.sessions[sym]
        s.last_pos = s.active_pos
        s.active_pos = None
        s.pos_status = "CLOSED"
        s.exit_reason = reason

    def _skip_entry(self, sym: str, reason: str) -> None:
        s = self.sessions[sym]
        s.pos_status = "SKIPPED"
        s.exit_reason = reason
        self._log(sym, f"Entry skipped: {reason}")

    # ------------------------------------------------------------------
    # Live state snapshot (written to bot_state.db for the HUD) & restore
    # ------------------------------------------------------------------
    def snapshot(self, sym: str) -> Dict[str, Any]:
        from bot_state_store import PHASE_LABELS

        s = self.sessions[sym]
        pos = s.active_pos or s.last_pos
        targets = []
        if pos is not None:
            for idx, level in enumerate(TP_LEVELS):
                r_mult = level["r_multiple"]
                targets.append(
                    {
                        "label": f"TP{idx + 1}",
                        "r_multiple": r_mult,
                        "close_fraction": level["close_fraction"],
                        "price": pos.entry_price + pos.direction * r_mult * pos.r_distance,
                        "hit": bool(pos.tp_hits[idx]),
                    }
                )
        return {
            "instrument": sym,
            "session_date": s.session_date,
            "phase": s.state,
            "phase_label": PHASE_LABELS.get(s.state, str(s.state)),
            "range_hi": s.range_hi,
            "range_lo": s.range_lo,
            "range_mid": s.range_mid,
            "bk_dir": s.bk_dir,
            "bk_close": s.bk_close,
            "pos_status": s.pos_status,
            "exit_reason": s.exit_reason,
            "trade_id": pos.trade_id if pos else None,
            "direction": pos.direction if pos else None,
            "entry_price": pos.entry_price if pos else None,
            "entry_time": pos.entry_time.isoformat(timespec="seconds") if (pos and pos.entry_time) else None,
            "stop_price": pos.stop_price if pos else None,
            "r_distance": pos.r_distance if pos else None,
            "initial_units": pos.initial_units if pos else None,
            "remaining_units": (pos.remaining_units if s.active_pos else 0) if pos else None,
            "moved_to_be": pos.moved_to_be if pos else False,
            "targets": targets,
            "last_event": s.events[-1] if s.events else None,
        }

    def restore(self, saved: Dict[str, Dict[str, Any]], today_str: str) -> None:
        """
        Rebuild today's per-pair state after a bot restart so an open trade keeps getting
        its take-profits / break-even move. Only rows from today are used, and a saved
        open position is re-attached only if OANDA still has that trade open.
        """
        open_trades = None
        for sym in self.symbols:
            row = saved.get(sym)
            if not row or row.get("session_date") != today_str:
                continue
            s = SymbolSessionState(
                instrument=sym,
                session_date=today_str,
                state=int(row.get("phase") or 1),
                range_hi=row.get("range_hi"),
                range_lo=row.get("range_lo"),
                bk_dir=int(row.get("bk_dir") or 0),
                bk_close=row.get("bk_close"),
                pos_status=row.get("pos_status") or "FLAT",
                exit_reason=row.get("exit_reason"),
            )
            if row.get("last_event"):
                s.events.append(row["last_event"])

            if row.get("trade_id") and row.get("entry_price") is not None:
                targets = row.get("targets") or []
                pos = ActivePosition(
                    instrument=sym,
                    trade_id=str(row["trade_id"]),
                    direction=int(row["direction"]),
                    entry_price=float(row["entry_price"]),
                    stop_price=float(row["stop_price"]),
                    r_distance=float(row["r_distance"]),
                    initial_units=int(row["initial_units"]),
                    remaining_units=int(row.get("remaining_units") or 0),
                    tp_hits=[bool(t.get("hit")) for t in targets] or [False] * len(TP_LEVELS),
                    moved_to_be=bool(row.get("moved_to_be")),
                    entry_time=datetime.fromisoformat(row["entry_time"]) if row.get("entry_time") else None,
                )
                if row.get("pos_status") == "OPEN":
                    if open_trades is None:
                        open_trades = {t["id"] for t in self.client.get_open_trades()}
                    if pos.trade_id in open_trades:
                        s.active_pos = pos
                        self._log_restore(s, f"Restored open trade {pos.trade_id} after restart.")
                    else:
                        s.last_pos = pos
                        s.pos_status = "CLOSED"
                        s.exit_reason = "CLOSED WHILE BOT WAS OFFLINE"
                        self._log_restore(s, f"Trade {pos.trade_id} closed while the bot was offline.")
                else:
                    s.last_pos = pos
            self.sessions[sym] = s

    @staticmethod
    def _log_restore(s: SymbolSessionState, msg: str) -> None:
        ts = datetime.now(NY_TZ).strftime("%Y-%m-%d %H:%M:%S ET")
        line = f"[{ts}] [{s.instrument}] {msg}"
        print(line)
        s.events.append(line)

    def _manage_active_position(
        self, sym: str, cfg: SymbolConfig, latest_5m: Dict[str, float]
    ) -> None:
        s = self.sessions[sym]
        pos = s.active_pos
        if not pos:
            return

        # Verify trade is still open at OANDA (in case stop-loss already filled)
        open_trades = {t["id"]: t for t in self.client.get_open_trades()}
        if pos.trade_id not in open_trades:
            if pos.moved_to_be:
                self._log(
                    sym,
                    f"Trade {pos.trade_id} closed at break-even stop "
                    f"({pos.remaining_units} remaining units incl. runner).",
                )
                self._close_position(sym, "BREAK-EVEN STOP")
            else:
                self._log(sym, f"Trade {pos.trade_id} closed externally (stop-loss hit).")
                self._close_position(sym, "STOP LOSS")
            return

        pos.remaining_units = abs(int(float(open_trades[pos.trade_id]["currentUnits"])))

        # Only use the completed 5m bar if it started at/after entry; an earlier bar's
        # high/low happened before we were in the trade and must not trigger targets.
        bar_after_entry = pos.entry_time is None or latest_5m["time_ny"] >= pos.entry_time
        bar_high = latest_5m["high"] if bar_after_entry else None
        bar_low = latest_5m["low"] if bar_after_entry else None

        # Live exit-side quote, checked every poll so targets and break-even react
        # as soon as price trades there instead of waiting for the next 5m close.
        live_px: Optional[float] = None
        try:
            quote = self.client.get_pricing(sym)
            live_px = quote["bid"] if pos.direction == 1 else quote["ask"]
        except Exception as exc:
            self._log(sym, f"Live price check failed: {exc}")

        def reached(target_px: float) -> bool:
            if pos.direction == 1:
                return (bar_high is not None and bar_high >= target_px) or (
                    live_px is not None and live_px >= target_px
                )
            return (bar_low is not None and bar_low <= target_px) or (
                live_px is not None and live_px <= target_px
            )

        # 1. Scale-out ladder: 30% @ 1R, 30% @ 1.5R, 30% @ 2R (leaves 10% runner).
        # Runs before the break-even move so TP1 is banked even when both trigger at 1R.
        for idx, level in enumerate(TP_LEVELS):
            if pos.tp_hits[idx]:
                continue
            r_mult = level["r_multiple"]
            # Round to the instrument's tick so float noise (e.g. 1.0830000000000002)
            # doesn't stop a quote of exactly 1.08300 from counting as a hit.
            target_px = round(
                pos.entry_price + r_mult * pos.r_distance
                if pos.direction == 1
                else pos.entry_price - r_mult * pos.r_distance,
                cfg.price_decimals,
            )
            if reached(target_px):
                units_to_close = math.floor(pos.initial_units * level["close_fraction"])
                units_to_close = min(units_to_close, pos.remaining_units)
                if units_to_close > 0:
                    self.client.close_partial_trade(pos.trade_id, units_to_close)
                    pos.remaining_units -= units_to_close
                pos.tp_hits[idx] = True
                self._log(
                    sym,
                    f"TP{idx + 1} (+{r_mult:.2f}R @ {target_px:.{cfg.price_decimals}f}) hit: "
                    f"closed {units_to_close} units ({level['close_fraction']:.0%}). "
                    f"Remaining: {pos.remaining_units} units.",
                )

        # 2. Break-even move (BE_TRIGGER_R): stop goes to entry, so the remaining
        #    position / 10% runner closes at break-even or at the EOD flatten.
        if BE_TRIGGER_R is not None and not pos.moved_to_be and pos.remaining_units > 0:
            be_trigger_px = round(
                pos.entry_price + BE_TRIGGER_R * pos.r_distance
                if pos.direction == 1
                else pos.entry_price - BE_TRIGGER_R * pos.r_distance,
                cfg.price_decimals,
            )
            if reached(be_trigger_px):
                self.client.update_trade_stop_loss(
                    pos.trade_id, pos.entry_price, price_decimals=cfg.price_decimals
                )
                pos.stop_price = pos.entry_price
                pos.moved_to_be = True
                self._log(
                    sym,
                    f"BREAKEVEN (+{BE_TRIGGER_R:.2f}R reached): moved stop-loss to entry "
                    f"{pos.entry_price:.{cfg.price_decimals}f}.",
                )

    def _london_open(self, sym: str, today_str: str) -> Optional[float]:
        """Open of today's first 15m bar at/after LONDON_OPEN_HHMM ET (cached per day)."""
        s = self.sessions[sym]
        if s.london_open is None:
            # 40 x 15m = 10 hours back from ~09:45, enough to reach 03:00 ET.
            for c in self.client.get_candles(sym, granularity="M15", count=40, only_complete=True):
                bar_min = c["time_ny"].hour * 60 + c["time_ny"].minute
                if c["time_ny"].strftime("%Y-%m-%d") == today_str and bar_min >= self.london_open_min:
                    s.london_open = c["open"]
                    break
        return s.london_open

    def execute_pending(self, now_ny: Optional[datetime] = None) -> None:
        """
        Enter the queued setups, strongest breakout first, skipping any pair that would
        stack more than MAX_TRADES_PER_CURRENCY_DIRECTION trades on one currency in one
        direction. Waits until no pair is still awaiting confirmation, or until
        RANKING_WAIT_SECONDS after the confirmation close, so all pairs are compared.
        """
        if not self.pending:
            return
        now_ny = now_ny or datetime.now(NY_TZ)
        now_sec = now_ny.hour * 3600 + now_ny.minute * 60 + now_ny.second
        undecided = any(s.state == 3 for s in self.sessions.values())
        if undecided and now_sec < self.cf_close_min * 60 + RANKING_WAIT_SECONDS:
            return

        ranked = sorted(self.pending.items(), key=lambda kv: kv[1], reverse=True)
        self.pending = {}
        if len(ranked) > 1:
            order = ", ".join(f"{sym} {strength:.2f}" for sym, strength in ranked)
            print(f"[RANKING] Confirmed setups, strongest first: {order}")

        exposure: Dict[Tuple[str, int], int] = {}
        for other in self.sessions.values():
            if other.active_pos is not None:
                for leg in currency_legs(other.instrument, other.active_pos.direction):
                    exposure[leg] = exposure.get(leg, 0) + 1

        for sym, _strength in ranked:
            s = self.sessions[sym]
            legs = currency_legs(sym, s.bk_dir)
            clash = [
                f"{'long' if d == 1 else 'short'} {ccy}"
                for ccy, d in legs
                if exposure.get((ccy, d), 0) >= MAX_TRADES_PER_CURRENCY_DIRECTION
            ]
            if clash:
                self._skip_entry(sym, f"currency exposure, already {' and '.join(clash)}.")
                s.exit_reason = f"EXPOSURE CAP: already {' and '.join(clash)}"
                continue
            try:
                filled = self._enter(sym)
            except Exception as exc:
                self._log(sym, f"Entry failed: {exc}")
                s.pos_status = "SKIPPED"
                s.exit_reason = f"ENTRY ERROR: {exc}"
                continue
            if filled:
                for leg in legs:
                    exposure[leg] = exposure.get(leg, 0) + 1

    def _enter(self, sym: str) -> bool:
        """Size and place the market order for a confirmed setup. Returns True if filled."""
        cfg = self.symbols[sym]
        s = self.sessions[sym]
        side_label = "LONG" if s.bk_dir == 1 else "SHORT"

        # Live pricing, spread, and USD conversion for exact position sizing
        px = self.client.get_pricing(sym)
        exec_price = px["ask"] if s.bk_dir == 1 else px["bid"]
        usd_rate = self.client.get_usd_conversion_rate(sym)

        allowed, units, stop_px, risk_usd, reason = self.risk.calculate_position(
            direction=s.bk_dir,
            entry_price=exec_price,
            range_mid=s.range_mid,
            spread_px=px["spread"],
            pip_size=cfg.pip_size,
            buffer_pips=cfg.buffer_pips,
            usd_per_price_unit=usd_rate,
            min_units=cfg.min_units,
        )
        if not allowed:
            self._log(sym, f"Order blocked by risk engine: {reason}")
            s.pos_status = "SKIPPED"
            s.exit_reason = f"RISK BLOCK: {reason}"
            return False

        cheap_enough, cost = spread_cost_ok(px["spread"], abs(exec_price - stop_px))
        if not cheap_enough:
            self._skip_entry(
                sym,
                f"SPREAD LIMIT: spread is {cost:.1%} of 1R (max {MAX_SPREAD_FRACTION_OF_R:.0%})",
            )
            return False
        self._log(sym, f"Spread cost: {cost:.1%} of 1R")

        resp = self.client.place_market_order(
            instrument=sym,
            direction=s.bk_dir,
            units=units,
            stop_loss_price=stop_px,
            price_decimals=cfg.price_decimals,
        )
        fill_tx = resp.get("orderFillTransaction", {})
        trade_opened = fill_tx.get("tradeOpened", {})
        trade_id = trade_opened.get("tradeID", "")
        fill_price = float(fill_tx.get("price", exec_price))
        r_dist = abs(fill_price - stop_px)

        self.risk.trades_today += 1
        self.risk.risk_used_today_usd += risk_usd
        s.active_pos = ActivePosition(
            instrument=sym,
            trade_id=trade_id,
            direction=s.bk_dir,
            entry_price=fill_price,
            stop_price=stop_px,
            r_distance=r_dist,
            initial_units=units,
            remaining_units=units,
            entry_time=datetime.now(NY_TZ),
        )
        s.pos_status = "OPEN"
        s.exit_reason = None
        self._log(
            sym,
            f"ORDER FILLED ({side_label}): {units} units @ {fill_price:.{cfg.price_decimals}f} | "
            f"Stop: {stop_px:.{cfg.price_decimals}f} | 1R: {r_dist:.{cfg.price_decimals}f} | "
            f"Risk: ${risk_usd:,.2f} | Trade ID: {trade_id}",
        )
        return True

    def step_symbol(self, sym: str) -> None:
        cfg = self.symbols[sym]
        now_ny = datetime.now(NY_TZ)
        today_str = now_ny.strftime("%Y-%m-%d")
        now_min = now_ny.hour * 60 + now_ny.minute

        if now_min < self.range_start_min:
            return

        self._reset_symbol_if_new_day(sym, today_str)
        s = self.sessions[sym]

        # Fetch latest completed M15 and M5 candles
        m15_candles = self.client.get_candles(sym, granularity="M15", count=16, only_complete=True)
        m5_candles = self.client.get_candles(sym, granularity="M5", count=12, only_complete=True)
        if not m15_candles or not m5_candles:
            return

        latest_5m = m5_candles[-1]
        # Candle close minute = candle start + 5m (or + 15m for M15)
        last_5m_close_min = latest_5m["time_ny"].hour * 60 + latest_5m["time_ny"].minute + 5

        # End-of-Day Flatten at 15:55 ET
        if now_min >= self.eod_min:
            if s.active_pos is not None:
                self.client.close_all_open_trades()
                self._log(sym, f"EOD flatten ({EOD_FLATTEN_HHMM} ET): closed remaining runner/position.")
                self._close_position(sym, "EOD FLATTEN")
            return

        # Manage any open trade first (30/30/30 scale-outs + variable break-even)
        if s.active_pos is not None:
            self._manage_active_position(sym, cfg, latest_5m)

        # State 1: Build 08:00 - 09:30 ET Opening Range from 15m closes
        if s.state == 1:
            hi, lo = compute_opening_range(m15_candles, today_str)
            if hi is not None and lo is not None:
                s.range_hi, s.range_lo = hi, lo

            if now_min >= self.range_end_min and s.range_hi is not None and s.range_lo is not None:
                s.state = 2
                self._log(
                    sym,
                    f"Range locked (08:00-09:30 ET): Hi={s.range_hi:.{cfg.price_decimals}f}, "
                    f"Lo={s.range_lo:.{cfg.price_decimals}f}, Mid={s.range_mid:.{cfg.price_decimals}f}",
                )

        # State 2: Check 09:45 ET 15m Breakout Close
        if s.state == 2 and s.range_hi is not None and s.range_lo is not None:
            bk_bars = [
                c
                for c in m15_candles
                if c["time_ny"].strftime("%Y-%m-%d") == today_str
                and (c["time_ny"].hour * 60 + c["time_ny"].minute + 15) == self.bk_close_min
            ]
            if bk_bars:
                bk_bar = bk_bars[-1]
                c_px = bk_bar["close"]
                d = cfg.price_decimals
                if c_px > s.range_hi and DIRECTION in ("BOTH", "LONG_ONLY"):
                    bk_dir, label = 1, f"LONG on 09:45 15m close ({c_px:.{d}f} > {s.range_hi:.{d}f})"
                elif c_px < s.range_lo and DIRECTION in ("BOTH", "SHORT_ONLY"):
                    bk_dir, label = -1, f"SHORT on 09:45 15m close ({c_px:.{d}f} < {s.range_lo:.{d}f})"
                else:
                    bk_dir, label = 0, ""

                if bk_dir == 0:
                    s.state = 4
                    self._log(sym, f"No breakout: 09:45 15m close ({c_px:.{d}f}) stayed inside range.")
                elif LONDON_FILTER_ENABLED and not london_agrees(
                    bk_dir, c_px, self._london_open(sym, today_str)
                ):
                    s.state = 4
                    lo = s.london_open
                    why = (
                        "London open unavailable"
                        if lo is None
                        else f"against London direction (London open {lo:.{d}f})"
                    )
                    self._log(sym, f"BREAKOUT {label} rejected: {why}.")
                    s.pos_status = "SKIPPED"
                    s.exit_reason = f"LONDON FILTER: {why}"
                else:
                    s.bk_dir = bk_dir
                    s.bk_close = c_px
                    s.state = 3
                    self._log(sym, f"BREAKOUT {label}")

        # State 3: Check 09:50 ET 5m Confirmation Close & Execute Entry
        if s.state == 3 and s.range_hi is not None and s.range_lo is not None and s.range_mid is not None:
            max_cf_min = self.cf_close_min + 5 * (CONF_BARS - 1)
            if self.cf_close_min <= last_5m_close_min <= max_cf_min:
                c_px = latest_5m["close"]
                beyond = (c_px > s.range_hi) if s.bk_dir == 1 else (c_px < s.range_lo)
                if beyond:
                    s.state = 5
                    side_label = "LONG" if s.bk_dir == 1 else "SHORT"
                    self._log(sym, f"CONFIRMATION {side_label} on 5m close ({c_px:.{cfg.price_decimals}f})")

                    # Time & news filters
                    if last_5m_close_min > self.last_entry_min:
                        self._skip_entry(sym, "past last entry time.")
                        return
                    if _in_news_blackout(last_5m_close_min):
                        self._skip_entry(sym, "inside news blackout window.")
                        return
                    if s.active_pos is not None:
                        self._log(sym, "Entry skipped: position already open.")
                        return

                    # Don't enter yet: queue the setup so execute_pending() can rank every
                    # pair that confirmed this bar and enter the strongest ones first.
                    height = s.range_hi - s.range_lo
                    edge_dist = (c_px - s.range_hi) if s.bk_dir == 1 else (s.range_lo - c_px)
                    strength = edge_dist / height if height > 0 else 0.0
                    self.pending[sym] = strength
                    self._log(sym, f"Queued for ranking: breakout strength {strength:.2f}x range height.")
                elif last_5m_close_min == max_cf_min:
                    # The last allowed confirmation bar closed back inside: decide now, so
                    # ranking doesn't wait on this pair until the next bar.
                    s.state = 6
                    self._log(sym, "Breakout NOT confirmed: 5m candle closed back inside range.")
            elif last_5m_close_min > max_cf_min:
                s.state = 6
                self._log(sym, "Breakout NOT confirmed: 5m candle closed back inside range.")