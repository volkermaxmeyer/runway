#!/usr/bin/env python3
import json
import logging
import os
import glob
import plistlib
import re
import subprocess
import threading
from pathlib import Path

import rumps
from PyObjCTools.AppHelper import callAfter as call_after

log = logging.getLogger("runway")

PROJECTS_DIR = Path.home() / ".claude" / "projects"
# Claude Code führt hier pro laufendem Prozess eine Statusdatei <pid>.json mit
# sessionId, cwd und Name. Sie ist die einzige verlässliche Verbindung von
# Prozess zu Session-Log — der Prozess selbst hält sein Log nicht offen.
SESSIONS_DIR = Path.home() / ".claude" / "sessions"
# Hier steht je Modell, ab wann Claude Code von selbst zusammenfasst.
SETTINGS_FILE = Path.home() / ".claude" / "settings.json"
POLL_INTERVAL = 15
THRESHOLD_YELLOW = 60
THRESHOLD_RED = 80

# Absoluter Pfad: py2app-Bundles erben keinen verlässlichen PATH, ein blankes
# "ps" wäre dort nicht auffindbar.
PS_BIN = "/bin/ps"
SUBPROCESS_TIMEOUT = 5

# Gleicher Grund wie bei PS_BIN. osascript läuft nebenläufig und darf deshalb
# lange warten: solange der Automation-Freigabedialog offen steht, blockiert der
# AppleEvent. Mit den 5 Sekunden von oben würde der Dialog abgewürgt, bevor der
# Nutzer entschieden hat — der allererste Klick wäre strukturell nicht bestehbar.
OSASCRIPT_BIN = "/usr/bin/osascript"
OSASCRIPT_TIMEOUT = 60

# AppleEvent-Fehler "Not authorized to send Apple events to Terminal."
TCC_DENIED = "-1743"

# Holt den Terminal-Tab einer Session nach vorn. Vier Details tragen hier:
# `every … whose` statt `first`, weil Terminal Tabs nach `exit` offen lässt
# ([Process completed]) und deren /dev/ttysNNN für neue Tabs wiederverwendet
# wird — bei mehr als einem Treffer wird nicht geraten. `busy` trennt den Tab
# mit laufendem claude von so einer Leiche. `miniaturized` muss zurückgesetzt
# werden, weil weder frontmost noch activate ein Fenster aus dem Dock holen —
# ohne die Zeile sähe der Klick wie ein Nulleffekt aus und meldete nicht einmal
# einen Fehler. Und das `try` fängt Terminals Einstellungsfenster ab, die
# Elemente von `every window` sind, aber keine Tabs haben.
REVEAL_SCRIPT = """on run argv
    set target to item 1 of argv
    tell application "Terminal"
        repeat with w in windows
            try
                set hits to (every tab of w whose tty is target and busy is true)
                if (count of hits) is 1 then
                    set miniaturized of w to false
                    set selected tab of w to item 1 of hits
                    set frontmost of w to true
                    activate
                    return "ok"
                end if
            end try
        end repeat
    end tell
    return "notfound"
end run
"""

# Mitteilungen laufen seit 1.5.1 über osascript, nicht über rumps.
#
# Der Grund ist gemessen, nicht vermutet: rumps nutzt NSUserNotification, seit
# macOS 10.14 veraltet. Auf 26.6 kommen die Warnungen zwar bis in die
# Mitteilungs-Datenbank (drei Zustellungen am 7.9.2026, Inhalt „Kontext bei
# 60%"), werden aber nie angezeigt — und `com.volkermaxmeyer.runway` fehlt in
# com.apple.ncprefs, steht also nicht einmal in den Systemeinstellungen, wo man
# sie einschalten könnte. Die moderne API verweigert sich rundheraus:
# UNUserNotificationCenter antwortet mit UNErrorCodeNotificationsNotAllowed.
# Beides hat dieselbe Wurzel wie der Automation-Dialog nach jedem Deploy — das
# Bundle ist ad-hoc signiert und hat keine stabile Identität.
#
# osascript hat die Identität, die Runway fehlt. Der Preis: die Mitteilung
# erscheint unter dem Skripteditor. Wer dessen Mitteilungen abschaltet, legt
# damit auch diese Warnungen still — bewusst in Kauf genommen, dokumentiert in
# README und oben in diesem File. Die Menüleiste bleibt der Kanal, der nicht
# ausfallen kann.
#
# Text als Argument, nicht im Skript: ein Session-Name mit Anführungszeichen
# erzeugt sonst einen AppleScript-Syntaxfehler (-2740, real geprüft).
NOTIFY_SCRIPT = """on run argv
    display notification (item 2 of argv) with title (item 1 of argv)
end run
"""

