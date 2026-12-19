"""Offline checks for trade_alerts.py (project #6). No OANDA, no speakers.

Run:  .venv/bin/python trade_alerts_test.py   -> prints ALL TRADE ALERT CHECKS PASSED.
"""

from pathlib import Path
import tempfile
import wave

import trade_alerts as ta

TODAY = "2026-12-21"


def row(status="FLAT", trade="T1", direction=1, hits=None, reason=None, date=TODAY):
    return {
        "session_date": date,
        "pos_status": status,
        "trade_id": trade if status != "FLAT" else None,
        "direction": direction,
        "exit_reason": reason,
        "targets": [{"label": f"TP{i + 1}", "hit": h} for i, h in enumerate(hits or [])],
    }


def events(prev, cur):
    return [(e["kind"], e["text"]) for e in ta.detect_events({"EUR_USD": prev}, {"EUR_USD": cur}, TODAY)]


def test_wording() -> None:
    assert ta.spoken_pair("EUR_USD") == "euro dollar"
    assert ta.spoken_pair("USD_JPY") == "dollar yen"
    assert ta.spoken_pair("GBP_JPY") == "pound yen"
    assert ta.spoken_pair("XAU_USD") == "X A U dollar"


def test_open() -> None:
    assert events(row("FLAT"), row("OPEN", direction=1, hits=[False] * 3)) == [("open", "euro dollar long opened.")]
    assert events(row("FLAT"), row("OPEN", direction=-1)) == [("open", "euro dollar short opened.")]
    # A different trade on the same pair counts as a new open
    assert events(row("OPEN", trade="T1"), row("OPEN", trade="T2")) == [("open", "euro dollar long opened.")]
    # Nothing changed -> nothing said
    assert events(row("OPEN", hits=[False] * 3), row("OPEN", hits=[False] * 3)) == []


def test_orb_partial_take_profits() -> None:
    prev = row("OPEN", hits=[False, False, False])
    assert events(prev, row("OPEN", hits=[True, False, False])) == [("take_profit", "euro dollar take profit 1.")]
    assert events(prev, row("OPEN", hits=[True, True, False])) == [("take_profit", "euro dollar take profit 1, 2.")]
    # Already-hit targets are not repeated
    assert events(row("OPEN", hits=[True, False, False]), row("OPEN", hits=[True, True, False])) == [
        ("take_profit", "euro dollar take profit 2.")
    ]


def test_closes() -> None:
    prev = row("OPEN", hits=[False])
    assert events(prev, row("CLOSED", hits=[False], reason="STOP LOSS")) == [("stop", "euro dollar stopped out.")]
    assert events(prev, row("CLOSED", hits=[False], reason="BREAK-EVEN STOP")) == [
        ("neutral", "euro dollar closed at break even.")
    ]
    assert events(prev, row("CLOSED", hits=[False], reason="EOD FLATTEN")) == [
        ("neutral", "euro dollar closed for the end of the day.")
    ]
    assert events(prev, row("CLOSED", hits=[False], reason="CLOSED WHILE BOT WAS OFFLINE")) == [
        ("neutral", "euro dollar trade closed.")
    ]
    # Fade bot: single target hit and trade closed in the same poll -> one combined alert
    assert events(prev, row("CLOSED", hits=[True], reason="TAKE PROFIT")) == [
        ("take_profit", "euro dollar take profit, trade closed.")
    ]
    # Closed row seen for the first time (HUD restarted after the close) -> silent
    assert events(row("FLAT"), row("CLOSED", reason="STOP LOSS")) == []


def test_ignores_other_days() -> None:
    assert events(row("FLAT", date="2026-12-18"), row("OPEN", date="2026-12-18")) == []
    # New day reset of a closed row -> silent
    assert events(row("CLOSED", reason="STOP LOSS", date="2026-12-18"), row("FLAT")) == []


def test_tone_files() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        ta.CACHE_DIR = Path(tmp)
        for kind in ("open", "take_profit", "stop", "neutral"):
            path = ta._tone_file(kind)
            with wave.open(str(path)) as wav:
                secs = wav.getnframes() / wav.getframerate()
                assert wav.getnchannels() == 1 and 0.3 < secs < 1.5, (kind, secs)


if __name__ == "__main__":
    test_wording()
    test_open()
    test_orb_partial_take_profits()
    test_closes()
    test_ignores_other_days()
    test_tone_files()
    print("ALL TRADE ALERT CHECKS PASSED.")
