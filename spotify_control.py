"""Control the Spotify desktop app from the HUD (project #5).

The Spotify app on the Linux PC publishes a standard MPRIS media-player
interface on the desktop session's D-Bus. This module talks to it with
jeepney (pure Python, no system packages needed) so the HUD can show what is
playing, play/pause/skip, and start a playlist from a pasted Spotify link.

It never touches the trading bot, bot_state.db or OANDA. If D-Bus or Spotify
is unavailable (for example on Windows), every call returns a status saying
so instead of raising, so the HUD keeps working.

Recently used playlists are stored in one small JSON file shared by all the
bots' HUDs (default: the folder above this repo, i.e. ~/bot/hud_spotify.json
on the Linux PC; override with the HUD_SPOTIFY_FILE environment variable).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

import requests

try:  # jeepney is only needed on Linux; the HUD still runs without it.
    from jeepney import DBusAddress, Properties, new_method_call
    from jeepney.bus_messages import message_bus
    from jeepney.io.blocking import open_dbus_connection
    from jeepney.wrappers import unwrap_msg

    _JEEPNEY_ERROR = ""
except ImportError as exc:  # pragma: no cover - depends on the machine
    _JEEPNEY_ERROR = f"jeepney not installed ({exc})"

SPOTIFY_BUS_NAME = "org.mpris.MediaPlayer2.spotify"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
FLATPAK_APP_ID = "com.spotify.Client"
DBUS_TIMEOUT_S = 2.0
MAX_RECENT = 8

STATE_FILE = Path(
    os.environ.get("HUD_SPOTIFY_FILE")
    or Path(__file__).resolve().parent.parent / "hud_spotify.json"
)

_KINDS = ("playlist", "album", "artist", "track", "show", "episode")
_URL_RE = re.compile(
    r"^https?://open\.spotify\.com/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?"
    r"(?P<kind>" + "|".join(_KINDS) + r")/(?P<id>[A-Za-z0-9]{10,40})(?:[/?#].*)?$",
    re.IGNORECASE,
)
_URI_RE = re.compile(
    r"^spotify:(?P<kind>" + "|".join(_KINDS) + r"):(?P<id>[A-Za-z0-9]{10,40})$",
    re.IGNORECASE,
)

_file_lock = threading.Lock()


class SpotifyError(Exception):
    """A problem worth showing to the user in the HUD."""


# ---------------------------------------------------------------------------
# Links
# ---------------------------------------------------------------------------
def parse_spotify_link(text: str) -> tuple[str, str]:
    """Turn a pasted Spotify link into (uri, kind).

    Accepts https://open.spotify.com/playlist/<id>?si=... (also /intl-xx/
    links, albums, artists, tracks, shows, episodes) and spotify:playlist:<id>.
    Raises SpotifyError with a readable message for anything else.
    """
    text = (text or "").strip()
    match = _URL_RE.match(text) or _URI_RE.match(text)
    if not match:
        if "spotify.link" in text or "spotify.app.link" in text:
            raise SpotifyError(
                "Short spotify.link links aren't supported. In Spotify use "
                "Share > Copy link to playlist, which gives an open.spotify.com link."
            )
        raise SpotifyError(
            "That doesn't look like a Spotify link. Paste a link like "
            "https://open.spotify.com/playlist/..."
        )
    kind = match.group("kind").lower()
    return f"spotify:{kind}:{match.group('id')}", kind


def _uri_to_url(uri: str) -> str:
    _, kind, item_id = uri.split(":")
    return f"https://open.spotify.com/{kind}/{item_id}"


def _lookup_name(uri: str) -> str:
    """Best-effort title lookup via Spotify's public oEmbed endpoint."""
    try:
        resp = requests.get(
            "https://open.spotify.com/oembed",
            params={"url": _uri_to_url(uri)},
            timeout=4,
        )
        if resp.ok:
            title = str(resp.json().get("title") or "").strip()
            if title:
                return title[:120]
    except (requests.RequestException, ValueError):
        pass
    kind, item_id = uri.split(":")[1:]
    return f"{kind.title()} {item_id[:8]}…"


