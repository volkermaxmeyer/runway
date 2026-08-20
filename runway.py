#!/usr/bin/env python3
import json
import logging
import os
import glob
import plistlib
import re
import subprocess
from pathlib import Path

import rumps

log = logging.getLogger("runway")

PROJECTS_DIR = Path.home() / ".claude" / "projects"
# Claude Code führt hier pro laufendem Prozess eine Statusdatei <pid>.json mit
# sessionId, cwd und Name. Sie ist die einzige verlässliche Verbindung von
# Prozess zu Session-Log — der Prozess selbst hält sein Log nicht offen.
SESSIONS_DIR = Path.home() / ".claude" / "sessions"
POLL_INTERVAL = 15
THRESHOLD_YELLOW = 60
THRESHOLD_RED = 80

# Absoluter Pfad: py2app-Bundles erben keinen verlässlichen PATH, ein blankes
# "ps" wäre dort nicht auffindbar.
PS_BIN = "/bin/ps"
SUBPROCESS_TIMEOUT = 5

# `ps -Ao pid=,lstart=,comm=` liefert drei Felder fester Ordnung. Die Breite der
# PID-Spalte richtet sich nach der größten PID des Systems, der Zeitstempel ist
# dahinter immer genau 24 Zeichen breit (asctime: "Sat Aug  1 08:21:05 2026").
PS_PID = re.compile(r"\s*(\d+) ")
LSTART_LEN = 24

DEFAULT_CONTEXT_WINDOW = 200_000
CONTEXT_WINDOWS = [
    ("haiku", 200_000),
    ("opus", 1_000_000),
    ("sonnet", 1_000_000),
    ("fable", 1_000_000),
    ("mythos", 1_000_000),
]

HEAD_BYTES = 65_536   # Dateianfang: hier steht isSidechain
TAIL_BYTES = 262_144  # Dateiende: hier steht die letzte usage-Zeile

# Platzhalter-Nachricht, die Claude Code bei Unterbrechungen/Fehlern anhängt.
# Sie trägt einen usage-Block mit lauter Nullen und würde sonst den letzten
# echten Stand überschreiben.
SYNTHETIC_MODEL = "<synthetic>"

# Systemzeile, die /compact hinterlässt. Ihr compactMetadata.postTokens ist der
# einzige Beleg für den Füllstand nach dem Compact, bis der nächste Turn läuft.
COMPACT_BOUNDARY = "compact_boundary"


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
    """Füllstand einer Session-Datei. Identität und Name liefert die Statusdatei;
    hier zählt nur noch das letzte Signal — eine echte usage-Zeile oder eine
    Compact-Grenze. None = kein verwertbarer Turn."""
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

    for data in parse_lines(head.decode("utf-8", errors="replace")):
        if data.get("isSidechain"):
            return None  # Subagenten-Log; der Glob hält sie schon fern, doppelt hält

    total = None
    model = None
    for data in parse_lines(tail.decode("utf-8", errors="replace")):
        if data.get("subtype") == COMPACT_BOUNDARY:
            # /compact schreibt keinen usage-Block, sondern nur diese Systemzeile
            # (type "system", ohne message). Wer sie überliest, zeigt bis zum
            # nächsten Turn den Vor-Compact-Stand — also gerade dann zu viel,
            # wenn wegen Platzmangel compactiert und danach pausiert wurde.
            post = (data.get("compactMetadata") or {}).get("postTokens")
            if isinstance(post, int):
                total = post
            continue
        msg = data.get("message")
        if isinstance(msg, dict) and msg.get("usage"):
            if msg.get("model") == SYNTHETIC_MODEL:
                continue
            usage = msg["usage"]
            # Ein Turn nach dem Compact gewinnt wieder: postTokens kennt den
            # Neuaufbau aus System-Prompt, Tools und Skills noch nicht.
            total = (
                usage.get("input_tokens", 0)
                + usage.get("cache_creation_input_tokens", 0)
                + usage.get("cache_read_input_tokens", 0)
            )
            model = msg.get("model", "")
    if not total:
        return None  # kein echter Turn — nichts zu melden
    window = context_window_for(model)
    pct = min(int(total / window * 100), 100)
    return {
        "pct": pct,
        "total": total,
        "window": window,
    }


def read_status_files():
    """Statusdateien aller registrierten Claude-Code-Prozesse.

    Reine Registrierung, kein Lebenszeichen: Claude Code räumt tote Dateien erst
    beim Start der nächsten Session auf. Wer hier steht, muss gegen die laufenden
    Prozesse geprüft werden."""
    sessions = []
    for path in glob.glob(str(SESSIONS_DIR / "*.json")):
        try:
            with open(path, "r", encoding="utf-8") as f:
                sessions.append(json.load(f))
        except (OSError, ValueError):
            continue  # halb geschriebene Datei: Claude Code schreibt ohne temp+rename
    return sessions


