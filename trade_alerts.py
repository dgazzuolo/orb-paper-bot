"""Spoken trade alerts through the Linux PC's speakers (project #6).

A background thread in the HUD server watches this bot's bot_state.db
(read-only, the same pair_state rows the HUD already shows) and announces:

  * a trade opening              -> rising tone + "Range filter. Euro dollar long opened."
  * a take-profit being hit      -> bright tone + "... take profit 1." / "... take profit, trade closed."
  * a stop being hit             -> falling tone + "... stopped out."
  * break-even stop / 15:55 EOD flatten / other closes -> neutral tone + what happened

It never writes to the database, places orders or talks to OANDA. Spotify is
paused while an alert plays and resumed afterwards (only if it was playing).
Alerts from all the bots' HUD servers take turns through a shared lock file, so
two bots announcing at 09:50 don't talk over each other.

The on/off switch is shared by every bot's HUD (default ~/bot/hud_alerts.json,
override with HUD_ALERTS_FILE). Alerts only work on Linux; on Windows the
thread doesn't start and the HUD reports them as unavailable.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime
import json
import math
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import struct
import subprocess
import threading
import time
import wave

import pytz

import spotify_control
from bot_state_store import load_pair_states

try:
    import fcntl  # Linux only: cross-process lock so bots take turns speaking
except ImportError:  # pragma: no cover - Windows
    fcntl = None

try:
    from config import BOT_SPOKEN_NAME
except ImportError:  # pragma: no cover - older config.py
    BOT_SPOKEN_NAME = "Trading bot"

NY_TZ = pytz.timezone("America/New_York")
POLL_SECONDS = 2.0
SPOTIFY_RESUME_DELAY_S = 0.4

SETTINGS_FILE = Path(
    os.environ.get("HUD_ALERTS_FILE")
    or Path(__file__).resolve().parent.parent / "hud_alerts.json"
)
CACHE_DIR = Path.home() / ".cache" / "orb-hud-alerts"
LOCK_FILE = CACHE_DIR / "speaker.lock"

_CURRENCY_NAMES = {
    "EUR": "euro",
    "USD": "dollar",
    "GBP": "pound",
    "JPY": "yen",
    "AUD": "Aussie",
    "NZD": "kiwi",
    "CAD": "Canada",
    "CHF": "Swiss",
}

# kind -> list of (frequency Hz, start s, duration s)
_TONES = {
    "open": [(523.25, 0.00, 0.22), (659.25, 0.11, 0.22), (783.99, 0.22, 0.34)],
    "take_profit": [(783.99, 0.00, 0.16), (987.77, 0.09, 0.16), (1174.66, 0.18, 0.16), (1567.98, 0.27, 0.45)],
    "stop": [(493.88, 0.00, 0.30), (392.00, 0.22, 0.30), (293.66, 0.44, 0.55)],
    "neutral": [(659.25, 0.00, 0.22), (659.25, 0.26, 0.30)],
}

_settings_lock = threading.Lock()
_recent: deque = deque(maxlen=12)
_queue: "queue.Queue[dict]" = queue.Queue()
_started = False


# ---------------------------------------------------------------------------
# Settings (shared on/off switch)
# ---------------------------------------------------------------------------
def is_enabled() -> bool:
    with _settings_lock:
        try:
            return bool(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")).get("enabled", True))
        except (OSError, ValueError, AttributeError):
            return True


def set_enabled(enabled: bool) -> None:
    with _settings_lock:
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"enabled": bool(enabled)}), encoding="utf-8")
        os.replace(tmp, SETTINGS_FILE)


def platform_supported() -> bool:
    return fcntl is not None and bool(_player_command()) and shutil.which("spd-say") is not None


# ---------------------------------------------------------------------------
# Wording
# ---------------------------------------------------------------------------
def spoken_pair(instrument: str) -> str:
    base, _, quote = instrument.partition("_")
    return f"{_CURRENCY_NAMES.get(base, ' '.join(base))} {_CURRENCY_NAMES.get(quote, ' '.join(quote))}"


def _direction_word(direction) -> str:
    try:
        return "long" if int(direction) == 1 else "short"
    except (TypeError, ValueError):
        return ""


def detect_events(prev: dict, cur: dict, today: str) -> list[dict]:
    """Compare two pair_state snapshots ({instrument: row}) and return new events.

    Pure function (no I/O) so it can be unit-tested. Each event:
    {"kind": open|take_profit|stop|neutral, "key": unique id, "pair", "text"}.
    """
    events = []
    for sym, row in cur.items():
        if row.get("session_date") != today:
            continue
        before = prev.get(sym) or {}
        same_trade = before.get("trade_id") == row.get("trade_id") and before.get("session_date") == today
        trade_id = row.get("trade_id") or "?"
        pair = spoken_pair(sym)
        status, was = row.get("pos_status"), (before.get("pos_status") if same_trade else None)
        key_base = f"{today}|{sym}|{trade_id}"

        if status == "OPEN" and was != "OPEN":
            side = _direction_word(row.get("direction"))
            events.append({"kind": "open", "key": f"{key_base}|open", "pair": sym,
                           "text": f"{pair} {side} opened."})

        # Take-profit levels newly hit on this trade (ORB has TP1-TP3 partials, fade has one TP).
        prev_hits = [bool(t.get("hit")) for t in (before.get("targets") or [])] if same_trade else []
        targets = row.get("targets") or []
        new_hits = [
            idx for idx, t in enumerate(targets)
            if t.get("hit") and not (idx < len(prev_hits) and prev_hits[idx])
        ]
        closed_now = status == "CLOSED" and was == "OPEN"
        reason = str(row.get("exit_reason") or "").upper()

        if new_hits or (closed_now and reason == "TAKE PROFIT"):
            if len(targets) <= 1:
                text = f"{pair} take profit."
            else:
                text = f"{pair} take profit {', '.join(str(i + 1) for i in new_hits)}."
            if closed_now:
                text = text[:-1] + ", trade closed."
            events.append({"kind": "take_profit", "key": f"{key_base}|tp|{new_hits}|{closed_now}",
                           "pair": sym, "text": text})
            if closed_now:
                continue

        if closed_now:
            if reason == "STOP LOSS":
                kind, text = "stop", f"{pair} stopped out."
            elif reason == "BREAK-EVEN STOP":
                kind, text = "neutral", f"{pair} closed at break even."
            elif reason == "EOD FLATTEN":
                kind, text = "neutral", f"{pair} closed for the end of the day."
            else:
                kind, text = "neutral", f"{pair} trade closed."
            events.append({"kind": kind, "key": f"{key_base}|close", "pair": sym, "text": text})
    return events


# ---------------------------------------------------------------------------
# Sound
# ---------------------------------------------------------------------------
def _player_command() -> list[str]:
    for cmd in ("pw-play", "paplay", "aplay"):
        if shutil.which(cmd):
            return [cmd]
    return []


def _tone_file(kind: str) -> Path:
    """Build (once) a short WAV for each alert kind from plain sine notes."""
    path = CACHE_DIR / f"{kind}.wav"
    if path.exists():
        return path
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    rate = 44100
    notes = _TONES[kind]
    total = max(start + dur for _, start, dur in notes) + 0.05
    samples = [0.0] * int(total * rate)
    for freq, start, dur in notes:
        first = int(start * rate)
        count = int(dur * rate)
        for i in range(count):
            t = i / rate
            env = min(1.0, t / 0.01) * math.exp(-4.0 * t / dur)  # quick attack, soft decay
            samples[first + i] += 0.28 * env * math.sin(2 * math.pi * freq * t)
    frames = b"".join(struct.pack("<h", int(max(-1.0, min(1.0, s)) * 32767)) for s in samples)
    tmp = path.with_suffix(".tmp")
    with wave.open(str(tmp), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(frames)
    os.replace(tmp, path)
    return path


def _run_quiet(cmd: list[str], timeout: float) -> None:
    try:
        subprocess.run(  # noqa: S603 - fixed commands; text is our own wording
            cmd,
            env=spotify_control._desktop_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def _play(event: dict) -> None:
    player = _player_command()
    if player:
        _run_quiet(player + [str(_tone_file(event["kind"]))], timeout=5)
    _run_quiet(["spd-say", "-w", "-r", "-10", f"{BOT_SPOKEN_NAME}. {event['text']}"], timeout=15)


def _speaker_worker() -> None:
    """Plays queued alerts one batch at a time, holding the shared speaker lock."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    while True:
        batch = [_queue.get()]
        time.sleep(0.3)  # let alerts from the same poll arrive so they share one music pause
        while not _queue.empty():
            batch.append(_queue.get_nowait())
        with open(LOCK_FILE, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                paused = spotify_control.pause_if_playing()
                if paused:
                    time.sleep(0.3)
                for event in batch:
                    _play(event)
                if paused:
                    time.sleep(SPOTIFY_RESUME_DELAY_S)
                    spotify_control.resume()
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def announce(event: dict) -> None:
    """Queue an alert for the speakers and remember it for the HUD."""
    stamp = datetime.now(NY_TZ).strftime("%H:%M:%S")
    _recent.appendleft({"time": stamp, "kind": event["kind"], "text": f"{BOT_SPOKEN_NAME}. {event['text']}"})
    print(f"[{stamp} ET] ALERT ({event['kind']}): {event['text']}", flush=True)
    if is_enabled() and _started:
        _queue.put(event)


def test_alert() -> dict:
    if not platform_supported() or not _started:
        return {"ok": False, "message": "Speaker alerts only work on the Linux PC."}
    _queue.put({"kind": "open", "key": "test", "pair": "", "text": "Test alert. Euro dollar long opened."})
    return {"ok": True, "message": "Playing a test alert on the Linux PC speakers…"}


def recent_alerts() -> list[dict]:
    return list(_recent)


# ---------------------------------------------------------------------------
# Database watcher
# ---------------------------------------------------------------------------
def _read_states(db_path: Path) -> dict | None:
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.75)
        try:
            return load_pair_states(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _watcher(db_path: Path) -> None:
    prev = None  # first successful read is the baseline: nothing is announced on HUD start
    seen: set[str] = set()
    while True:
        cur = _read_states(db_path)
        if cur is not None:
            if prev is not None:
                today = datetime.now(NY_TZ).strftime("%Y-%m-%d")
                for event in detect_events(prev, cur, today):
                    if event["key"] not in seen:
                        seen.add(event["key"])
                        announce(event)
            prev = cur
        time.sleep(POLL_SECONDS)


def start(db_path: Path) -> bool:
    """Start the watcher + speaker threads (once). Returns False if unsupported here."""
    global _started
    if _started:
        return True
    if not platform_supported():
        print("Trade alerts: speaker alerts unavailable on this machine (need Linux, pw-play/paplay and spd-say).")
        return False
    _started = True
    threading.Thread(target=_speaker_worker, name="alert-speaker", daemon=True).start()
    threading.Thread(target=_watcher, args=(db_path,), name="alert-watcher", daemon=True).start()
    print(f"Trade alerts: watching {db_path.name}, speaking as '{BOT_SPOKEN_NAME}' "
          f"({'ON' if is_enabled() else 'OFF'}, switch in the HUD).")
    return True
