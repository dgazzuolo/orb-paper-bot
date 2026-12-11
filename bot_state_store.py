"""
Per-pair live strategy state shared between the bot (writer) and the web HUD (reader).

The bot writes one row per instrument to the `pair_state` table in bot_state.db after
every poll. The HUD reads it read-only so it shows exactly what the bot is doing
(range, breakout direction, entry, stop, targets hit) instead of re-deriving it.
"""
import json
import sqlite3
from datetime import datetime
from typing import Any, Dict, List, Optional

import pytz

NY_TZ = pytz.timezone("America/New_York")

# Mirrors the Pine Script state machine used in strategy.py
PHASE_LABELS = {
    0: "IDLE",
    1: "BUILDING RANGE",
    2: "RANGE LOCKED",
    3: "BREAKOUT - AWAITING CONFIRM",
    4: "NO BREAKOUT",
    5: "CONFIRMED",
    6: "NOT CONFIRMED",
}

# A row older than this means the bot process is not running / not polling.
STALE_AFTER_SECONDS = 120

_COLUMNS = [
    "instrument", "session_date", "phase", "phase_label",
    "range_hi", "range_lo", "range_mid", "bk_dir", "bk_close",
    "pos_status", "exit_reason", "trade_id", "direction",
    "entry_price", "entry_time", "stop_price", "r_distance",
    "initial_units", "remaining_units", "moved_to_be",
    "targets_json", "last_event", "updated_at",
]


def init_pair_state_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pair_state (
            instrument TEXT PRIMARY KEY,
            session_date TEXT NOT NULL,
            phase INTEGER NOT NULL,
            phase_label TEXT NOT NULL,
            range_hi REAL,
            range_lo REAL,
            range_mid REAL,
            bk_dir INTEGER NOT NULL DEFAULT 0,
            bk_close REAL,
            pos_status TEXT NOT NULL DEFAULT 'FLAT',
            exit_reason TEXT,
            trade_id TEXT,
            direction INTEGER,
            entry_price REAL,
            entry_time TEXT,
            stop_price REAL,
            r_distance REAL,
            initial_units INTEGER,
            remaining_units INTEGER,
            moved_to_be INTEGER NOT NULL DEFAULT 0,
            targets_json TEXT NOT NULL DEFAULT '[]',
            last_event TEXT,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()


def save_pair_states(conn: sqlite3.Connection, snapshots: List[Dict[str, Any]]) -> None:
    now_iso = datetime.now(NY_TZ).isoformat(timespec="seconds")
    placeholders = ", ".join("?" for _ in _COLUMNS)
    updates = ", ".join(f"{c} = excluded.{c}" for c in _COLUMNS if c != "instrument")
    sql = (
        f"INSERT INTO pair_state ({', '.join(_COLUMNS)}) VALUES ({placeholders}) "
        f"ON CONFLICT(instrument) DO UPDATE SET {updates}"
    )
    rows = []
    for snap in snapshots:
        row = dict(snap)
        row["targets_json"] = json.dumps(row.pop("targets", []))
        row["moved_to_be"] = int(bool(row.get("moved_to_be")))
        row["updated_at"] = now_iso
        rows.append(tuple(row.get(c) for c in _COLUMNS))
    conn.executemany(sql, rows)
    conn.commit()


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    d = dict(row)
    try:
        d["targets"] = json.loads(d.pop("targets_json") or "[]")
    except (TypeError, ValueError):
        d["targets"] = []
    d["moved_to_be"] = bool(d.get("moved_to_be"))
    return d


def load_pair_states(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    """Returns {instrument: state_dict}. Empty if the table does not exist yet."""
    cur = conn.cursor()
    cur.row_factory = sqlite3.Row  # cursor-level, so the caller's connection is untouched
    try:
        rows = cur.execute("SELECT * FROM pair_state").fetchall()
    except sqlite3.OperationalError:
        return {}
    return {r["instrument"]: _row_to_dict(r) for r in rows}


def is_stale(state: Optional[Dict[str, Any]], now_ny: Optional[datetime] = None) -> bool:
    if not state or not state.get("updated_at"):
        return True
    try:
        updated = datetime.fromisoformat(state["updated_at"])
    except ValueError:
        return True
    now_ny = now_ny or datetime.now(NY_TZ)
    return (now_ny - updated).total_seconds() > STALE_AFTER_SECONDS
