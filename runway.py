#!/usr/bin/env python3
import json
import logging
import os
import glob
import plistlib
import subprocess
import time
from pathlib import Path

import rumps

log = logging.getLogger("runway")

PROJECTS_DIR = Path.home() / ".claude" / "projects"
POLL_INTERVAL = 15
# Reiner Scan-Filter, keine Aktiv-Entscheidung: ob eine Session aktiv ist, bestimmt
# allein der Prozess-Check (running_claude_cwds). Das Fenster verhindert nur, dass
# jede alte Log-Datei im Projects-Ordner mitgelesen wird.
SCAN_WINDOW_SECONDS = 24 * 60 * 60

THRESHOLD_YELLOW = 60
THRESHOLD_RED = 80

# Absolute Pfade: py2app-Bundles erben keinen verlässlichen PATH, ein blankes
# "ps"/"lsof" wäre dort nicht auffindbar.
PS_BIN = "/bin/ps"
LSOF_BIN = "/usr/sbin/lsof"
SUBPROCESS_TIMEOUT = 5
FALLBACK_WINDOW_SECONDS = 10 * 60

DEFAULT_CONTEXT_WINDOW = 200_000
CONTEXT_WINDOWS = [
    ("haiku", 200_000),
    ("opus", 1_000_000),
    ("sonnet", 1_000_000),
    ("fable", 1_000_000),
    ("mythos", 1_000_000),
]

HEAD_BYTES = 65_536   # Dateianfang: hier steht cwd/isSidechain
TAIL_BYTES = 262_144  # Dateiende: hier steht die letzte usage-Zeile

# Platzhalter-Nachricht, die Claude Code bei Unterbrechungen/Fehlern anhängt.
# Sie trägt einen usage-Block mit lauter Nullen und würde sonst den letzten
# echten Stand überschreiben.
SYNTHETIC_MODEL = "<synthetic>"


def context_window_for(model):
    name = (model or "").lower()
    for key, window in CONTEXT_WINDOWS:
        if key in name:
            return window
    return DEFAULT_CONTEXT_WINDOW


def parse_lines(chunk):
    for line in chunk.splitlines():
        try:
            yield json.loads(line)
        except Exception:
            continue


