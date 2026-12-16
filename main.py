import argparse
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import List
import pytz

from bot_state_store import init_pair_state_table, load_pair_states, save_pair_states
from broker_oanda import OandaPracticeClient
from config import EOD_FLATTEN_HHMM, RANGE_START_HHMM, SYMBOLS
from notifier import EmailNotifier
from risk import AccountRiskState, STARTING_EQUITY_USD
from strategy import ORBStrategyEngine

NY_TZ = pytz.timezone("America/New_York")
# Absolute path so the bot and web HUD always share the same DB, whatever the working dir.
DB_PATH = str(Path(__file__).resolve().parent / "bot_state.db")


def _hhmm_to_min(hhmm: str) -> int:
    h, m = map(int, hhmm.strip().split(":"))
    return h * 60 + m


def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS risk_state (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            session_date TEXT NOT NULL,
            starting_equity REAL NOT NULL,
            prev_day_close_balance REAL NOT NULL,
            day_start_equity REAL NOT NULL,
            trades_today INTEGER NOT NULL,
            risk_used_today_usd REAL NOT NULL,
            daily_halted INTEGER NOT NULL,
            account_blown INTEGER NOT NULL,
            halt_reason TEXT NOT NULL,
            eod_reported INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.commit()
    init_pair_state_table(conn)
    return conn


def persist_pair_states(conn: sqlite3.Connection, engine: ORBStrategyEngine) -> None:
    try:
        save_pair_states(conn, [engine.snapshot(sym) for sym in SYMBOLS])
    except Exception as exc:
        print(f"[PAIR STATE] Failed to save live pair state: {exc}")


def load_state(conn: sqlite3.Connection, current_nav: float, today_str: str) -> tuple[AccountRiskState, bool]:
    cur = conn.execute("SELECT * FROM risk_state WHERE id = 1")
    row = cur.fetchone()
    if row is None:
        state = AccountRiskState(
            starting_equity=STARTING_EQUITY_USD,
            prev_day_close_balance=current_nav,
            current_equity=current_nav,
            day_start_equity=current_nav,
        )
        save_state(conn, state, today_str, eod_reported=False)
        return state, False

    (
        _,
        saved_date,
        starting_eq,
        prev_close,
        day_start_eq,
        trades_today,
        risk_used,
        daily_halted,
        account_blown,
        halt_reason,
        eod_reported,
    ) = row

    state = AccountRiskState(
        starting_equity=starting_eq,
        prev_day_close_balance=prev_close,
        current_equity=current_nav,
        day_start_equity=day_start_eq,
        trades_today=trades_today,
        risk_used_today_usd=risk_used,
        daily_halted=bool(daily_halted),
        account_blown=bool(account_blown),
        halt_reason=halt_reason,
    )

    if saved_date != today_str and not state.account_blown:
        state.reset_new_day(current_nav)
        save_state(conn, state, today_str, eod_reported=False)
        return state, False

    return state, bool(eod_reported)


def save_state(
    conn: sqlite3.Connection,
    state: AccountRiskState,
    session_date: str,
    eod_reported: bool,
) -> None:
    conn.execute(
        """
        INSERT INTO risk_state (
            id, session_date, starting_equity, prev_day_close_balance, day_start_equity,
            trades_today, risk_used_today_usd, daily_halted, account_blown, halt_reason, eod_reported
        ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            session_date = excluded.session_date,
            starting_equity = excluded.starting_equity,
            prev_day_close_balance = excluded.prev_day_close_balance,
            day_start_equity = excluded.day_start_equity,
            trades_today = excluded.trades_today,
            risk_used_today_usd = excluded.risk_used_today_usd,
            daily_halted = excluded.daily_halted,
            account_blown = excluded.account_blown,
            halt_reason = excluded.halt_reason,
            eod_reported = excluded.eod_reported
        """,
        (
            session_date,
            state.starting_equity,
            state.prev_day_close_balance,
            state.day_start_equity,
            state.trades_today,
            state.risk_used_today_usd,
            int(state.daily_halted),
            int(state.account_blown),
            state.halt_reason,
            int(eod_reported),
        ),
    )
    conn.commit()


def run_bot(poll_seconds: int = 15, reset_account: bool = False) -> None:
    client = OandaPracticeClient()
    notifier = EmailNotifier()
    conn = init_db()

    if reset_account:
        conn.execute("DELETE FROM risk_state")
        conn.commit()
        print("[RESET] Local risk state cleared. Starting fresh from current OANDA practice balance.")

    summary = client.get_account_summary()
    now_ny = datetime.now(NY_TZ)
    today_str = now_ny.strftime("%Y-%m-%d")

    risk_state, eod_reported = load_state(conn, summary["nav"], today_str)
    engine = ORBStrategyEngine(client=client, risk=risk_state, symbols=SYMBOLS)
    # Pick today's range / open trade back up if the bot was restarted mid-session
    engine.restore(load_pair_states(conn), today_str)
    persist_pair_states(conn, engine)

    range_start_min = _hhmm_to_min(RANGE_START_HHMM)
    eod_min = _hhmm_to_min(EOD_FLATTEN_HHMM)
    critical_alert_sent = False

    print(
        f"ORB Paper Bot started | Account: {summary['id']} | NAV: ${summary['nav']:,.2f} | "
        f"Prev Close: ${risk_state.prev_day_close_balance:,.2f}"
    )

    while True:
        try:
            now_ny = datetime.now(NY_TZ)
            current_date = now_ny.strftime("%Y-%m-%d")
            now_min = now_ny.hour * 60 + now_ny.minute

            # Skip weekends (Sat=5, Sun=6 before 17:00 ET)
            if now_ny.weekday() == 5 or (now_ny.weekday() == 6 and now_ny.hour < 17):
                time.sleep(60)
                continue

            acct = client.get_account_summary()
            live_nav = acct["nav"]

            # Roll over at 08:00 ET on a new trading day
            if current_date != today_str and now_min >= range_start_min:
                today_str = current_date
                eod_reported = False
                critical_alert_sent = False
                risk_state.reset_new_day(live_nav)
                save_state(conn, risk_state, today_str, eod_reported)
                print(f"[{today_str}] New trading session initialized at 08:00 ET | Equity: ${live_nav:,.2f}")

            # Check hard 10% blown-account & 3.9% daily loss limits on every tick
            ok, status_msg = risk_state.evaluate_equity_limits(live_nav)
            if not ok:
                client.close_all_open_trades()
                for sym in SYMBOLS:
                    if engine.sessions[sym].active_pos is not None:
                        engine._close_position(sym, "RISK HALT FLATTEN")
                persist_pair_states(conn, engine)
                save_state(conn, risk_state, today_str, eod_reported)
                if not critical_alert_sent:
                    print(f"[HALT] {status_msg}")
                    notifier.send_critical_alert("Trading Halted", status_msg)
                    critical_alert_sent = True
                if risk_state.account_blown:
                    print("Account blown (10% max loss reached). Exiting bot until --reset-account is run.")
                    break
                time.sleep(poll_seconds)
                continue

            # Process each configured instrument
            for sym in SYMBOLS:
                try:
                    engine.step_symbol(sym)
                except Exception as exc:
                    print(f"[{sym} ERROR] {exc}")
            # Enter today's confirmed setups once every pair has reported (ranked,
            # strongest breakout first, with the per-currency exposure cap)
            try:
                engine.execute_pending()
            except Exception as exc:
                print(f"[ENTRY ERROR] {exc}")
            persist_pair_states(conn, engine)

            # End-of-day close recording & daily email summary (15:55 ET)
            if now_min >= eod_min and not eod_reported:
                eod_acct = client.get_account_summary()
                closing_bal = eod_acct["balance"]
                all_events: List[str] = []
                for sym in SYMBOLS:
                    all_events.extend(engine.sessions[sym].events)

                notifier.send_daily_summary(
                    session_date=today_str,
                    nav=eod_acct["nav"],
                    prev_close=risk_state.prev_day_close_balance,
                    trades_today=risk_state.trades_today,
                    risk_used_usd=risk_state.risk_used_today_usd,
                    events=all_events,
                )
                risk_state.record_eod_close(closing_bal)
                eod_reported = True

            save_state(conn, risk_state, today_str, eod_reported)

        except Exception as exc:
            print(f"[LOOP ERROR] {exc}")

        time.sleep(poll_seconds)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OANDA Opening Range Breakout Paper Trading Bot")
    parser.add_argument("--poll", type=int, default=15, help="Polling interval in seconds (default: 15)")
    parser.add_argument(
        "--reset-account",
        action="store_true",
        help="Reset local risk/blown-account state to start over from current OANDA balance",
    )
    args = parser.parse_args()
    run_bot(poll_seconds=args.poll, reset_account=args.reset_account)