# ---------------------------------------------------------------------------
# Recent playlists (shared JSON file)
# ---------------------------------------------------------------------------
def load_recent() -> list[dict]:
    with _file_lock:
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
    recent = data.get("recent") if isinstance(data, dict) else None
    if not isinstance(recent, list):
        return []
    clean = []
    for item in recent:
        if isinstance(item, dict) and _URI_RE.match(str(item.get("uri", ""))):
            clean.append(
                {
                    "uri": item["uri"],
                    "kind": str(item.get("kind") or item["uri"].split(":")[1]),
                    "name": str(item.get("name") or item["uri"])[:120],
                }
            )
    return clean[:MAX_RECENT]


def _save_recent(recent: list[dict]) -> None:
    with _file_lock:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"recent": recent[:MAX_RECENT]}, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)


def remember(uri: str, kind: str) -> dict:
    """Move uri to the top of the recent list (looking up its name if new)."""
    recent = load_recent()
    existing = next((r for r in recent if r["uri"] == uri), None)
    entry = existing or {"uri": uri, "kind": kind, "name": _lookup_name(uri)}
    recent = [entry] + [r for r in recent if r["uri"] != uri]
    _save_recent(recent)
    return entry


def forget(uri: str) -> None:
    _save_recent([r for r in load_recent() if r["uri"] != uri])


# ---------------------------------------------------------------------------
# D-Bus / MPRIS
# ---------------------------------------------------------------------------
def _session_bus_address() -> str:
    addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    if addr:
        return addr
    if not hasattr(os, "getuid"):
        raise SpotifyError("Spotify control only works on the Linux PC.")
    path = f"/run/user/{os.getuid()}/bus"
    if not os.path.exists(path):
        raise SpotifyError("No desktop session found. Log in to the Linux desktop first.")
    return f"unix:path={path}"


def _connect():
    if _JEEPNEY_ERROR:
        raise SpotifyError(
            "Spotify control needs the jeepney package: "
            ".venv/bin/python -m pip install -r requirements.txt"
        )
    try:
        return open_dbus_connection(bus=_session_bus_address())
    except SpotifyError:
        raise
    except Exception as exc:  # noqa: BLE001 - any connection failure is shown in the HUD
        raise SpotifyError(f"Couldn't reach the desktop session bus: {exc}") from exc


def _spotify_running(conn) -> bool:
    reply = conn.send_and_get_reply(
        message_bus.NameHasOwner(SPOTIFY_BUS_NAME), timeout=DBUS_TIMEOUT_S
    )
    return bool(unwrap_msg(reply)[0])


def _player_address():
    return DBusAddress(MPRIS_PATH, bus_name=SPOTIFY_BUS_NAME, interface=PLAYER_IFACE)


def _unvariant(value):
    """jeepney returns variants as (signature, value) pairs; strip them."""
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], str):
        return value[1]
    return value


def _call(conn, method: str, signature: str | None = None, body: tuple = ()) -> None:
    msg = new_method_call(_player_address(), method, signature, body)
    unwrap_msg(conn.send_and_get_reply(msg, timeout=DBUS_TIMEOUT_S))


def get_status() -> dict:
    """Everything the HUD's music drawer needs. Never raises."""
    status = {
        "ok": True,
        "running": False,
        "playback": "Stopped",
        "title": "",
        "artist": "",
        "album": "",
        "art_url": "",
        "error": "",
        "recent": load_recent(),
    }
    try:
        conn = _connect()
    except SpotifyError as exc:
        status.update(ok=False, error=str(exc))
        return status
    try:
        if not _spotify_running(conn):
            return status
        status["running"] = True
        reply = conn.send_and_get_reply(
            Properties(_player_address()).get_all(), timeout=DBUS_TIMEOUT_S
        )
        props = {k: _unvariant(v) for k, v in unwrap_msg(reply)[0].items()}
        status["playback"] = str(props.get("PlaybackStatus") or "Stopped")
        meta = {k: _unvariant(v) for k, v in (props.get("Metadata") or {}).items()}
        artists = meta.get("xesam:artist") or []
        status["title"] = str(meta.get("xesam:title") or "")
        status["artist"] = ", ".join(str(a) for a in artists) if isinstance(artists, list) else str(artists)
        status["album"] = str(meta.get("xesam:album") or "")
        art = str(meta.get("mpris:artUrl") or "")
        # Older Spotify builds report the art on a dead host; point it at the CDN.
        art = art.replace("https://open.spotify.com/image/", "https://i.scdn.co/image/")
        status["art_url"] = art if art.startswith("https://") else ""
    except Exception as exc:  # noqa: BLE001 - shown in the HUD, never crashes it
        status.update(ok=False, error=f"Spotify didn't answer: {exc}")
    finally:
        conn.close()
    return status


