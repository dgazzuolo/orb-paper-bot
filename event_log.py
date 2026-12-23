"""
Plain-English activity log for the web HUD. Read-only: it never affects trading.

Reads the bot's own event lines from logs/bot.log (plus each pair's latest saved event),
rewrites them as short sentences, merges pairs that did the same thing at the same moment,
and returns one day's events in time order, oldest first and newest last.
"""
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

EVENT_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d) ET\] \[([A-Z]{3}_[A-Z]{3})\] (.+)$")
SESSION_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d)\] New trading session initialized .*Equity: (\$[\d,.]+)")
MERGE_GAP_S = 60  # same event on several pairs within a minute becomes one line
KEEP_DAYS = 3

Line = Tuple[str, str, str, str]  # (day, HH:MM:SS, pair or "", message)


def parse_line(line: str) -> Optional[Line]:
    line = line.strip()
    m = EVENT_RE.match(line)
    if m:
        return m.groups()
    m = SESSION_RE.match(line)
    # The bot also prints this line on Sunday evening, when there is no session.
    if m and datetime.strptime(m.group(1), "%Y-%m-%d").weekday() < 5:
        return (m.group(1), "08:00:00", "", m.group(2))
    return None


def _side(text: str) -> str:
    return "buy" if "LONG" in text else "sell"


def _skip_reason(why: str) -> str:
    m = re.search(r"already (.+?)\.?$", why)
    if "currency exposure" in why and m:
        held = [f"{'buying' if w == 'long' else 'selling'} {ccy}"
                for w, ccy in re.findall(r"(long|short) ([A-Z]{3})", m.group(1))]
        if held:
            return f"another trade is already {' and '.join(held)}."
    if "SPREAD LIMIT" in why:
        return "the spread costs too much compared with the risk."
    if "too TIGHT" in why:
        return "the morning range was too small."
    if "too WIDE" in why:
        return "the morning range was too big."
    if "last entry" in why:
        return "it was too late in the day for a new trade."
    if "news blackout" in why:
        return "big news is due around now."
    if "position already open" in why:
        return "a trade is already open."
    if "Max trades per day" in why:
        return "the daily trade limit is already used."
    if "below minimum" in why:
        return "the trade would be too small."
    if "Invalid stop" in why:
        return "the price had already passed the stop-loss level."
    return "a safety rule blocked it."


def describe(msg: str) -> Optional[Tuple[str, str, str]]:
    """
    (label, tone, sentence) for one raw event, or None for technical detail not worth a line.
    "{p}" in the sentence is where the pair names go.
    """
    if msg.startswith("Range locked"):
        return "RANGE", "cyan", "Morning price range is set for {p}."
    if msg.startswith("BREAKOUT") and "rejected" in msg:
        why = ("this morning's London price was missing." if "unavailable" in msg
               else "the move goes against the London morning direction.")
        return "SKIPPED", "amber", "Skipped {p}: " + why
    if msg.startswith("BREAKOUT"):
        way = "above" if "LONG" in msg else "below"
        return "BREAKOUT", "cyan", f"{{p}} broke {way} the morning range. Possible {_side(msg)}."
    if msg.startswith("No breakout"):
        return "NO TRADE", "", "{p} stayed inside the morning range. No trade."
    if msg.startswith("CONFIRMATION"):
        return "CONFIRMED", "cyan", f"The {_side(msg)} signal held for {{p}}."
    if msg.startswith("Breakout NOT confirmed"):
        return "NO TRADE", "", "{p} went back inside the morning range. No trade."
    if msg.startswith("Entry skipped") or msg.startswith("Order blocked"):
        return "SKIPPED", "amber", "Skipped {p}: " + _skip_reason(msg)
    if msg.startswith("ORDER FILLED"):
        verb = "Bought" if "(LONG)" in msg else "Sold"
        px, stop, risk = (re.search(p, msg) for p in (r"@ ([\d.]+)", r"Stop: ([\d.]+)", r"Risk: (\$[\d,.]+)"))
        detail = (f" at {px.group(1)}. Stop-loss {stop.group(1)}, risking {risk.group(1)}."
                  if px and stop and risk else ".")
        return "TRADE", "emerald", f"{verb} {{p}}{detail}"
    m = re.match(r"TP(\d).*hit: closed \d+ units \((\d+%)\)", msg)
    if m:
        return "PROFIT", "emerald", f"{{p}} hit profit target {m.group(1)}. Closed {m.group(2)} of the trade."
    if msg.startswith("BREAKEVEN"):
        return "PROTECTED", "emerald", "{p} stop-loss moved to the entry price to protect the trade."
    if "closed at break-even stop" in msg:
        return "CLOSED", "cyan", "The rest of the {p} trade closed at its entry price."
    if "stop-loss hit" in msg:
        return "STOPPED", "crimson", "{p} hit its stop-loss. Trade closed."
    if msg.startswith("EOD flatten"):
        return "CLOSED", "cyan", "End of day: closed {p}."
    if "closed while the bot was offline" in msg:
        return "CLOSED", "amber", "{p} closed while the bot was off."
    if msg.startswith("Restored open trade"):
        return "RESTART", "cyan", "Bot restarted and picked its {p} trade back up."
    if msg.startswith("Entry failed"):
        return "PROBLEM", "crimson", "The {p} order did not go through."
    if msg.startswith("Live price check failed"):
        return "PROBLEM", "amber", "Could not get a live price for {p}. Will try again."
    if msg.startswith(("Queued for ranking", "Spread cost", "Range filter:")):
        return None
    return "INFO", "", "{p}: " + msg[:140].replace("{", "(").replace("}", ")")


