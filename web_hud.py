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

HOST = "127.0.0.1"
PORT = 8050
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "bot_state.db"
HTML_PATH = BASE_DIR / "hud.html"
NY_TZ = pytz.timezone("America/New_York")
PAIRS = ["EUR_USD", "GBP_USD", "USD_JPY", ]

_OANDA_CLIENT = None
_PAIR_CACHE: dict = {}
_SPREAD_HISTORY: dict = {p: [] for p in PAIRS}
_LAST_LATENCY_MS: int = 0


def get_oanda_client():
    global _OANDA_CLIENT
    if _OANDA_CLIENT is None and OandaPracticeClient is not None:
        try:
            _OANDA_CLIENT = OandaPracticeClient()
        except Exception:
            _OANDA_CLIENT = None
    return _OANDA_CLIENT


def get_pair_market_data(instrument: str) -> dict:
    global _LAST_LATENCY_MS
    if instrument not in PAIRS:
        instrument = "EUR_USD"

    now_ts = datetime.now().timestamp()
    cached = _PAIR_CACHE.get(instrument)
    if cached and (now_ts - cached["ts"]) < 10.0:
        return cached["data"]

    client = get_oanda_client()
    dec = 3 if instrument.endswith("JPY") else 5
    pip_mult = 100.0 if dec == 3 else 10000.0

    data = {
        "instrument": instrument,
        "candles": [],
        "pricing": None,
        "spread_pips": None,
        "spread_history": _SPREAD_HISTORY[instrument][-24:],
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

    if client is not None:
        try:
            t0 = time.perf_counter()
            px = client.get_pricing(instrument)
            _LAST_LATENCY_MS = max(1, int(round((time.perf_counter() - t0) * 1000)))
            data["pricing"] = px
            sp_pips = round(px["spread"] * pip_mult, 2)
            data["spread_pips"] = sp_pips
            hist = _SPREAD_HISTORY[instrument]
            hist.append(sp_pips)
            if len(hist) > 30:
                del hist[0]
            data["spread_history"] = list(hist)
        except Exception:
            pass

        try:
            raw = client.get_candles(instrument=instrument, granularity="M5", count=300, only_complete=False)
            orb_candles = [
                c for c in raw
                if c["time_ny"].hour == 9 and c["time_ny"].minute in (30, 35, 40)
            ]
            if orb_candles:
                by_day: dict = {}
                for c in orb_candles:
                    d_key = c["time_ny"].date()
                    by_day.setdefault(d_key, []).append(c)

                sorted_days = sorted(by_day.keys())
                day_ranges = [
                    (max(x["high"] for x in by_day[d]) - min(x["low"] for x in by_day[d])) * pip_mult
                    for d in sorted_days
                ]
                avg_pips = round(sum(day_ranges) / len(day_ranges), 1) if day_ranges else None
                data["orb_avg_pips"] = avg_pips

                latest_orb_date = sorted_days[-1]
                day_orb = by_day[latest_orb_date]
                orb_h = max(c["high"] for c in day_orb)
                orb_l = min(c["low"] for c in day_orb)
                orb_h_pips = round((orb_h - orb_l) * pip_mult, 1)

                data["orb_high"] = orb_h
                data["orb_low"] = orb_l
                data["orb_date"] = latest_orb_date.strftime("%Y-%m-%d")
                data["orb_height_pips"] = orb_h_pips

                if avg_pips and avg_pips > 0:
                    ratio = orb_h_pips / avg_pips
                    if ratio < 0.72:
                        data["orb_quality"] = "TIGHT COIL"
                    elif ratio > 1.32:
                        data["orb_quality"] = "WIDE / EXPANDED"
                    else:
                        data["orb_quality"] = "BALANCED"

                if data["pricing"]:
                    mid = data["pricing"]["mid"]
                    d_hi = round((orb_h - mid) * pip_mult, 1)
                    d_lo = round((mid - orb_l) * pip_mult, 1)
                    data["dist_high_pips"] = d_hi
                    data["dist_low_pips"] = d_lo
                    nearest = min(abs(d_hi), abs(d_lo))
                    data["proximity_pct"] = round(max(5.0, min(100.0, (1.0 - nearest / 25.0) * 100.0)), 1)
                    data["breakout_active"] = (mid > orb_h) or (mid < orb_l)

            recent = raw[-36:]
            data["candles"] = [
                {
                    "time": c["time_ny"].strftime("%H:%M"),
                    "is_orb": (
                        data["orb_date"] is not None
                        and c["time_ny"].strftime("%Y-%m-%d") == data["orb_date"]
                        and c["time_ny"].hour == 9
                        and c["time_ny"].minute in (30, 35, 40)
                    ),
                    "o": c["open"],
                    "h": c["high"],
                    "l": c["low"],
                    "c": c["close"],
                }
                for c in recent
            ]
        except Exception:
            if cached:
                return cached["data"]

    _PAIR_CACHE[instrument] = {"ts": now_ts, "data": data}
    return data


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
    target = now_ny
    label = "NEXT ORB OPEN"

    open_930 = now_ny.replace(hour=9, minute=30, second=0, microsecond=0)
    lock_945 = now_ny.replace(hour=9, minute=45, second=0, microsecond=0)
    close_1200 = now_ny.replace(hour=12, minute=0, second=0, microsecond=0)

    if now_ny.weekday() >= 5:
        days_ahead = 7 - now_ny.weekday()
        target = (now_ny + timedelta(days=days_ahead)).replace(hour=9, minute=30, second=0, microsecond=0)
        label = "MON 09:30 ET OPEN"
    elif now_ny < open_930:
        target = open_930
        label = "09:30 ET RANGE OPEN"
    elif now_ny < lock_945:
        target = lock_945
        label = "09:45 ET ORB LOCK"
    elif now_ny < close_1200:
        target = close_1200
        label = "12:00 ET WINDOW END"
    else:
        next_day = now_ny + timedelta(days=3 if now_ny.weekday() == 4 else 1)
        target = next_day.replace(hour=9, minute=30, second=0, microsecond=0)
        label = "NEXT 09:30 ET OPEN"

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


def build_telemetry_payload(selected_pair: str = "EUR_USD") -> dict:
    global _LAST_LATENCY_MS
    now_ny = datetime.now(NY_TZ)
    db = read_risk_state()
    rs = db["row"] or {}

    mins = now_ny.hour * 60 + now_ny.minute
    is_weekday = now_ny.weekday() < 5
    if not is_weekday:
        session_phase = "WEEKEND // STANDBY"
        engine_mode = "STANDBY"
    elif 9 * 60 + 30 <= mins < 9 * 60 + 45:
        session_phase = "09:30-09:45 ET // ORB LOCKING"
        engine_mode = "LOCKING"
    elif 9 * 60 + 45 <= mins <= 12 * 60:
        session_phase = "NY ORB ACTIVE WINDOW"
        engine_mode = "SCANNING"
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

    pair_snapshots = {p: get_pair_market_data(p) for p in PAIRS}
    active_market = pair_snapshots.get(selected_pair, pair_snapshots["EUR_USD"])

    shell_nodes = [
        {"label": "EUR_USD ORB", "state": "active" if pair_snapshots["EUR_USD"]["orb_high"] else "armed"},
        {"label": "GBP_USD ORB", "state": "active" if pair_snapshots["GBP_USD"]["orb_high"] else "armed"},
        {"label": "USD_JPY ORB", "state": "active" if pair_snapshots["USD_JPY"]["orb_high"] else "armed"},
        {"label": "M15 RANGE", "state": "active" if (9 * 60 + 30 <= mins <= 12 * 60 and is_weekday) else "armed"},
        {"label": "M5 BREAKOUT", "state": "active" if open_trade_count > 0 else "armed"},
        {"label": "SPREAD GATE", "state": "active" if oanda_ok else "armed"},
        {"label": "DAILY HALT", "state": "blocked" if daily_halted else "active"},
        {"label": "DRAWDOWN CAP", "state": "blocked" if account_blown else "active"},
        {"label": "VAR BE +1.0R", "state": "active" if open_trade_count > 0 else "armed"},
        {"label": "TP1 30% @1R", "state": "armed"},
        {"label": "TP2 30% @1.5R", "state": "armed"},
        {"label": "TP3 30% @2R", "state": "armed"},
        {"label": "RUNNER 10% BE/EOD", "state": "armed"},
        {"label": "OANDA V20", "state": "active" if oanda_ok else "armed"},
    ]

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
            "time": "09:30:00",
            "tag": "ORB_QUALITY",
            "text": f"{active_market['instrument']} ORB {active_market['orb_height_pips'] or '-'}p vs {active_market['orb_avg_pips'] or '-'}p avg ({active_market['orb_quality']})",
            "tone": "emerald",
        },
    ]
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
                "status": "IN_TRADE" if open_trade_count > 0 else "SCANNING",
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
    ribbon_items.append("SHORTCUTS: [1/2/3] PAIR · [F] FOCUS MODE · [S] SIMULATOR · [M] CHIME · [T] THEME · [C] CRT")

    any_breakout = any(pair_snapshots[p]["breakout_active"] for p in PAIRS)

    return {
        "ny_time": now_ny.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "session_phase": session_phase,
        "engine_mode": engine_mode,
        "db_connected": db["connected"],
        "oanda_connected": oanda_ok,
        "latency_ms": _LAST_LATENCY_MS,
        "selected_pair": active_market["instrument"],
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
        "shell_nodes": shell_nodes,
        "thought_log": thought_log,
        "action_tape": action_tape,
        "ribbon_items": ribbon_items,
        "market": active_market,
    }


class HudHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/state":
            qs = parse_qs(parsed.query)
            pair = qs.get("pair", ["EUR_USD"])[0]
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
    print(f"ORB Quant Command Center HUD live at {url}")
    print("Press Ctrl+C in this terminal to stop the HUD server.")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down HUD server.")
        server.server_close()


if __name__ == "__main__":
    main()