#!/usr/bin/env python3
"""Rauchtest gegen die echte Maschine — das Gegenstück zur Testsuite.

`test_runway.py` biegt die Außenwelt auf `tmp_path` um: Statusdateien, Logs und
`ps` sind dort erfunden. Das ist richtig für ein Regressionsnetz, deckt aber
ausgerechnet die Grenze nicht ab, an der jeder reale Fehler dieses Projekts
entstanden ist — wie `ps` formatiert, wo Claude Code installiert ist, welche
Sprache ein GUI-Prozess erbt. 65 grüne Tests und eine blinde Menüleiste waren am
6. August gleichzeitig wahr.

Dieser Test stellt deshalb genau die drei Fragen, die die Suite nicht stellen
kann, und zwar gegen den echten Rechner:

  1. Läuft die Version, die gerade gebaut wurde?   (fängt Drift wie in V1.2.3)
  2. Sieht Runway, was tatsächlich läuft?          (fängt V1.4.1, V1.4.3, V1.4.4)
  3. Findet der Klick-Pfad die Terminal-Tabs?      (fängt V1.5.0-Parsing-Fehler)

Exit 1 bei rotem Ergebnis, damit `make smoke` skriptbar bleibt. `make install`
ruft ihn bewusst so auf, dass ein Fehlschlag den Deploy nicht abbricht: Die
Installation hat funktioniert, nur die Software tut nicht, was sie soll — zwei
verschiedene Aussagen.
"""
import plistlib
import re
import subprocess
import sys
from pathlib import Path

import runway

BUNDLE = Path("/Applications/Runway.app")
SETUP = Path(__file__).with_name("setup.py")

OK, FAIL, SKIP = "\033[32m✓\033[0m", "\033[31m✗\033[0m", "\033[33m–\033[0m"


def check_deployed_version():
    """Bundle-Version gegen setup.py — die einzige Quelle der Wahrheit."""
    m = re.search(r'"CFBundleShortVersionString":\s*"([^"]+)"', SETUP.read_text())
    if not m:
        print(f"{SKIP} Version in setup.py nicht gefunden — Prüfung übersprungen")
        return None
    expected = m.group(1)

    plist = BUNDLE / "Contents" / "Info.plist"
    if not plist.exists():
        print(f"{SKIP} Keine installierte App unter {BUNDLE} — Prüfung übersprungen")
        return None
    with open(plist, "rb") as f:
        installed = plistlib.load(f).get("CFBundleShortVersionString")

    if installed == expected:
        print(f"{OK} Version {installed} im Bundle = setup.py")
        return True
    print(f"{FAIL} Bundle zeigt {installed}, setup.py sagt {expected}")
    print("    Der Deploy fehlt oder ist älter als die Quelle → make install")
    return False


def check_sessions_are_seen():
    """Was nachweislich läuft, muss Runway auch anzeigen.

    Erwartet wird eine Session, wenn ihr Prozess lebt *und* die Startzeit passt —
    dieselbe Bedingung, die `find_active_sessions()` prüft, nur unabhängig davon
    aus den Rohdaten hergeleitet."""
    procs = runway.running_procs()
    if procs is None:
        print(f"{SKIP} Prozessliste nicht lesbar — Prüfung übersprungen")
        return None

    expected = {}
    for st in runway.read_status_files():
        if st.get("kind", "interactive") != "interactive":
            continue
        sid, pid = st.get("sessionId"), st.get("pid")
        if not sid or pid is None:
            continue
        lstart = procs.get(str(pid))
        if lstart is None:
            continue  # Prozess beendet — Statusdatei ist eine Karteileiche
        if st.get("procStart") and st["procStart"] != lstart:
            continue  # PID neu vergeben
        expected[sid] = (st.get("name") or sid[:8], pid)

    if not expected:
        print(f"{SKIP} Keine laufende Claude-Code-Session — nichts zu prüfen")
        print("    Aussagekräftig wird der Test erst mit mindestens einer offenen Session.")
        return None

    seen = {s["sid"] for s in runway.find_active_sessions()}
    missing = {sid: info for sid, info in expected.items() if sid not in seen}

    if not missing:
        n = len(expected)
        print(f"{OK} {n} laufende Session{'s' if n != 1 else ''}, "
              f"{n} erkannt")
        return True

    print(f"{FAIL} {len(expected)} laufende Session(s), "
          f"{len(expected) - len(missing)} erkannt")
    for name, pid in missing.values():
        print(f"    {name} (PID {pid}) läuft, wird aber nicht angezeigt")
    return False


def terminal_tabs():
    """TTYs aller Terminal.app-Tabs; None, wenn nicht abfragbar.

    Reiner Lesezugriff — aktiviert nichts, bewegt kein Fenster. Die Ausgabe ist
    pro Fenster verschachtelt, osascript plättet sie beim Ausgeben; für die
    Frage „kennt Terminal diese tty" reicht die flache Menge."""
    try:
        out = subprocess.check_output(
            [runway.OSASCRIPT_BIN, "-e",
             'tell application "Terminal" to get tty of every tab of every window'],
            text=True, stderr=subprocess.PIPE, timeout=runway.OSASCRIPT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return {t.strip() for t in out.split(",") if t.strip()}


def check_terminal_tabs_are_reachable():
    """Löst der Klick-Pfad für laufende Sessions echte Terminal-Tabs auf?

    Die Suite kann das nicht: sie ersetzt `subprocess` und sieht deshalb weder
    die Polsterung der `ps`-Spalten noch eine entzogene Automation-Freigabe.
    Beides ist genau die Grenze, an der dieses Projekt seine Fehler holt.

    Ehrlich zur Aussagekraft: aus der Dev-Shell gestartet ist *Terminal* die
    verantwortliche App, nicht Runway. Geprüft werden Skript und Zuordnung —
    **nicht** Runways eigene TCC-Freigabe. Die verfällt bei jedem `make install`
    ohnehin neu und lässt sich nur durch einen echten Klick im Menü belegen."""
    sessions = runway.find_active_sessions()
    if not sessions:
        print(f"{SKIP} Keine laufende Session — Klick-Pfad nicht prüfbar")
        return None

    resolved = {}
    for s in sessions:
        if s.get("pid") is None or not s.get("proc_start"):
            continue
        tty = runway.terminal_tty(s["pid"], s["proc_start"])
        if tty:
            resolved[s["name"]] = tty

    if not resolved:
        print(f"{FAIL} Keine der {len(sessions)} Session(s) löst eine tty auf")
        print("    Signatur eines Parsing-Fehlers in terminal_tty() — `ps`")
        print("    polstert seine Spalten, strip() ist Pflicht.")
        return False

    tabs = terminal_tabs()
    if tabs is None:
        print(f"{SKIP} Terminal.app nicht abfragbar — Tab-Zuordnung ungeprüft")
        print(f"    {len(resolved)} von {len(sessions)} Session(s) lösen eine tty auf.")
        return None

    matched = {n: t for n, t in resolved.items() if t in tabs}
    print(f"{OK} {len(matched)} von {len(sessions)} Session(s) einem "
          f"Terminal-Tab zugeordnet")
    for name, tty in resolved.items():
        if tty not in tabs:
            print(f"    {name} ({tty}) läuft außerhalb von Terminal.app "
                  f"— Klick meldet dort „nicht gefunden\"")
    return True


def main():
    results = [check_deployed_version(), check_sessions_are_seen(),
               check_terminal_tabs_are_reachable()]
    return 1 if False in results else 0


if __name__ == "__main__":
    sys.exit(main())