# Zwei Ursachen, zwei Texte. Die eine ist mit zwei Klicks behoben, die andere
# ist Normalbetrieb ohne Handlungsbedarf — ein gemeinsamer Text zeigte dauerhaft
# auf die falsche Ursache. Genau der Fehler, gegen den 1.4.4 gebaut wurde.
# Seit 1.6.0 landen bei "notfound" auch Editor-, Skript- und Drittanbieter-
# Desktop-Sessions; der Text sagt deshalb, wohin Runway springen *kann*.
REVEAL_MESSAGES = {
    "notfound": "Runway can only jump to Terminal.app tabs and Claude Desktop "
                "sessions. This one runs elsewhere — tmux, iTerm or an "
                "editor, for example.",
    "denied": "Runway is not allowed to control Terminal. Grant it under "
              "System Settings → Privacy & Security → Automation.",
    "desktop_failed": "Claude Desktop did not respond to the link for this "
                      "session.",
}

# Wo eine Session läuft, meldet Claude Code als `entrypoint` in der Statusdatei.
# Fehlt das Feld (ältere Versionen), gilt Terminal — der Normalfall, der im Menü
# unmarkiert bleibt. `claude-desktop-3p` ist eigens aufgeführt: die Desktop-App
# sperrt Deep-Links, sobald ein Drittanbieter-Backend konfiguriert ist, und
# `open` meldete trotzdem Erfolg. Deshalb bekommt es das Etikett, nicht den Sprung.
SURFACES = {
    "cli": "terminal",
    "claude-desktop": "desktop",
    "claude-desktop-3p": "desktop-3p",
    "claude-vscode": "editor",   # VS Code, Cursor, Windsurf — nicht unterscheidbar
    "sdk-cli": "script",         # `claude -p` registriert sich als interactive
    "sdk-ts": "script",
    "sdk-py": "script",
}
SURFACE_SUFFIX = {
    "terminal": "",
    "desktop": "Desktop",
    "desktop-3p": "Desktop",
    "editor": "Editor",
    "script": "Script",
    "other": "other",
}

# Deep-Link der Desktop-App auf eine laufende Session. Die Kennung ist
# `hostSessionId` aus der Statusdatei; das Muster ist dasselbe, mit dem die App
# den Parameter prüft. Wörtlich übernommen, bis auf eine Stelle: die App nimmt
# auch "last" an und öffnet dann die *jüngste* Session — die falsche, und es sähe
# aus wie Erfolg. fullmatch statt `$`: Pythons `$` passt auch vor einem
# abschließenden Zeilenumbruch.
OPEN_BIN = "/usr/bin/open"
DESKTOP_URL = "claude://code/continue?session={}"
DESKTOP_SESSION_ID = re.compile(r"local_[A-Za-z0-9-]{1,64}")

# `ps -Ao pid=,lstart=,comm=` liefert drei Felder fester Ordnung. Die Breite der
# PID-Spalte richtet sich nach der größten PID des Systems, der Zeitstempel ist
# dahinter immer genau 24 Zeichen breit (asctime: "Sat Aug  1 08:21:05 2026").
PS_PID = re.compile(r"\s*(\d+) ")
LSTART_LEN = 24

DEFAULT_CONTEXT_WINDOW = 200_000
# Der erste Treffer gewinnt: Die genauere Modellangabe muss vor der Familie stehen.
CONTEXT_WINDOWS = [
    ("haiku-5-5", 1_000_000),
    ("haiku", 200_000),
    ("opus", 1_000_000),
    ("sonnet", 1_000_000),
    ("fable", 1_000_000),
    ("mythos", 1_000_000),
]