def _desktop_env() -> dict:
    """Environment for starting a GUI app from the HUD (started at boot, no desktop vars)."""
    env = dict(os.environ)
    if hasattr(os, "getuid"):
        uid = os.getuid()
        env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    env.setdefault("DISPLAY", ":0")
    xauth = Path.home() / ".Xauthority"
    if "XAUTHORITY" not in env and xauth.exists():
        env["XAUTHORITY"] = str(xauth)
    return env


def _spotify_command() -> list[str]:
    if shutil.which("spotify"):
        return ["spotify"]
    if shutil.which("flatpak"):
        return ["flatpak", "run", FLATPAK_APP_ID]
    raise SpotifyError("The Spotify app isn't installed on this PC.")


def launch_spotify(uri: str | None = None) -> None:
    cmd = _spotify_command()
    if uri:
        cmd.append(f"--uri={uri}")
    subprocess.Popen(  # noqa: S603 - fixed command, uri already validated
        cmd,
        env=_desktop_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def pause_if_playing() -> bool:
    """Pause Spotify if it is playing. Returns True only if this call paused it.

    Used by trade_alerts.py so spoken alerts aren't drowned out. Never raises.
    """
    try:
        conn = _connect()
    except SpotifyError:
        return False
    try:
        if not _spotify_running(conn):
            return False
        reply = conn.send_and_get_reply(
            Properties(_player_address()).get("PlaybackStatus"), timeout=DBUS_TIMEOUT_S
        )
        if str(_unvariant(unwrap_msg(reply)[0])) != "Playing":
            return False
        _call(conn, "Pause")
        return True
    except Exception:  # noqa: BLE001 - an alert must never fail because of music
        return False
    finally:
        conn.close()


def resume() -> None:
    """Start Spotify playing again (after pause_if_playing returned True). Never raises."""
    try:
        conn = _connect()
    except SpotifyError:
        return
    try:
        if _spotify_running(conn):
            _call(conn, "Play")
    except Exception:  # noqa: BLE001
        pass
    finally:
        conn.close()


_SIMPLE_ACTIONS = {"playpause": "PlayPause", "next": "Next", "previous": "Previous"}


def run_action(action: str, link: str = "") -> dict:
    """Handle a button press from the HUD. Returns {"ok": bool, "message": str}."""
    try:
        if action in _SIMPLE_ACTIONS:
            conn = _connect()
            try:
                if not _spotify_running(conn):
                    raise SpotifyError("Spotify isn't open. Press OPEN SPOTIFY first.")
                _call(conn, _SIMPLE_ACTIONS[action])
            finally:
                conn.close()
            return {"ok": True, "message": ""}

        if action == "launch":
            launch_spotify()
            return {"ok": True, "message": "Opening Spotify…"}

        if action == "play_link":
            uri, kind = parse_spotify_link(link)
            entry = remember(uri, kind)
            conn = _connect()
            try:
                running = _spotify_running(conn)
                if running:
                    _call(conn, "OpenUri", "s", (uri,))
            finally:
                conn.close()
            if not running:
                launch_spotify(uri)
                return {"ok": True, "message": f"Opening Spotify with {entry['name']}…"}
            # OpenUri switches to the playlist; make sure it actually starts.
            time.sleep(0.8)
            conn = _connect()
            try:
                _call(conn, "Play")
            except Exception:  # noqa: BLE001 - some versions auto-play already
                pass
            finally:
                conn.close()
            return {"ok": True, "message": f"Playing {entry['name']}"}

        if action == "forget":
            uri, _ = parse_spotify_link(link)
            forget(uri)
            return {"ok": True, "message": ""}

        return {"ok": False, "message": f"Unknown action: {action}"}
    except SpotifyError as exc:
        return {"ok": False, "message": str(exc)}
    except Exception as exc:  # noqa: BLE001 - shown in the HUD
        return {"ok": False, "message": f"Spotify didn't answer: {exc}"}
