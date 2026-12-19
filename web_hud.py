from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import random
import sqlite3
import time
from urllib.parse import parse_qs, urlparse
import webbrowser
import pytz

try:
    from broker_oanda import OandaPracticeClient
except Exception:
    OandaPracticeClient = None

from bot_state_store import is_stale, load_pair_states
import spotify_control
import trade_alerts
from config import (
    BREAKOUT_CLOSE_HHMM,
    CONFIRM_CLOSE_HHMM,
    EOD_FLATTEN_HHMM,
    LAST_ENTRY_HHMM,
    RANGE_END_HHMM,
    RANGE_START_HHMM,
    SYMBOLS,
)
from strategy import compute_opening_range


def _hhmm_to_min(hhmm: str) -> int:
    h, m = map(int, hhmm.strip().split(":"))
    return h * 60 + m


RANGE_START_MIN = _hhmm_to_min(RANGE_START_HHMM)
RANGE_END_MIN = _hhmm_to_min(RANGE_END_HHMM)
BK_CLOSE_MIN = _hhmm_to_min(BREAKOUT_CLOSE_HHMM)
CF_CLOSE_MIN = _hhmm_to_min(CONFIRM_CLOSE_HHMM)
LAST_ENTRY_MIN = _hhmm_to_min(LAST_ENTRY_HHMM)
EOD_MIN = _hhmm_to_min(EOD_FLATTEN_HHMM)

HOST = "127.0.0.1"
PORT = 8050
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "bot_state.db"
HTML_PATH = BASE_DIR / "hud.html"
NY_TZ = pytz.timezone("America/New_York")
PAIRS = list(SYMBOLS)  # every pair the bot trades, from config.py

PRICING_TTL_S = 2.0    # live quotes (one request for all pairs)
CANDLE_TTL_S = 10.0    # 5m chart candles (selected pair only)
RANGE_TTL_S = 60.0     # 15m opening-range calc (changes every 15 min)

_OANDA_CLIENT = None
_PRICING_CACHE: dict = {"ts": 0.0, "data": {}}
_RANGE_CACHE: dict = {}
_CANDLE_CACHE: dict = {}
_SPREAD_HISTORY: dict = {p: [] for p in PAIRS}
_LAST_LATENCY_MS: int = 0


def _pip_mult(instrument: str) -> float:
    return 1.0 / SYMBOLS[instrument].pip_size


def get_oanda_client():
    global _OANDA_CLIENT
    if _OANDA_CLIENT is None and OandaPracticeClient is not None:
        try:
            _OANDA_CLIENT = OandaPracticeClient()
        except Exception:
            _OANDA_CLIENT = None
    return _OANDA_CLIENT


def _fetch_range_fields(client, instrument: str, pip_mult: float) -> dict:
    """
    Opening range computed the SAME way the bot does (08:00-09:30 ET, 15m closes) via
    strategy.compute_opening_range. Used as a fallback when the bot isn't running;
    build_telemetry_payload overrides it with the bot's own saved state.
    """
    fields: dict = {}
    m15 = client.get_candles(instrument=instrument, granularity="M15", count=500, only_complete=True)
    days = sorted(
        {
            c["time_ny"].strftime("%Y-%m-%d")
            for c in m15
            if RANGE_START_MIN <= c["time_ny"].hour * 60 + c["time_ny"].minute < RANGE_END_MIN
        }
    )
    ranges = {}
    for d in days:
        hi, lo = compute_opening_range(m15, d)
        if hi is not None:
            ranges[d] = (hi, lo)
    if ranges:
        latest_day = days[-1]
        orb_h, orb_l = ranges[latest_day]
        fields["orb_high"] = orb_h
        fields["orb_low"] = orb_l
        fields["orb_date"] = latest_day
        # Compare against previous days only (today's range may still be building)
        prev = [(h - l) * pip_mult for d, (h, l) in ranges.items() if d != latest_day]
        fields["orb_avg_pips"] = round(sum(prev) / len(prev), 1) if prev else None

        # Same 09:45 ET 15m breakout-close rule the bot uses
        bk = [
            c for c in m15
            if c["time_ny"].strftime("%Y-%m-%d") == latest_day
            and c["time_ny"].hour * 60 + c["time_ny"].minute + 15 == BK_CLOSE_MIN
        ]
        if bk:
            close_px = bk[-1]["close"]
            fields["calc_bk_dir"] = 1 if close_px > orb_h else (-1 if close_px < orb_l else 0)
    return fields