# Claude Code fasst das Gespräch zusammen, bevor das Modellfenster voll ist, und
# rechnet seine Prozentzahl gegen diese Grenze. Steht sie auf "auto", nennt das
# Changelog ab 2.1.334 nur "near 400K"; der genaue Wert steht in keiner Datei.
# Gemessen bei Opus 5.5: fünfmal bei 365–371K mitten in der Arbeit. Andere
# Modelle sind nicht gemessen und bleiben deshalb beim Modellfenster.
AUTO_COMPACT_WINDOW = 400_000
AUTO_COMPACT_MODEL = "opus-5-5"
AUTO_COMPACT_SINCE = (2, 1, 334)

HEAD_BYTES = 65_536   # Dateianfang: hier steht isSidechain
TAIL_BYTES = 262_144  # Dateiende: hier steht die letzte usage-Zeile
MAX_TAIL_BYTES = 16_777_216  # Obergrenze fürs Zurücklesen, s. read_session()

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


def read_compact_settings():
    """{Modell: autoCompactWindow} aus den Claude-Einstellungen. Leer, wenn die
    Datei fehlt oder unbrauchbar ist — die Anzeige darf daran nicht scheitern."""
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            models = json.load(f)["modelSettings"]
        return {name: entry.get("autoCompactWindow")
                for name, entry in models.items() if isinstance(entry, dict)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def parse_version(version):
    """"2.1.334" → (2, 1, 334). () bei allem anderen, also älter als jede Version."""
    try:
        return tuple(int(part) for part in version.split("."))
    except (AttributeError, ValueError):
        return ()


def effective_window(model, version, compact_settings):
    """Das Fenster, gegen das gemessen wird: bis zum automatischen Zusammenfassen,
    nie größer als das Modellfenster."""
    window = context_window_for(model)
    setting = compact_settings.get(model)
    if type(setting) is int and setting > 0:  # nicht isinstance: True wäre auch int
        return min(setting, window)
    if (AUTO_COMPACT_MODEL in (model or "").lower()
            and parse_version(version) >= AUTO_COMPACT_SINCE):
        return AUTO_COMPACT_WINDOW
    return window


def parse_lines(chunk):
    for line in chunk.splitlines():
        try:
            yield json.loads(line)
        except Exception:
            continue


def read_session(path, version=None, compact_settings=None):
    """Füllstand einer Session-Datei. Identität und Name liefert die Statusdatei;
    hier zählt nur noch das letzte Signal — eine echte usage-Zeile oder eine
    Compact-Grenze. None = kein verwertbarer Turn."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(HEAD_BYTES)
        for data in parse_lines(head.decode("utf-8", errors="replace")):
            if data.get("isSidechain"):
                return None  # Subagenten-Log; der Glob hält sie schon fern, doppelt hält

        # Ein eingelesenes Bild oder die Anhänge nach /compact stehen als Zeilen
        # von mehreren hundert KB bis 15 MB im Log und können das Leseende
        # komplett füllen. Dann weiter zurücklesen, bis ein Signal auftaucht —
        # im Normalfall bleibt es beim ersten Fenster.
        window = TAIL_BYTES
        while True:
            whole = size <= HEAD_BYTES + window
            if whole:
                f.seek(0)
                tail = f.read()
            else:
                f.seek(size - window)
                tail = f.read()
                tail = tail[tail.find(b"\n") + 1:]
            total, model = last_signal(tail)
            # Die Compact-Zeile nennt kein Modell; ohne den Turn davor fiele die
            # Rechnung aufs 200K-Fenster zurück. Also auch dafür weiterlesen.
            found = total is not None and model is not None
            if found or whole or window >= MAX_TAIL_BYTES:
                break
            window *= 4

    if not total:
        return None  # kein echter Turn — nichts zu melden
    window = effective_window(model, version, compact_settings or {})
    pct = min(int(total / window * 100), 100)
    return {
        "pct": pct,
        "total": total,
        "window": window,
    }


def last_signal(tail):
    """(total, model) des letzten Signals im Stück: usage-Zeile oder
    Compact-Grenze. (None, None), wenn keins darin steht; (total, None), wenn
    nur eine Compact-Grenze darin steht — sie nennt kein Modell."""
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
    return total, model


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


def terminal_tty(pid, proc_start):
    """Kontroll-Terminal eines Prozesses als /dev-Pfad — aber nur, wenn die PID
    nachweislich noch derselben Session gehört. None sonst.

    Die Prüfung gegen procStart ist der Kern, nicht Beiwerk: find_active_sessions()
    belegt die Zuordnung PID→Session, und ein Klick-Pfad, der sie nur glaubt,
    wäre ein zweiter PID-Konsument mit niedrigerem Sicherheitsniveau. Sein
    Fehlerfall — ein fremdes Fenster kommt nach vorn — ist vom Erfolgsfall nicht
    unterscheidbar.

    LC_ALL=C und TZ=UTC aus demselben Grund wie in _ps_rows(): genau in diesem
    Format schreibt Claude Code procStart in die Statusdatei."""
    env = dict(os.environ, LC_ALL="C", TZ="UTC")
    try:
        out = subprocess.check_output(
            [PS_BIN, "-o", "tty=,lstart=", "-p", str(pid)], text=True,
            stderr=subprocess.DEVNULL, timeout=SUBPROCESS_TIMEOUT, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    # "ttys000  Fri Sep  4 07:13:14 2026    \n" — `ps` polstert die tty-Spalte
    # rechts auf und hängt hinter lstart weitere Leerzeichen an. Deshalb strip()
    # und nicht rstrip("\n"): letzteres ergäbe "/dev/ttys000 ", einen Pfad, der
    # nie einen Tab trifft, und keine Fixture ohne Polsterung würde es merken.
    parts = out.split(None, 1)
    if len(parts) != 2:
        return None
    tty, lstart = parts[0], parts[1].strip()
    if tty == "??":
        return None  # Prozess ohne Kontroll-Terminal
    if lstart != proc_start:
        return None  # PID neu vergeben — die Nummer gehört einem Fremden
    return f"/dev/{tty}"


def reveal_terminal(pid, proc_start):
    """Holt den Terminal-Tab dieser Session nach vorn.

    "ok" | "notfound" | "denied" — drei Ausgänge, weil "keine Freigabe" mit zwei
    Klicks behoben ist und "kein Terminal-Tab" Normalbetrieb bleibt."""
    tty = terminal_tty(pid, proc_start)
    if tty is None:
        return "notfound"
    try:
        out = subprocess.check_output(
            [OSASCRIPT_BIN, "-", tty], input=REVEAL_SCRIPT, text=True,
            stderr=subprocess.PIPE, timeout=OSASCRIPT_TIMEOUT,
        )
    except subprocess.CalledProcessError as e:
        err = e.stderr or ""
        if TCC_DENIED in err:
            return "denied"
        log.warning("osascript failed: %s", err.strip())
        return "notfound"
    except (OSError, subprocess.SubprocessError) as e:
        # Bewusst nicht `except Exception` — wie in _ps_rows(). Achtung: die
        # Garantie dahinter ("Programmierfehler schlagen durch") gilt auf diesem
        # Pfad nicht, denn rumps fängt jede Exception aus einem Menü-Callback ab
        # und schreibt sie auf ein stderr, das bei einem per Login-Item
        # gestarteten Bundle niemand liest. Deshalb hier überall log.warning.
        log.warning("could not run osascript: %s", e)
        return "notfound"
    return "ok" if out.strip() == "ok" else "notfound"  # osascript hängt \n an


def open_desktop_session(host_id):
    """Öffnet eine Session in der Claude-Desktop-App.

    "ok" | "notfound" | "desktop_failed". Ehrlich zur Aussagekraft: "ok" heißt
    nur, dass `open` den Link übergeben hat. Ist der Deep-Link serverseitig
    abgeschaltet oder hat die App kein Fenster offen, passiert nichts, und
    `open` meldet trotzdem Erfolg — erkennbar wäre das nur über das Log der App,
    eine weitere undokumentierte Abhängigkeit."""
    if not isinstance(host_id, str) or not DESKTOP_SESSION_ID.fullmatch(host_id):
        return "notfound"  # ohne gültige Kennung kein Sprungziel
    try:
        subprocess.check_output(
            [OPEN_BIN, DESKTOP_URL.format(host_id)], text=True,
            stderr=subprocess.PIPE, timeout=SUBPROCESS_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as e:
        # Wie in reveal_terminal(): rumps schluckt Exceptions aus Menü-Callbacks.
        log.warning("could not open Claude Desktop link: %s", e)
        return "desktop_failed"
    return "ok"


def notify(title, message):
    """Schwellenwarnung auf den Bildschirm bringen. Siehe NOTIFY_SCRIPT für den
    Grund, warum das nicht über rumps läuft.

    Scheitert bewusst leise: eine nicht zustellbare Warnung darf den Poll nicht
    abreißen lassen, sonst bliebe die Menüleiste ohne Hinweis beim letzten Wert
    stehen — ein stiller Ausfall, um einen sichtbaren zu melden."""
    try:
        subprocess.check_output(
            [OSASCRIPT_BIN, "-", title, message], input=NOTIFY_SCRIPT,
            text=True, stderr=subprocess.PIPE, timeout=SUBPROCESS_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("could not deliver notification: %s", e)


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
    detail = ("1 session is running but not shown" if n == 1
              else f"{n} sessions are running but not shown")
    return ["⚠️ Detection broken", detail]


def find_active_sessions():
    """Eine Zeile pro laufender Session — auch bei mehreren im selben Ordner.

    Die Statusdateien liefern Identität (sessionId, Name, cwd), die Prozessliste
    das Lebenszeichen, das Log nur noch den Füllstand. Eine Quelle pro Frage."""
    procs = running_claude_procs()
    degraded = procs is None
    if degraded:
        # Ohne Prozessliste bleibt nur die Registrierung — die kann Karteileichen
        # enthalten. Lieber eine tote Session zu viel als gar keine Anzeige.
        log.warning("process detection failed — status files unverified")

    compact_settings = read_compact_settings()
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
        data = (read_session(path, st.get("version"), compact_settings)
                if path else None)
        sessions.append({
            "sid": sid,
            # Claude Codes eigener Name unterscheidet Sessions im selben Ordner.
            "name": st.get("name") or Path(st.get("cwd", "")).name or sid[:8],
            # Beide nur für den Klick-Pfad — und nur zusammen brauchbar: die pid
            # sagt, wo zu suchen ist, procStart belegt, dass sie noch stimmt.
            "pid": pid,
            "proc_start": st.get("procStart"),
            # Wo die Session läuft, und für Desktop-Sessions deren Kennung in
            # der App. Fehlen bei älteren Claude-Code-Versionen.
            "entrypoint": st.get("entrypoint"),
            "host_session_id": st.get("hostSessionId"),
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


def surface(entrypoint):
    """Wo eine Session läuft — eine Zuordnung für Etikett, Klick und Rauchtest,
    damit die drei nicht auseinanderlaufen."""
    if not entrypoint:
        return "terminal"
    return SURFACES.get(entrypoint, "other")


def menu_label(s):
    suffix = SURFACE_SUFFIX[surface(s.get("entrypoint"))]
    where = f" · {suffix}" if suffix else ""
    if s["pct"] is None:
        return f"{icon_for(None)} {s['name']} — empty so far{where}"
    return (f"{icon_for(s['pct'])} {s['name']} — {s['pct']}% "
            f"of {fmt_window(s['window'])}{where}")


def session_callbacks(sessions, reveal, open_desktop):
    """[(Label, Callback|None)] fürs Dropdown.

    Desktop-Sessions gehen an open_desktop, alles andere an den Terminal-Pfad —
    auch Editor, Skript und Unbekanntes: dort endet der Klick sichtbar bei
    "notfound" statt still.

    Callback None heißt: die Zeile bleibt inert. Das trifft den Degraded-Modus
    und Sessions ohne procStart — dort ist nicht belegt, dass die PID noch
    dieser Session gehört, und ein Klick holte im Zweifel ein fremdes Fenster
    nach vorn. Dieselbe Zurückhaltung, aus der _notify() im Degraded-Modus
    schweigt. Der Desktop-Sprung braucht pid und procStart selbst nicht; die
    Regel gilt trotzdem für alle Zeilen, weil im Degraded-Modus womöglich eine
    Karteileiche im Menü steht und "manche Zeilen klickbar, andere nicht" aus
    dem Menü heraus nicht zu verstehen wäre.

    Eigene Funktion, damit die Verdrahtung ohne rumps-Objekte prüfbar bleibt:
    hier lauert late binding. Ohne die Default-Argumente teilten sich alle
    Lambdas die Schleifenvariable, und jede Zeile öffnete das Fenster der
    zuletzt gebauten Session — ein Klick, ein Fenster kommt nach vorn,
    ununterscheidbar vom Erfolg."""
    entries = []
    for s in sessions:
        pid, proc_start = s.get("pid"), s.get("proc_start")
        cb = None
        if not s.get("degraded") and pid is not None and proc_start:
            if surface(s.get("entrypoint")) == "desktop":
                cb = lambda _sender, h=s.get("host_session_id"): open_desktop(h)
            else:
                cb = lambda _sender, p=pid, ps=proc_start: reveal(p, ps)
        entries.append((menu_label(s), cb))
    return entries


def fmt_window(n):
    """Kontextfenster kurz: 1_000_000 → "1M", 200_000 → "200K".

    Die Größe steht im Menü, weil sie die einzige Stelle ist, an der ein nicht
    erkanntes Modell auffällt: context_window_for() fällt dann auf 200K zurück
    und der Prozentsatz wird zu hoch — eine Session bei echten 15 % zeigte 75 %.
    Ohne diese Angabe wäre der Fehlerfall von einem echten hohen Stand nicht zu
    unterscheiden. Beim nächsten neuen Claude-Modell ist das der Hinweis."""
    if n % 1_000_000 == 0:
        return f"{n // 1_000_000}M"
    if n % 1_000 == 0:
        return f"{n // 1_000}K"
    return str(n)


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
                self._rebuild_menu([rumps.MenuItem("No active session")])
            return

        top = sessions[0]
        count = f" · {len(sessions)}" if len(sessions) > 1 else ""
        value = "--" if top["pct"] is None else f"{top['pct']}%"
        self.title = f"{icon_for(top['pct'])} {value}{count}"

        self._rebuild_menu([rumps.MenuItem(label, callback=cb)
                            for label, cb in session_callbacks(
                                sessions, self._reveal, self._open_desktop)])
        self._notify(sessions)

    def _reveal(self, pid, proc_start):
        self._in_background(reveal_terminal, pid, proc_start)

    def _open_desktop(self, host_id):
        self._in_background(open_desktop_session, host_id)

    def _in_background(self, opener, *args):
        # Nebenläufig, und das ist keine Kür: ein AppleEvent blockiert, solange
        # der Automation-Freigabedialog offen steht. Synchron im Main-Thread
        # hieße Menüleiste eingefroren — und der Timeout würde den Dialog
        # abwürgen, bevor der Nutzer entschieden hat. Der Desktop-Pfad blockiert
        # so nicht, läuft aber denselben Weg: ein Pfad für Rückmeldungen.
        threading.Thread(target=self._reveal_worker,
                         args=(opener, *args), daemon=True).start()

    def _reveal_worker(self, opener, *args):
        result = opener(*args)
        if result != "ok":
            call_after(self._reveal_failed, result)

    def _reveal_failed(self, result):
        # rumps.alert statt rumps.notification: Runway steht nicht in
        # com.apple.ncprefs, und rumps' Delegate implementiert
        # userNotificationCenter:shouldPresentNotification: nicht — macOS
        # unterdrückt Mitteilungen der Vordergrund-App also stillschweigend.
        # Ein Alert zeichnet die App selbst und kann nicht verschluckt werden.
        rumps.alert(title="Runway", message=REVEAL_MESSAGES[result])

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
                notify(f"Runway · {s['name']}",
                       f"Context {s['pct']}% full — /compact to free space")
            elif THRESHOLD_YELLOW <= s["pct"] < THRESHOLD_RED and last is None:
                self._thresholds[s["sid"]] = THRESHOLD_YELLOW
                notify(f"Runway · {s['name']}", f"Context {s['pct']}% full")
            elif s["pct"] < THRESHOLD_YELLOW and last is not None:
                del self._thresholds[s["sid"]]


if __name__ == "__main__":
    Runway().run()