def read_session(path):
    """Liest Projektname, Modell und letzte usage einer Session-Datei."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(HEAD_BYTES)
        if size > HEAD_BYTES + TAIL_BYTES:
            f.seek(size - TAIL_BYTES)
            tail = f.read()
            tail = tail[tail.find(b"\n") + 1:]
        else:
            f.seek(0)
            tail = f.read()

    cwd = None
    for data in parse_lines(head.decode("utf-8", errors="replace")):
        if data.get("isSidechain"):
            return None
        if cwd is None and data.get("cwd"):
            cwd = data["cwd"]
    if cwd is None:
        return None

    usage = None
    model = None
    for data in parse_lines(tail.decode("utf-8", errors="replace")):
        msg = data.get("message")
        if isinstance(msg, dict) and msg.get("usage"):
            if msg.get("model") == SYNTHETIC_MODEL:
                continue
            usage = msg["usage"]
            model = msg.get("model", "")
    if not usage:
        return None

    total = (
        usage.get("input_tokens", 0)
        + usage.get("cache_creation_input_tokens", 0)
        + usage.get("cache_read_input_tokens", 0)
    )
    if total == 0:
        return None  # kein echter Turn — nichts zu melden
    window = context_window_for(model)
    pct = min(int(total / window * 100), 100)
    return {
        "path": path,
        "project": Path(cwd).name or cwd,
        "project_cwd": cwd,
        "pct": pct,
        "total": total,
        "window": window,
    }


def running_claude_pids():
    """PIDs aller laufenden `claude`-Prozesse; None, wenn `ps` nicht auswertbar war."""
    try:
        out = subprocess.check_output(
            [PS_BIN, "-Ao", "pid=,comm="], text=True, stderr=subprocess.DEVNULL,
            timeout=SUBPROCESS_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        # Bewusst nicht `except Exception`: Programmierfehler sollen durchschlagen.
        return None
    pids = []
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[1].strip() == "claude":
            pids.append(parts[0].strip())
    return pids


def running_claude_cwds():
    """cwd's aller laufenden `claude`-Prozesse (leeres Set, wenn keiner läuft).
    None, wenn die Prozess-Erkennung selbst nicht möglich war."""
    pids = running_claude_pids()
    if pids is None:
        return None
    cwds = set()
    for pid in pids:
        try:
            out = subprocess.check_output(
                [LSOF_BIN, "-a", "-p", pid, "-d", "cwd", "-Fn"],
                text=True, stderr=subprocess.DEVNULL,
                timeout=SUBPROCESS_TIMEOUT,
            )
        except subprocess.CalledProcessError:
            # Muss VOR dem breiteren except stehen (Subklasse von SubprocessError).
            # Asymmetrie zu `ps` ist Absicht: bei lsof ist Exit≠0 Normalbetrieb —
            # der PID war zwischenzeitlich beendet → überspringen. Bei ps ist
            # Exit≠0 abnormal → None.
            continue
        except (OSError, subprocess.SubprocessError):
            return None
        for line in out.splitlines():
            if line.startswith("n"):
                cwds.add(line[1:])
    return cwds


def find_active_sessions():
    active_cwds = running_claude_cwds()
    degraded = active_cwds is None
    if degraded:
        log.warning(
            "Prozess-Erkennung fehlgeschlagen — Fallback auf mtime-Fenster (%ss)",
            FALLBACK_WINDOW_SECONDS,
        )
    elif not active_cwds:
        return []

    # Im Degraded-Modus wechselt das mtime-Fenster seine Rolle: vom reinen
    # Scan-Filter zur Aktiv-Entscheidung. Genau diese Vermischung war die Wurzel
    # zweier früherer Bugs — sie ist NUR hier akzeptabel, weil die Alternative
    # (gar nichts anzeigen, obwohl Sessions laufen) schlechter ist. Nicht als
    # Vorbild für den Normalpfad nehmen.
    scan_cutoff = time.time() - (
        FALLBACK_WINDOW_SECONDS if degraded else SCAN_WINDOW_SECONDS
    )
    # cwd -> (mtime, session). Mehrere Terminals können im selben Ordner laufen;
    # angezeigt wird die zuletzt beschriebene Session. Die vollste zu wählen wäre
    # verlockend, ist aber falsch: die Prozess-Erkennung kennt nur Ordner, keine
    # Dateien (claude hält seine .jsonl nicht offen). Eine längst beendete, vollere
    # Session würde die laufende verdrängen und nach /clear 24 h lang einen
    # falschen Wert festhalten — die mtime-Regel heilt sich nach einem Turn selbst.
    latest_by_cwd = {}
    for path in glob.glob(str(PROJECTS_DIR / "**" / "*.jsonl"), recursive=True):
        try:
            mtime = os.path.getmtime(path)
            if mtime < scan_cutoff:
                continue
            session = read_session(path)
        except OSError:
            continue
        if not session or (not degraded and session["project_cwd"] not in active_cwds):
            continue
        cwd = session["project_cwd"]
        if cwd not in latest_by_cwd or mtime > latest_by_cwd[cwd][0]:
            latest_by_cwd[cwd] = (mtime, session)

    sessions = [s for _, s in latest_by_cwd.values()]
    for s in sessions:
        s["degraded"] = degraded
    sessions.sort(key=lambda s: s["pct"], reverse=True)
    return sessions


def icon_for(pct):
    if pct >= THRESHOLD_RED:
        return "🔴"
    if pct >= THRESHOLD_YELLOW:
        return "🟡"
    return "●"


def fmt(n):
    return f"{n:,}".replace(",", ".")


def app_version():
    """Version aus dem Bundle (Info.plist) — einzige Quelle bleibt setup.py.
    Direktstart via `python runway.py` hat kein Bundle → 'dev'."""
    try:
        plist = Path(__file__).resolve().parent.parent / "Info.plist"
        if plist.exists():
            with open(plist, "rb") as f:
                return plistlib.load(f).get("CFBundleShortVersionString", "?")
    except Exception:
        pass
    return "dev"


class Runway(rumps.App):
    def __init__(self):
        super().__init__("● --", quit_button=None)
        self._thresholds = {}  # session-path -> zuletzt gemeldete Schwelle
        self._version = app_version()

    @rumps.timer(POLL_INTERVAL)
    def update(self, _):
        sessions = find_active_sessions()

        if not sessions:
            self.title = "● --"
            self._rebuild_menu([rumps.MenuItem("Keine aktive Session")])
            return

        top = sessions[0]
        count = f" · {len(sessions)}" if len(sessions) > 1 else ""
        self.title = f"{icon_for(top['pct'])} {top['pct']}%{count}"

        items = []
        for s in sessions:
            label = (
                f"{icon_for(s['pct'])} {s['project']} — {s['pct']}% "
                f"({fmt(s['total'])} / {fmt(s['window'])})"
            )
            items.append(rumps.MenuItem(label))
        self._rebuild_menu(items)
        self._notify(sessions)

    def _rebuild_menu(self, items):
        self.menu.clear()
        for item in items:
            self.menu.add(item)
        self.menu.add(rumps.separator)
        self.menu.add(rumps.MenuItem(f"Runway v{self._version}"))
        self.menu.add(rumps.MenuItem("Quit Runway", callback=rumps.quit_application))

    def _notify(self, sessions):
        # Im Degraded-Modus ist unbekannt, welcher Ordner wirklich läuft — und ein
        # flackernder Fallback würde dieselbe Warnung immer wieder feuern. Die
        # gemerkten Schwellen bleiben bewusst stehen, damit es beim Rückweg in den
        # Normalbetrieb keine Nachzügler-Benachrichtigung gibt.
        if any(s.get("degraded") for s in sessions):
            return

        active_paths = {s["path"] for s in sessions}
        for path in list(self._thresholds):
            if path not in active_paths:
                del self._thresholds[path]

        for s in sessions:
            last = self._thresholds.get(s["path"])
            if s["pct"] >= THRESHOLD_RED and last != THRESHOLD_RED:
                self._thresholds[s["path"]] = THRESHOLD_RED
                rumps.notification(
                    "Runway", s["project"],
                    f"Kontext bei {s['pct']}% — /clear empfohlen", sound=False,
                )
            elif THRESHOLD_YELLOW <= s["pct"] < THRESHOLD_RED and last is None:
                self._thresholds[s["path"]] = THRESHOLD_YELLOW
                rumps.notification(
                    "Runway", s["project"], f"Kontext bei {s['pct']}%", sound=False,
                )
            elif s["pct"] < THRESHOLD_YELLOW and last is not None:
                del self._thresholds[s["path"]]


if __name__ == "__main__":
    Runway().run()