def get_all_pricing() -> dict:
    """Live quotes for every pair in ONE OANDA request (cached briefly)."""
    global _LAST_LATENCY_MS
    now_ts = time.time()
    if _PRICING_CACHE["data"] and now_ts - _PRICING_CACHE["ts"] < PRICING_TTL_S:
        return _PRICING_CACHE["data"]
    client = get_oanda_client()
    if client is None:
        return {}
    try:
        t0 = time.perf_counter()
        quotes = client.get_pricing_many(PAIRS)
        _LAST_LATENCY_MS = max(1, int(round((time.perf_counter() - t0) * 1000)))
    except Exception:
        return _PRICING_CACHE["data"] or {}
    for p, px in quotes.items():
        hist = _SPREAD_HISTORY.setdefault(p, [])
        hist.append(round(px["spread"] * _pip_mult(p), 2))
        if len(hist) > 30:
            del hist[0]
    _PRICING_CACHE.update(ts=now_ts, data=quotes)
    return quotes


def get_pair_market_data(instrument: str, pricing: dict | None = None, include_candles: bool = False) -> dict:
    """
    Market snapshot for one pair. The 15m range data is cached for RANGE_TTL_S (it only
    changes every 15 minutes) and the 5m chart candles are fetched only for the pair
    being charted, so watching 9 pairs stays light on OANDA requests.
    """
    if instrument not in PAIRS:
        instrument = PAIRS[0]

    client = get_oanda_client()
    dec = SYMBOLS[instrument].price_decimals
    pip_mult = _pip_mult(instrument)
    now_ts = time.time()

    data = {
        "instrument": instrument,
        "candles": [],
        "pricing": pricing,
        "spread_pips": round(pricing["spread"] * pip_mult, 2) if pricing else None,
        "spread_history": list(_SPREAD_HISTORY.get(instrument, [])[-24:]),
        "orb_high": None,
        "orb_low": None,
        "orb_date": None,
        "orb_height_pips": None,
        "orb_avg_pips": None,
        "orb_quality": "PENDING",
        "dist_high_pips": None,
        "dist_low_pips": None,
        "proximity_pct": 0.0,
        "breakout_active": False,
        "decimals": dec,
    }

    if client is None:
        return data

    cached_range = _RANGE_CACHE.get(instrument)
    if cached_range and now_ts - cached_range["ts"] < RANGE_TTL_S:
        data.update(cached_range["data"])
    else:
        try:
            fields = _fetch_range_fields(client, instrument, pip_mult)
            _RANGE_CACHE[instrument] = {"ts": now_ts, "data": fields}
            data.update(fields)
        except Exception:
            if cached_range:
                data.update(cached_range["data"])

    if include_candles:
        cached_c = _CANDLE_CACHE.get(instrument)
        if cached_c and now_ts - cached_c["ts"] < CANDLE_TTL_S:
            data["candles"] = cached_c["data"]
        else:
            try:
                raw = client.get_candles(instrument=instrument, granularity="M5", count=36, only_complete=False)
                candles = [
                    {
                        "time": c["time_ny"].strftime("%H:%M"),
                        "date": c["time_ny"].strftime("%Y-%m-%d"),
                        "min": c["time_ny"].hour * 60 + c["time_ny"].minute,
                        "o": c["open"],
                        "h": c["high"],
                        "l": c["low"],
                        "c": c["close"],
                    }
                    for c in raw
                ]
                _CANDLE_CACHE[instrument] = {"ts": now_ts, "data": candles}
                data["candles"] = candles
            except Exception:
                if cached_c:
                    data["candles"] = cached_c["data"]

    return data


def read_bot_pair_states() -> dict:
    if not DB_PATH.exists():
        return {}
    try:
        uri = f"{DB_PATH.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=0.75)
        try:
            return load_pair_states(conn)
        finally:
            conn.close()
    except Exception:
        return {}


