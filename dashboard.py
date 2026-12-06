import sqlite3
import time
from datetime import datetime
from pathlib import Path

import pytz
from rich.console import Console
from rich.layout import Layout
from rich. live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

DB_PATH = Path(__file__).resolve().parent / "bot_state.db"
NY_TZ = pytz.timezone("America/New_York")


def query_state() -> dict:
    data = {
        "connected": False,
        "tables": [],
        "rows": [],
        "error": None,
    }
    if not DB_PATH.exists():
        data["error"] = f"Waiting for database: {DB_PATH.name}"
        return data

    try:
        uri = f"{DB_PATH.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        tables = [
            r["name"]
            for r in cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
        ]
        data["tables"] = tables
        data["connected"] = True

        if tables:
            primary = tables[0]
            rows = [dict(r) for r in cur.execute(f"SELECT * FROM {primary} LIMIT 12").fetchall()]
            data["rows"] = rows
            data["primary_table"] = primary

        conn.close()
    except Exception as exc:
        data["error"] = str(exc)

    return data


def build_hud() -> Layout:
    now_ny = datetime.now(NY_TZ)
    state = query_state()

    layout = Layout()
    layout.split_column(
        Layout(name="header", size=3),
        Layout(name="body"),
        Layout(name="footer", size=3),
    )

    header_text = Text()
    header_text.append(" ORB PAPER DESK // LIVE TELEMETRY HUD ", style="bold white on dark_blue")
    header_text.append(f"   NY TIME: {now_ny.strftime('%Y-%m-%d %H:%M:%S %Z')}", style="bold cyan")
    layout["header"].update(Panel(header_text, border_style="bright_blue"))

    table = Table(expand=True, border_style="green")
    if state["error"]:
        table.add_column("Status")
        table.add_row(f"[yellow]{state['error']}[/yellow]")
    elif not state["rows"]:
        table.add_column("Telemetry")
        table.add_row(
            f"[cyan]Connected to {DB_PATH.name} (Tables: {', '.join(state['tables']) or 'none'}) — standing by for session events.[/cyan]"
        )
    else:
        cols = list(state["rows"][0].keys())
        for col in cols:
            table.add_column(col, style="white")
        for row in state["rows"]:
            table.add_row(*(str(row[c]) for c in cols))

    layout["body"].update(
        Panel(
            table,
            title=f"State Snapshot ({state.get('primary_table', 'bot_state.db')})",
            border_style="green",
        )
    )

    footer_msg = (
        f"DB: {'ONLINE (RO)' if state['connected'] else 'PENDING'}  |  "
        f"Tables: {', '.join(state['tables']) if state['tables'] else '—'}  |  "
        "Press Ctrl+C to exit HUD"
    )
    layout["footer"].update(Panel(footer_msg, border_style="dim"))
    return layout


def main() -> None:
    console = Console()
    with Live(build_hud(), console=console, refresh_per_second=1, screen=True) as live:
        while True:
            live.update(build_hud())
            time.sleep(1.0)


if __name__ == "__main__":
    main()