def session_log_path(session_id):
    """Logdatei zu einer sessionId. Bewusst gesucht statt aus dem cwd berechnet:
    Claude Code kodiert Ordnernamen über UTF-16-Einheiten, Python über
    Code-Points — bei Emoji-Pfaden weichen die Ergebnisse ab. Ein `*` statt `**`
    hält Subagenten-Logs (<projekt>/<sid>/subagents/) strukturell draußen."""
    hits = glob.glob(str(PROJECTS_DIR / "*" / f"{session_id}.jsonl"))
    return hits[0] if hits else None


def _ps_rows():
    """(pid, Startzeit, Programm) aller laufenden Prozesse; None, wenn `ps` nicht
    auswertbar war. LC_ALL=C und TZ=UTC sind Pflicht, nicht Kosmetik: genau in
    diesem Format schreibt Claude Code `procStart` in die Statusdatei."""
    env = dict(os.environ, LC_ALL="C", TZ="UTC")
    try:
        out = subprocess.check_output(
            [PS_BIN, "-Ao", "pid=,lstart=,comm="], text=True,
            stderr=subprocess.DEVNULL, timeout=SUBPROCESS_TIMEOUT, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        # Bewusst nicht `except Exception`: Programmierfehler sollen durchschlagen.
        return None
    rows = []
    for line in out.splitlines():
        head = PS_PID.match(line)
        if not head:
            continue
        rest = line[head.end():]
        # Als Block schneiden, nicht in Wörter zerlegen: `ps` polstert den Tag
        # rechtsbündig ("Aug  1") und Claude Code schreibt genau diese Polsterung
        # in die Statusdatei. Wortweises Zusammensetzen verlöre sie.
        rows.append((head.group(1), rest[:LSTART_LEN], rest[LSTART_LEN:].strip()))
    return rows


def running_claude_procs():
    """{pid: Startzeit} aller laufenden `claude`-Prozesse; None, wenn `ps` nicht
    auswertbar war.

    Verglichen wird der Dateiname, nicht die ganze Spalte: `ps -o comm=` meldet
    den Pfad, unter dem der Prozess gestartet wurde, und der wandert mit der
    Installationsart (2026-08-06: ~/.local/bin/claude statt bloß "claude").
    Der nackte Name bleibt gültig, falls Claude Code dorthin zurückwechselt."""
    rows = _ps_rows()
    if rows is None:
        return None
    return {pid: lstart for pid, lstart, comm in rows
            if os.path.basename(comm) == "claude"}


def running_procs():
    """{pid: Startzeit} *aller* Prozesse, ohne Filter auf den Namen.

    Nur für die Widerspruchsprüfung: die will gerade wissen, ob ein Prozess lebt,
    den `running_claude_procs()` nicht (mehr) als `claude` erkennt."""
    rows = _ps_rows()
    if rows is None:
        return None
    return {pid: lstart for pid, lstart, _ in rows}


def live_registered_sessions():
    """Anzahl registrierter interaktiver Sessions, deren Prozess nachweislich
    noch läuft.

    Zählt nur — die Bedeutung entscheidet der Aufrufer: Kommt gleichzeitig keine
    Session in der Anzeige an, liegt der Fehler bei uns. Zwei Fälle sind
    ausdrücklich Normalbetrieb und zählen deshalb nicht mit: ein toter Prozess
    (Claude Code räumt Statusdateien erst beim Start der nächsten Session auf)
    und eine neu vergebene PID (erkennbar an der abweichenden Startzeit)."""
    procs = running_procs()
    if procs is None:
        # `ps` unbrauchbar — das meldet bereits der Degraded-Pfad. Zwei Meldungen
        # für denselben Defekt würden verwischen, welche davon greift.
        return 0
    unseen = 0
    for st in read_status_files():
        if st.get("kind", "interactive") != "interactive":
            continue
        pid = st.get("pid")
        if pid is None:
            continue
        lstart = procs.get(str(pid))
        if lstart is None:
            continue  # Prozess beendet, Statusdatei noch nicht aufgeräumt
        if st.get("procStart") and st["procStart"] != lstart:
            continue  # PID neu vergeben — die Datei gehört einem Toten
        # Hier steht bewusst `and`, in find_active_sessions() nicht: fehlt der
        # Zeitstempel, verschweigt die Anzeige die Session, diese Zählung aber
        # nicht. Genau diese Asymmetrie verwandelt einen stillen Ausfall in ein
        # sichtbares "● ?". Wer beide Stellen angleicht, nimmt das zurück.
        unseen += 1
    return unseen


def broken_menu_lines(n):
    """Klartext für den Fall, dass laufende Sessions nicht erkannt werden.

    Das Menüleisten-Zeichen (● ?) sagt nur "hier stimmt etwas nicht"; die
    Erklärung muss ohne den Kontext von heute verständlich bleiben."""
    detail = ("1 Session läuft, wird nicht angezeigt" if n == 1
              else f"{n} Sessions laufen, werden nicht angezeigt")
    return ["⚠️ Erkennung gestört", detail]


def find_active_sessions():
    """Eine Zeile pro laufender Session — auch bei mehreren im selben Ordner.

    Die Statusdateien liefern Identität (sessionId, Name, cwd), die Prozessliste
    das Lebenszeichen, das Log nur noch den Füllstand. Eine Quelle pro Frage."""
    procs = running_claude_procs()
    degraded = procs is None
    if degraded:
        # Ohne Prozessliste bleibt nur die Registrierung — die kann Karteileichen
        # enthalten. Lieber eine tote Session zu viel als gar keine Anzeige.
        log.warning("Prozess-Erkennung fehlgeschlagen — Statusdateien ungeprüft")

    sessions = []
    for st in read_status_files():
        if st.get("kind", "interactive") != "interactive":
            continue  # bg/daemon/daemon-worker gehören nicht ins Dropdown
        sid = st.get("sessionId")
        pid = st.get("pid")
        if not sid or pid is None:
            continue
        if not degraded:
            proc_start = procs.get(str(pid))
            if proc_start is None:
                continue  # Prozess beendet, Statusdatei noch nicht aufgeräumt
            if st.get("procStart") != proc_start:
                # Abweichender Zeitstempel heißt: PID neu vergeben, die Datei
                # gehört einem Toten. Ein *fehlender* zählt seit 1.4.5 genauso —
                # ohne ihn ist die Zuordnung PID→Session schlicht nicht belegbar,
                # und Anzeigen ist hier die riskantere Wahl als Weglassen.
                # Lautlos bleibt der Fall trotzdem nicht: live_registered_sessions()
                # prüft bewusst großzügiger und macht daraus ein "● ?".
                continue
        path = st.get("logPath") or session_log_path(sid)
        data = read_session(path) if path else None
        sessions.append({
            "sid": sid,
            # Claude Codes eigener Name unterscheidet Sessions im selben Ordner.
            "name": st.get("name") or Path(st.get("cwd", "")).name or sid[:8],
            # pct None = läuft, hat aber noch keinen echten Turn (frisch oder /clear).
            "pct": data["pct"] if data else None,
            "total": data["total"] if data else None,
            "window": data["window"] if data else None,
            "degraded": degraded,
        })

    sessions.sort(key=lambda s: (s["pct"] is not None, s["pct"] or 0), reverse=True)
    return sessions


def icon_for(pct):
    if pct is None:
        return "○"  # läuft, aber noch kein echter Turn
    if pct >= THRESHOLD_RED:
        return "🔴"
    if pct >= THRESHOLD_YELLOW:
        return "🟡"
    return "●"


def menu_label(s):
    if s["pct"] is None:
        return f"{icon_for(None)} {s['name']} — noch leer"
    return (f"{icon_for(s['pct'])} {s['name']} — {s['pct']}% "
            f"({fmt(s['total'])} / {fmt(s['window'])})")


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
            # "Keine Session offen" und "Erkennung kaputt" sahen bis 1.4.4 gleich
            # aus — deshalb blieb der Bruch vom 6. August fünf Tage unbemerkt.
            unseen = live_registered_sessions()
            if unseen:
                self.title = "● ?"
                self._rebuild_menu(
                    [rumps.MenuItem(line) for line in broken_menu_lines(unseen)])
            else:
                self.title = "● --"
                self._rebuild_menu([rumps.MenuItem("Keine aktive Session")])
            return

        top = sessions[0]
        count = f" · {len(sessions)}" if len(sessions) > 1 else ""
        value = "--" if top["pct"] is None else f"{top['pct']}%"
        self.title = f"{icon_for(top['pct'])} {value}{count}"

        self._rebuild_menu([rumps.MenuItem(menu_label(s)) for s in sessions])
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

        active_sids = {s["sid"] for s in sessions}
        for sid in list(self._thresholds):
            if sid not in active_sids:
                del self._thresholds[sid]

        for s in sessions:
            if s["pct"] is None:
                continue  # noch nichts zu melden
            last = self._thresholds.get(s["sid"])
            if s["pct"] >= THRESHOLD_RED and last != THRESHOLD_RED:
                self._thresholds[s["sid"]] = THRESHOLD_RED
                rumps.notification(
                    "Runway", s["name"],
                    f"Kontext bei {s['pct']}% — /clear empfohlen", sound=False,
                )
            elif THRESHOLD_YELLOW <= s["pct"] < THRESHOLD_RED and last is None:
                self._thresholds[s["sid"]] = THRESHOLD_YELLOW
                rumps.notification(
                    "Runway", s["name"], f"Kontext bei {s['pct']}%", sound=False,
                )
            elif s["pct"] < THRESHOLD_YELLOW and last is not None:
                del self._thresholds[s["sid"]]


if __name__ == "__main__":
    Runway().run()