def apply_bot_state(market: dict, bot_row: dict, now_ny: datetime) -> dict:
    """
    Returns a copy of the OANDA market snapshot with the bot's live state layered on:
    the bot's range, breakout direction, entry/stop/targets. Falls back to the HUD's
    own (bot-identical) range calculation when the bot has no row for today.
    """
    m = dict(market)
    pip_mult = _pip_mult(m["instrument"])
    today = now_ny.strftime("%Y-%m-%d")

    bot_today = bool(bot_row) and bot_row.get("session_date") == today
    m["bot_live"] = bool(bot_row) and not is_stale(bot_row, now_ny)
    m["bot"] = bot_row if bot_today else None

    if bot_today and bot_row.get("range_hi") is not None and bot_row.get("range_lo") is not None:
        m["orb_high"] = bot_row["range_hi"]
        m["orb_low"] = bot_row["range_lo"]
        m["orb_date"] = today
        m["range_source"] = "BOT"
        bk_dir = int(bot_row.get("bk_dir") or 0)
    else:
        m["range_source"] = "HUD CALC" if m.get("orb_high") is not None else "PENDING"
        bk_dir = int(m.get("calc_bk_dir") or 0)

    m["bk_dir"] = bk_dir
    m["breakout_active"] = bk_dir != 0 and m.get("orb_date") == today
    m["orb_mid"] = (
        (m["orb_high"] + m["orb_low"]) / 2.0
        if (m.get("orb_high") is not None and m.get("orb_low") is not None)
        else None
    )

    if m["orb_mid"] is not None:
        m["orb_height_pips"] = round((m["orb_high"] - m["orb_low"]) * pip_mult, 1)
        avg = m.get("orb_avg_pips")
        if avg:
            ratio = m["orb_height_pips"] / avg
            m["orb_quality"] = "TIGHT COIL" if ratio < 0.72 else ("WIDE / EXPANDED" if ratio > 1.32 else "BALANCED")
        if m.get("pricing"):
            mid = m["pricing"]["mid"]
            m["dist_high_pips"] = round((m["orb_high"] - mid) * pip_mult, 1)
            m["dist_low_pips"] = round((mid - m["orb_low"]) * pip_mult, 1)
            nearest = min(abs(m["dist_high_pips"]), abs(m["dist_low_pips"]))
            m["proximity_pct"] = round(max(5.0, min(100.0, (1.0 - nearest / 25.0) * 100.0)), 1)

    # Highlight the 5m candles inside the bot's 08:00-09:30 range window
    m["candles"] = [
        dict(c, is_orb=(c.get("date") == m.get("orb_date") and RANGE_START_MIN <= c.get("min", -1) < RANGE_END_MIN))
        for c in m.get("candles", [])
    ]
    m["chart_marks"] = build_chart_marks(m, today)
    return m


def build_chart_marks(m: dict, today: str) -> list:
    """
    Text labels for the HUD's 5m chart. Each mark names a candle (date + start minute)
    and the price it points at; the HUD draws the label 6 bars to the right of that
    candle with a thin pointer line back to the price, so the candles stay visible.
    """
    bk_dir = int(m.get("bk_dir") or 0)
    if m.get("orb_date") != today or bk_dir == 0:
        return []
    candles = [c for c in m.get("candles", []) if c.get("date") == today]
    by_min = {c["min"]: c for c in candles}
    last_min = candles[-1]["min"] if candles else None  # still-forming candle
    arrow = "\u25b2" if bk_dir == 1 else "\u25bc"
    bot = m.get("bot") or {}
    phase = bot.get("phase")
    status = bot.get("pos_status")
    traded = status in ("OPEN", "CLOSED", "SKIPPED")

    def mark(c, kind, text, direction):
        return {"date": today, "min": c["min"], "price": c["c"], "kind": kind, "text": text, "dir": direction}

    marks = []
    # The breakout is the 15m close at the breakout time = the last 5m candle of that 15m bar
    bk = by_min.get(BK_CLOSE_MIN - 5)
    if bk:
        marks.append(mark(bk, "breakout", f"BREAKOUT {arrow}", bk_dir))
    # Confirmation = the 5m candle that closes at the confirm time
    cf = by_min.get(CF_CLOSE_MIN - 5)
    if cf:
        ok = None
        if phase == 5 or traded:
            ok = True
        elif phase == 6:
            ok = False
        elif not bot and cf["min"] != last_min:
            ok = (cf["c"] > m["orb_high"]) if bk_dir == 1 else (cf["c"] < m["orb_low"])
        if ok is not None:
            marks.append(mark(cf, "confirm" if ok else "fail",
                              "CONFIRMED \u2713" if ok else "NOT CONFIRMED \u2717", bk_dir))
    return marks


