"""
Read-only trade history report for this bot's OANDA practice account.

Lists every closed trade (oldest first) with P/L and an approximate R multiple,
then totals. It never places, changes or closes anything.

    .venv/bin/python all_trades.py            # Linux
    .venv\\Scripts\\python.exe all_trades.py    # Windows

R is approximate: P/L divided by 0.3% of the current balance (the bot's
per-trade risk), so it drifts slightly as the balance changes.
"""
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import dotenv_values

ET = ZoneInfo("America/New_York")
RISK_PCT = 0.003

env = dotenv_values(Path(__file__).resolve().parent / ".env")
session = requests.Session()
session.headers.update(
    {
        "Authorization": f"Bearer {env['OANDA_API_TOKEN']}",
        "Accept-Datetime-Format": "UNIX",
    }
)
base = f"https://api-fxpractice.oanda.com/v3/accounts/{env['OANDA_ACCOUNT_ID']}"


def get(path: str, **params) -> dict:
    resp = session.get(f"{base}{path}", params=params, timeout=15)
    if not resp.ok:
        raise SystemExit(f"OANDA error {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def ny(ts: str) -> datetime:
    return datetime.fromtimestamp(float(ts), ET)


print("Fetching trades...")
balance = float(get("/summary")["account"]["balance"])
risk_usd = balance * RISK_PCT
trades = sorted(
    get("/trades", state="CLOSED", count=500)["trades"],
    key=lambda t: float(t["openTime"]),
)

total = 0.0
wins = losses = 0
for t in trades:
    pl = float(t["realizedPL"]) + float(t.get("financing", 0))
    total += pl
    wins += pl > 0
    losses += pl < 0
    side = "LONG" if float(t["initialUnits"]) > 0 else "SHORT"
    print(
        f"{ny(t['openTime']):%m-%d %H:%M}  {t['instrument']:8} {side:5} "
        f"{t['price']:>9} -> {t.get('averageClosePrice', '?'):>9}  "
        f"closed {ny(t['closeTime']):%H:%M}  ${pl:9.2f}  ~{pl / risk_usd:+.2f}R"
    )

print(
    f"\n{len(trades)} trades ({wins} wins, {losses} losses), "
    f"total ${total:,.2f} (~{total / risk_usd:+.2f}R) | balance ${balance:,.2f}"
)