def _seconds(hms: str) -> int:
    h, m, s = map(int, hms.split(":"))
    return h * 3600 + m * 60 + s


def _clock(hms: str) -> str:
    h, m, _ = hms.split(":")
    return f"{int(h) % 12 or 12}:{m} {'AM' if int(h) < 12 else 'PM'}"


def _names(pairs: List[str], total: int) -> str:
    if total > 2 and len(pairs) == total:
        return f"all {total} pairs"
    names = [p.replace("_", "/") for p in pairs]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def build_events(lines: Iterable[Line], today: str, total_pairs: int) -> Dict:
    """Today's events (or the last active day's, before today has any), newest last."""
    lines = sorted(set(lines), key=lambda ln: ln[:2])
    days = [d for d, _, _, _ in lines if d <= today]
    day = days[-1] if days else today
    # `set` lost the order of events sharing a second; put them back in the order things happen.
    steps = ["RANGE", "BREAKOUT", "CONFIRMED", "TRADE", "SKIPPED", "NO TRADE", "PROFIT", "PROTECTED", "CLOSED"]
    rows = []
    for d, hms, pair, msg in lines:
        if d != day:
            continue
        said = describe(msg) if pair else ("NEW DAY", "cyan", f"New trading day. Account balance {msg}.")
        if said:
            rows.append((_seconds(hms), steps.index(said[0]) if said[0] in steps else -1, hms, pair, said))
    rows.sort(key=lambda r: (r[0], r[1], r[3]))

    groups: List[Dict] = []
    latest: Dict[Tuple, Dict] = {}
    for sec, step, hms, pair, said in rows:
        g = latest.get(said)
        if g and sec - g["sec"] <= MERGE_GAP_S:
            g["sec"], g["hms"] = sec, hms
            if pair not in g["pairs"]:
                g["pairs"].append(pair)
        else:
            g = latest[said] = {"sec": sec, "step": step, "hms": hms, "pairs": [pair], "said": said}
            groups.append(g)
    groups.sort(key=lambda g: (g["sec"], g["step"]))  # a merged line sits at its last event

    out = []
    for g in groups:
        tag, tone, text = g["said"]
        text = text.replace("{p}", _names(g["pairs"], total_pairs))
        out.append({"time": _clock(g["hms"]), "tag": tag, "tone": tone, "text": text[0].upper() + text[1:]})
    return {"day": day, "events": out}


class LogReader:
    """Follows bot.log, reading only what was added since the last call."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._pos = 0
        self._lines: List[Line] = []
        self._lock = threading.Lock()

    def lines(self) -> List[Line]:
        with self._lock:
            try:
                if self.path.stat().st_size < self._pos:  # log was cleared or replaced
                    self._pos, self._lines = 0, []
                with open(self.path, "rb") as f:
                    f.seek(self._pos)
                    for raw in f:
                        if not raw.endswith(b"\n"):
                            break  # still being written; read it next time
                        self._pos += len(raw)
                        if raw.startswith(b"[2"):
                            line = parse_line(raw.decode("utf-8", "replace"))
                            if line:
                                self._lines.append(line)
            except OSError:
                pass  # no log file: the HUD still has each pair's latest event
            keep = sorted({ln[0] for ln in self._lines})[-KEEP_DAYS:]
            self._lines = [ln for ln in self._lines if ln[0] in keep]
            return list(self._lines)