def build_radar_entry(m: dict, today: str) -> dict:
    """
    One dot on the HUD's Pair Radar. `pos` is where price sits relative to the pair's
    opening range: 0 = range middle, +/-1 = range high/low edge, beyond 1 = breakout
    territory (measured in half-range units). `state` drives the dot colour.
    """
    bot = m.get("bot") or {}
    px = m.get("pricing")
    mid = px["mid"] if px else None
    hi, lo = m.get("orb_high"), m.get("orb_low")
    range_today = m.get("orb_date") == today

    pos = None
    if mid is not None and hi is not None and lo is not None and hi > lo:
        pos = (mid - (hi + lo) / 2.0) / ((hi - lo) / 2.0)

    # Live R of an open bot trade, valued on the exit side of the book
    live_r = None
    if bot.get("pos_status") == "OPEN" and px and bot.get("r_distance"):
        direction = int(bot.get("direction") or 0)
        exit_px = px["bid"] if direction == 1 else px["ask"]
        live_r = round((exit_px - bot["entry_price"]) * direction / bot["r_distance"], 2)

    hist = [x for x in m.get("spread_history", []) if x]
    spread_ratio = round(m["spread_pips"] / (sum(hist) / len(hist)), 2) if (hist and m.get("spread_pips")) else 1.0

    pos_status = bot.get("pos_status") or "FLAT"
    phase = bot.get("phase")
    if not m.get("bot_live") and not bot:
        state = "offline"
    elif not range_today:
        state = "idle"
    elif pos_status == "OPEN":
        state = "open"
    elif pos_status == "CLOSED":
        state = "closed"
    elif pos_status == "SKIPPED":
        state = "skipped"
    else:
        state = {1: "building", 2: "locked", 3: "breakout", 4: "no_breakout", 5: "breakout", 6: "not_confirmed"}.get(
            phase, "locked" if hi is not None else "idle"
        )

    return {
        "symbol": m["instrument"],
        "pos": round(pos, 3) if pos is not None else None,
        "range_today": range_today,
        "range_source": m.get("range_source"),
        "range_pips": m.get("orb_height_pips"),
        "dist_high": m.get("dist_high_pips"),
        "dist_low": m.get("dist_low_pips"),
        "state": state,
        "phase_label": bot.get("phase_label"),
        "bk_dir": int(bot.get("bk_dir") or m.get("bk_dir") or 0),
        "direction": bot.get("direction"),
        "live_r": live_r,
        "tp_hits": [bool(t.get("hit")) for t in bot.get("targets", [])],
        "moved_to_be": bool(bot.get("moved_to_be")),
        "exit_reason": bot.get("exit_reason"),
        "spread_pips": m.get("spread_pips"),
        "spread_ratio": spread_ratio,
    }


def describe_pair_status(m: dict) -> str:
    bot = m.get("bot")
    if not bot:
        return "BOT OFFLINE" if not m.get("bot_live") else "WAITING 08:00"
    status = bot.get("pos_status") or "FLAT"
    side = {1: "LONG", -1: "SHORT"}.get(bot.get("direction") or bot.get("bk_dir"), "")
    if status == "OPEN":
        hits = sum(1 for t in bot.get("targets", []) if t.get("hit"))
        be = " BE" if bot.get("moved_to_be") else ""
        return f"{side} OPEN TP{hits}/3{be}"
    if status == "CLOSED":
        return f"{side} CLOSED: {bot.get('exit_reason') or '-'}"
    if status == "SKIPPED":
        return "SKIPPED"
    return bot.get("phase_label") or "FLAT"


def read_risk_state() -> dict:
    result = {"connected": False, "row": None, "history": [], "error": None}
    if not DB_PATH.exists():
        result["error"] = "bot_state.db not found"
        return result

    try:
        uri = f"{DB_PATH.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=0.75)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        rows = cur.execute("SELECT * FROM risk_state ORDER BY id ASC LIMIT 30").fetchall()
        conn.close()
        result["connected"] = True
        if rows:
            result["history"] = [dict(r) for r in rows]
            result["row"] = result["history"][-1]
    except Exception as exc:
        result["error"] = str(exc)

    return result


def compute_session_countdown(now_ny: datetime) -> dict:
    # Countdown to the bot's next milestone (times from config.py)
    def at(mins_of_day: int, day: datetime) -> datetime:
        return day.replace(hour=mins_of_day // 60, minute=mins_of_day % 60, second=0, microsecond=0)

    milestones = [
        (RANGE_START_MIN, f"{RANGE_START_HHMM} ET RANGE START"),
        (RANGE_END_MIN, f"{RANGE_END_HHMM} ET RANGE LOCK"),
        (BK_CLOSE_MIN, f"{BREAKOUT_CLOSE_HHMM} ET BREAKOUT CLOSE"),
        (CF_CLOSE_MIN, f"{CONFIRM_CLOSE_HHMM} ET CONFIRM CLOSE"),
        (EOD_MIN, f"{EOD_FLATTEN_HHMM} ET EOD FLATTEN"),
    ]

    target, label = None, ""
    if now_ny.weekday() < 5:
        for m_min, m_label in milestones:
            if now_ny < at(m_min, now_ny):
                target, label = at(m_min, now_ny), m_label
                break
    if target is None:
        days_ahead = 1
        while (now_ny + timedelta(days=days_ahead)).weekday() >= 5:
            days_ahead += 1
        target = at(RANGE_START_MIN, now_ny + timedelta(days=days_ahead))
        label = f"NEXT {RANGE_START_HHMM} ET RANGE START"

    secs = max(0, int((target - now_ny).total_seconds()))
    hrs, rem = divmod(secs, 3600)
    mins, s = divmod(rem, 60)
    day_progress_pct = round(((now_ny.hour * 60 + now_ny.minute) / 1440.0) * 100.0, 2)
    return {
        "label": label,
        "countdown": f"{hrs:02d}:{mins:02d}:{s:02d}",
        "seconds_left": secs,
        "day_progress_pct": day_progress_pct,
    }


def build_monte_carlo_fan(current_nav: float, starting_eq: float, history_rows: list) -> dict:
    base_nav = current_nav if current_nav > 0 else (starting_eq if starting_eq > 0 else 100000.0)
    unit_risk = round(base_nav * 0.005, 2)

    realized = []
    for r in history_rows[-12:]:
        eq = float(r.get("day_start_equity") or base_nav)
        realized.append(round(eq, 2))
    if not realized or realized[-1] != round(base_nav, 2):
        realized.append(round(base_nav, 2))

    # Ladder: 30% @ 1R, 30% @ 1.5R, 30% @ 2R; stop to entry at 1R; 10% runner exits at BE (0R).
    #   TP1 then BE = 0.30R | TP1+TP2 then BE = 0.75R | all three TPs, runner at BE = 1.35R
    outcomes_r = [-1.0, -1.0, -1.0, -1.0, 0.30, 0.30, 0.75, 0.75, 1.35, 1.35]
    steps = 20
    runs = 160
    rng = random.Random(42)

    paths = []
    for _ in range(runs):
        nav = base_nav
        curve = [nav]
        for _ in range(steps):
            r_mult = rng.choice(outcomes_r)
            nav = round(nav + r_mult * unit_risk, 2)
            curve.append(nav)
        paths.append(curve)

    p10, p25, p50, p75, p90 = [], [], [], [], []
    for step_idx in range(steps + 1):
        col = sorted(p[step_idx] for p in paths)
        p10.append(col[int(runs * 0.10)])
        p25.append(col[int(runs * 0.25)])
        p50.append(col[int(runs * 0.50)])
        p75.append(col[int(runs * 0.75)])
        p90.append(col[int(runs * 0.90)])

    profitable_runs = sum(1 for p in paths if p[-1] > base_nav)
    prob_profit = round((profitable_runs / runs) * 100.0, 1)
    ev_per_trade_r = round(sum(outcomes_r) / len(outcomes_r), 2)

    return {
        "realized": realized,
        "p10": p10,
        "p25": p25,
        "p50": p50,
        "p75": p75,
        "p90": p90,
        "median_end": p50[-1],
        "prob_profit": prob_profit,
        "ev_r": ev_per_trade_r,
        "unit_risk": unit_risk,
    }


def build_telemetry_payload(selected_pair: str = PAIRS[0]) -> dict:
    global _LAST_LATENCY_MS
    now_ny = datetime.now(NY_TZ)
    db = read_risk_state()
    rs = db["row"] or {}

    mins = now_ny.hour * 60 + now_ny.minute
    is_weekday = now_ny.weekday() < 5
    if not is_weekday:
        session_phase = "WEEKEND // STANDBY"
        engine_mode = "STANDBY"
    elif RANGE_START_MIN <= mins < RANGE_END_MIN:
        session_phase = f"{RANGE_START_HHMM}-{RANGE_END_HHMM} ET // BUILDING RANGE"
        engine_mode = "RANGING"
    elif RANGE_END_MIN <= mins < CF_CLOSE_MIN:
        session_phase = f"RANGE LOCKED // {BREAKOUT_CLOSE_HHMM} BREAKOUT, {CONFIRM_CLOSE_HHMM} CONFIRM"
        engine_mode = "SCANNING"
    elif CF_CLOSE_MIN <= mins < EOD_MIN:
        session_phase = f"MANAGING TRADES // FLATTEN {EOD_FLATTEN_HHMM} ET"
        engine_mode = "MANAGING"
    else:
        session_phase = "OFF-SESSION // WATCHING"
        engine_mode = "STANDBY"

    starting_eq = float(rs.get("starting_equity") or 0.0)
    day_start_eq = float(rs.get("day_start_equity") or starting_eq)
    trades_today = int(rs.get("trades_today") or 0)
    risk_used_usd = float(rs.get("risk_used_today_usd") or 0.0)
    daily_halted = bool(rs.get("daily_halted") or 0)
    account_blown = bool(rs.get("account_blown") or 0)
    halt_reason = str(rs.get("halt_reason") or "").strip()
    session_date = str(rs.get("session_date") or now_ny.strftime("%Y-%m-%d"))

    live_nav = day_start_eq
    unrealized_pl = 0.0
    open_trade_count = 0
    oanda_ok = False
    client = get_oanda_client()
    if client is not None:
        try:
            t0 = time.perf_counter()
            acct = client.get_account_summary()
            _LAST_LATENCY_MS = max(1, int(round((time.perf_counter() - t0) * 1000)))
            live_nav = acct["nav"]
            unrealized_pl = acct["unrealized_pl"]
            open_trade_count = acct["open_trade_count"]
            oanda_ok = True
        except Exception:
            oanda_ok = False

    day_pnl_usd = round(live_nav - day_start_eq, 2) if day_start_eq > 0 else 0.0
    total_pnl_usd = round(live_nav - starting_eq, 2) if starting_eq > 0 else 0.0
    daily_risk_cap_usd = round((day_start_eq or live_nav or 100000.0) * 0.01, 2)

    if account_blown:
        engine_mode = "BLOWN_LOCK"
    elif daily_halted:
        engine_mode = "HALTED"
    elif open_trade_count > 0:
        engine_mode = "IN_TRADE"

    bot_states = read_bot_pair_states()
    if selected_pair not in PAIRS:
        selected_pair = PAIRS[0]
    quotes = get_all_pricing()
    pair_snapshots = {
        p: apply_bot_state(
            get_pair_market_data(p, quotes.get(p), include_candles=(p == selected_pair)),
            bot_states.get(p),
            now_ny,
        )
        for p in PAIRS
    }
    active_market = pair_snapshots[selected_pair]
    bot_live = any(s["bot_live"] for s in pair_snapshots.values())
    today_str = now_ny.strftime("%Y-%m-%d")
    radar = [build_radar_entry(pair_snapshots[p], today_str) for p in PAIRS]

    thought_log = [
        {
            "time": now_ny.strftime("%H:%M:%S"),
            "tag": "RISK_STATE",
            "text": f"Session {session_date} | NAV ${live_nav:,.2f} (Day Start ${day_start_eq:,.2f}) | Trades: {trades_today}",
            "tone": "emerald" if not daily_halted else "amber",
        },
        {
            "time": now_ny.strftime("%H:%M:%S"),
            "tag": "RISK_BUDGET",
            "text": f"Risk deployed: ${risk_used_usd:,.2f} / ${daily_risk_cap_usd:,.2f} cap | Open: {open_trade_count} | Latency: {_LAST_LATENCY_MS}ms",
            "tone": "cyan",
        },
        {
            "time": RANGE_END_HHMM + ":00",
            "tag": "ORB_QUALITY",
            "text": f"{active_market['instrument']} ORB {active_market['orb_height_pips'] or '-'}p vs {active_market['orb_avg_pips'] or '-'}p avg ({active_market['orb_quality']}) [{active_market['range_source']}]",
            "tone": "emerald",
        },
    ]
    if not bot_live:
        thought_log.insert(
            0,
            {
                "time": now_ny.strftime("%H:%M:%S"),
                "tag": "BOT_OFFLINE",
                "text": "No live update from main.py in the last 2 min - showing HUD-calculated range (same 08:00-09:30 rule).",
                "tone": "amber",
            },
        )
    for p in PAIRS:
        b = pair_snapshots[p].get("bot")
        if b and b.get("last_event"):
            ev = b["last_event"]
            # Event lines look like "[YYYY-MM-DD HH:MM:SS ET] [SYM] message"
            ev_time = ev[12:20] if ev.startswith("[") and len(ev) > 20 else now_ny.strftime("%H:%M:%S")
            ev_text = ev.split("] ", 2)[-1]
            thought_log.append(
                {"time": ev_time, "tag": f"BOT_{p}", "text": ev_text, "tone": "cyan"}
            )
    if halt_reason and ".exe" not in halt_reason.lower():
        thought_log.insert(
            0,
            {
                "time": now_ny.strftime("%H:%M:%S"),
                "tag": "HALT_ALERT",
                "text": f"Daily halt active: {halt_reason}",
                "tone": "amber",
            },
        )

    action_tape = []
    proximity_gauges = []
    ribbon_items = []

    for p in PAIRS:
        snap = pair_snapshots[p]
        dec = snap["decimals"]
        px = snap["pricing"]
        mid_str = f"{px['mid']:.{dec}f}" if px else "-"
        bid_ask_str = f"{px['bid']:.{dec}f}/{px['ask']:.{dec}f}" if px else "SYNCING"
        spr_str = f"{snap['spread_pips']:.1f}p" if snap["spread_pips"] is not None else "-"
        orb_str = (
            f"{snap['orb_low']:.{dec}f} - {snap['orb_high']:.{dec}f}"
            if (snap["orb_low"] is not None and snap["orb_high"] is not None)
            else "PENDING ORB"
        )
        dist_str = (
            f"dH:{snap['dist_high_pips']:+.1f}p dL:{snap['dist_low_pips']:+.1f}p"
            if (snap["dist_high_pips"] is not None and snap["dist_low_pips"] is not None)
            else "ORB WAIT"
        )
        action_tape.append(
            {
                "symbol": p,
                "mid": mid_str,
                "spread": spr_str,
                "orb_range": orb_str,
                "legs": "30/30/30/10",
                "status": describe_pair_status(snap),
            }
        )
        proximity_gauges.append(
            {
                "symbol": p,
                "dist_high": snap["dist_high_pips"],
                "dist_low": snap["dist_low_pips"],
                "proximity_pct": snap["proximity_pct"],
                "spread_pips": snap["spread_pips"],
                "spread_history": snap["spread_history"],
                "breakout_active": snap["breakout_active"],
            }
        )
        ribbon_items.append(f"{p} {bid_ask_str} ({spr_str}) · {dist_str} · ORB {snap['orb_height_pips'] or '-'}p [{snap['orb_quality']}]")

    ribbon_items.append(f"OANDA V20 LATENCY: {_LAST_LATENCY_MS}ms")
    ribbon_items.append(
        f"RISK_STATE [{session_date}]: NAV ${live_nav:,.2f} · TRADES {trades_today} · OPEN {open_trade_count} · "
        f"RISK ${risk_used_usd:.2f}/${daily_risk_cap_usd:.0f} · HALTED={daily_halted}"
    )
    ribbon_items.append("SHORTCUTS: [1-9, 0] PAIR · [F] FOCUS MODE · [S] SIMULATOR · [P] MUSIC · [M] CHIME · [T] THEME · [C] CRT")

    any_breakout = any(pair_snapshots[p]["breakout_active"] for p in PAIRS)

    return {
        "ny_time": now_ny.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "session_phase": session_phase,
        "engine_mode": engine_mode,
        "db_connected": db["connected"],
        "bot_live": bot_live,
        "oanda_connected": oanda_ok,
        "latency_ms": _LAST_LATENCY_MS,
        "selected_pair": active_market["instrument"],
        "pairs": PAIRS,
        "countdown": compute_session_countdown(now_ny),
        "alert_signals": {
            "open_trades": open_trade_count,
            "trades_today": trades_today,
            "any_breakout": any_breakout,
        },
        "metrics": {
            "live_nav": live_nav,
            "day_pnl_usd": day_pnl_usd,
            "total_pnl_usd": total_pnl_usd,
            "unrealized_pl": unrealized_pl,
            "trades_today": trades_today,
            "risk_used_usd": risk_used_usd,
            "daily_risk_cap_usd": daily_risk_cap_usd,
            "open_trades": open_trade_count,
        },
        "proximity_gauges": proximity_gauges,
        "monte_carlo": build_monte_carlo_fan(live_nav, starting_eq, db["history"]),
        "radar": radar,
        "radar_center": {
            "engine_mode": engine_mode,
            "bot_live": bot_live,
            "daily_halted": daily_halted,
            "account_blown": account_blown,
            "open_trades": open_trade_count,
        },
        "thought_log": thought_log,
        "action_tape": action_tape,
        "ribbon_items": ribbon_items,
        "market": active_market,
    }


class HudHandler(BaseHTTPRequestHandler):
    def _send_json(self, obj: dict, status: int = 200) -> None:
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path not in ("/api/spotify", "/api/alerts"):
            self.send_response(404)
            self.end_headers()
            return
        # The custom header forces a CORS preflight, which this server never
        # approves, so other websites open in the browser can't press buttons here.
        if self.headers.get("X-HUD-Request") != "1":
            self._send_json({"ok": False, "message": "forbidden"}, 403)
            return
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 4096)
            body = json.loads(self.rfile.read(length) or b"{}")
            action = str(body.get("action") or "")
            link = str(body.get("link") or "")
        except (ValueError, TypeError):
            self._send_json({"ok": False, "message": "bad request"}, 400)
            return
        if parsed.path == "/api/alerts":
            if action == "toggle":
                trade_alerts.set_enabled(not trade_alerts.is_enabled())
                self._send_json({"ok": True, "message": ""})
            elif action == "test":
                self._send_json(trade_alerts.test_alert())
            else:
                self._send_json({"ok": False, "message": f"Unknown action: {action}"})
            return
        self._send_json(spotify_control.run_action(action, link))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/spotify":
            self._send_json(spotify_control.get_status())
            return

        if parsed.path == "/api/alerts":
            self._send_json(
                {
                    "available": trade_alerts.platform_supported(),
                    "enabled": trade_alerts.is_enabled(),
                    "recent": trade_alerts.recent_alerts(),
                }
            )
            return

        if parsed.path == "/api/state":
            qs = parse_qs(parsed.query)
            pair = qs.get("pair", [PAIRS[0]])[0]
            payload = json.dumps(build_telemetry_payload(pair)).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return

        if parsed.path in ("/", "/index.html"):
            body = HTML_PATH.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args) -> None:
        return


def main() -> None:
    server = ThreadingHTTPServer((HOST, PORT), HudHandler)
    url = f"http://{HOST}:{PORT}"
    print(f"Day Trade Dan's Trading Hub live at {url}")
    print("Press Ctrl+C in this terminal to stop the HUD server.")
    trade_alerts.start(DB_PATH)
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down HUD server.")
        server.server_close()


if __name__ == "__main__":
    main()