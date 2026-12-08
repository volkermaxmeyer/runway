"""Regressionsnetz für die Kernlogik von runway.py.

Charakterisiert das beabsichtigte Verhalten der GUI-freien Funktionen. Die
Außenwelt (laufende Prozesse, PROJECTS_DIR) wird per Monkeypatch ersetzt —
runway.py bleibt unangetastet.
"""

import json
import logging
import os
import subprocess
import time
import types

import pytest

import runway


# --- context_window_for ---

@pytest.mark.parametrize("model,expected", [
    ("claude-opus-4-8", 1_000_000),
    ("claude-sonnet-5", 1_000_000),
    ("claude-fable-5", 1_000_000),
    ("some-mythos-model", 1_000_000),
    ("claude-haiku-4-5", 200_000),
    ("claude-haiku-5-5", 1_000_000),
    ("unknown-model", 200_000),
    ("", 200_000),
    (None, 200_000),
])
def test_context_window_for(model, expected):
    assert runway.context_window_for(model) == expected


# --- Helfer ---

def make_session(cwd="/Users/test/project", usage=None,
                 model="claude-opus-4-8", sidechain=False):
    """Baut minimalen JSONL-Inhalt: Kopfzeile (cwd/isSidechain) + usage-Zeile."""
    head = {}
    if sidechain:
        head["isSidechain"] = True
    if cwd is not None:
        head["cwd"] = cwd
    lines = [json.dumps(head)]
    if usage is not None:
        lines.append(json.dumps({"message": {"usage": usage, "model": model}}))
    return "\n".join(lines) + "\n"


def make_turns(cwd, turns):
    """Wie make_session, aber mit mehreren usage-Zeilen: [(model, usage), ...]."""
    lines = [json.dumps({"cwd": cwd})]
    for model, usage in turns:
        lines.append(json.dumps({"message": {"usage": usage, "model": model}}))
    return "\n".join(lines) + "\n"


def turn_line(model, usage):
    return json.dumps({"message": {"usage": usage, "model": model}})


def compact_line(post_tokens, pre_tokens=305_855):
    """Die Systemzeile, die /compact schreibt — type system, ohne message."""
    meta = {"trigger": "manual", "preTokens": pre_tokens}
    if post_tokens is not None:
        meta["postTokens"] = post_tokens
    return json.dumps({"type": "system", "subtype": "compact_boundary",
                       "content": "Conversation compacted",
                       "compactMetadata": meta})


def make_log(cwd, lines):
    """Kopfzeile (cwd) + beliebige fertige JSONL-Zeilen."""
    return "\n".join([json.dumps({"cwd": cwd})] + lines) + "\n"


def write_active(directory, name, cwd, total, mtime):
    p = directory / name
    p.write_text(make_session(cwd=cwd, usage={"input_tokens": total}))
    os.utime(p, (mtime, mtime))
    return p


# --- read_session ---

def test_read_session_normal(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(make_session(
        cwd="/Users/test/project",
        usage={"input_tokens": 300_000,
               "cache_creation_input_tokens": 100_000,
               "cache_read_input_tokens": 100_000},
        model="claude-opus-4-8"))
    s = runway.read_session(str(p))
    assert s["total"] == 500_000
    assert s["window"] == 1_000_000
    assert s["pct"] == 50


def test_read_session_sums_missing_token_fields(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(make_session(usage={"input_tokens": 200_000}))  # andere Felder fehlen
    assert runway.read_session(str(p))["total"] == 200_000


def test_read_session_sidechain_returns_none(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(make_session(cwd="/x", usage={"input_tokens": 1}, sidechain=True))
    assert runway.read_session(str(p)) is None


def test_read_session_no_usage_returns_none(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(make_session(cwd="/x", usage=None))
    assert runway.read_session(str(p)) is None


def test_read_session_ignores_synthetic_usage_after_real_turn(tmp_path):
    # Claude Code hängt bei Unterbrechungen/Fehlern eine Pseudo-Nachricht mit
    # Null-usage an. Sie darf den letzten echten Stand nicht überschreiben.
    p = tmp_path / "s.jsonl"
    p.write_text(make_turns("/proj/a", [
        ("claude-opus-5", {"input_tokens": 400_000}),
        ("<synthetic>", {"input_tokens": 0, "cache_creation_input_tokens": 0,
                         "cache_read_input_tokens": 0}),
    ]))
    s = runway.read_session(str(p))
    assert s["total"] == 400_000
    assert s["window"] == 1_000_000
    assert s["pct"] == 40


def test_read_session_only_synthetic_returns_none(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(make_turns("/proj/a", [("<synthetic>", {"input_tokens": 0})]))
    assert runway.read_session(str(p)) is None


def test_read_session_zero_total_returns_none(tmp_path):
    # Sicherheitsnetz, falls ein künftiger Platzhalter anders heißt.
    p = tmp_path / "s.jsonl"
    p.write_text(make_turns("/proj/a", [("claude-opus-5", {"input_tokens": 0})]))
    assert runway.read_session(str(p)) is None


def test_read_session_compact_boundary_resets_total(tmp_path):
    # /compact schreibt keinen usage-Block, nur diese Systemzeile. Wird sie
    # überlesen, bleibt der Vor-Compact-Stand stehen, bis ein neuer Turn läuft —
    # sichtbar falsch genau dann, wenn man wegen Platzmangel compactiert und die
    # Session danach liegen lässt.
    p = tmp_path / "s.jsonl"
    p.write_text(make_log("/proj/a", [
        turn_line("claude-opus-5", {"input_tokens": 500_000}),
        compact_line(10_579),
    ]))
    s = runway.read_session(str(p))
    assert s["total"] == 10_579
    assert s["window"] == 1_000_000  # Modell bleibt das der letzten usage-Zeile
    assert s["pct"] == 1


def test_read_session_turn_after_compact_wins(tmp_path):
    # Nach dem Compact zählt wieder die usage — sie kennt den Neuaufbau aus
    # System-Prompt, Tools und Skills, den postTokens noch nicht enthält.
    p = tmp_path / "s.jsonl"
    p.write_text(make_log("/proj/a", [
        turn_line("claude-opus-5", {"input_tokens": 500_000}),
        compact_line(9_619),
        turn_line("claude-opus-5", {"input_tokens": 51_101}),
    ]))
    assert runway.read_session(str(p))["total"] == 51_101


def test_read_session_repeated_compacts(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(make_log("/proj/a", [
        turn_line("claude-opus-5", {"input_tokens": 500_000}),
        compact_line(9_619),
        turn_line("claude-opus-5", {"input_tokens": 400_000}),
        compact_line(13_905),
    ]))
    assert runway.read_session(str(p))["total"] == 13_905


def test_read_session_compact_without_post_tokens_keeps_last_turn(tmp_path):
    # Fehlt das Feld, ist der neue Stand unbekannt. Dann lieber der alte Wert
    # als gar keine Anzeige.
    p = tmp_path / "s.jsonl"
    p.write_text(make_log("/proj/a", [
        turn_line("claude-opus-5", {"input_tokens": 500_000}),
        compact_line(None),
    ]))
    assert runway.read_session(str(p))["total"] == 500_000


def test_read_session_head_tail_split(tmp_path, monkeypatch):
    # Byte-Fenster künstlich verkleinern, damit ein winziges Fixture den
    # Head/Tail-Schnitt (size > HEAD+TAIL) auslöst.
    monkeypatch.setattr(runway, "HEAD_BYTES", 60)
    monkeypatch.setattr(runway, "TAIL_BYTES", 120)
    head_line = json.dumps({"cwd": "/big/proj"})            # < 60 Bytes → ganz im Head
    filler = "#" * 400                                       # ungültiges JSON → übersprungen
    tail_line = json.dumps({"message": {"usage": {"input_tokens": 250_000},
                                        "model": "claude-opus-4-8"}})
    p = tmp_path / "big.jsonl"
    p.write_text(head_line + "\n" + filler + "\n" + tail_line + "\n")
    assert p.stat().st_size > 60 + 120
    assert runway.read_session(str(p))["total"] == 250_000


def _small_windows(monkeypatch, tail=200, max_tail=10_000):
    # Fenster künstlich verkleinern, damit winzige Fixtures die echten
    # Größenverhältnisse (64 KB Kopf, 256 KB Ende, 16 MB Grenze) nachbilden.
    monkeypatch.setattr(runway, "HEAD_BYTES", 60)
    monkeypatch.setattr(runway, "TAIL_BYTES", tail)
    monkeypatch.setattr(runway, "MAX_TAIL_BYTES", max_tail)


def big_line(kind, size):
    """Eine Logzeile ohne usage, z. B. ein eingelesenes Bild."""
    return json.dumps({"type": kind, "message": {"content": [
        {"type": "tool_result", "content": "x" * size}]}})


def test_read_session_reads_back_past_huge_line(tmp_path, monkeypatch):
    # Echter Fall vom 20.10.: ein eingelesener Screenshot steht als eine
    # 650-KB-Zeile am Logende und füllt das ganze Leseende. Bis zum nächsten
    # Turn zeigte eine 30-%-Session "empty so far".
    _small_windows(monkeypatch)
    p = tmp_path / "s.jsonl"
    p.write_text(make_log("/proj/a", [
        big_line("user", 20_000),  # ältere Session: Ganzlesen darf nie greifen
        turn_line("claude-opus-5", {"input_tokens": 300_000}),
        big_line("user", 1_000),
    ]))
    assert runway.read_session(str(p))["total"] == 300_000


def test_read_session_reads_back_to_compact_boundary(tmp_path, monkeypatch):
    # Nach /compact schreibt Claude Code oft über 256 KB Anhänge (Skills,
    # Dateien), bevor der nächste Turn kommt — 20 von 54 echten Compacts.
    # Wer dann nur weiter zurück nach usage sucht, landet beim Vor-Compact-Stand.
    _small_windows(monkeypatch)
    p = tmp_path / "s.jsonl"
    p.write_text(make_log("/proj/a", [
        big_line("user", 20_000),  # ältere Session: Ganzlesen darf nie greifen
        turn_line("claude-opus-5", {"input_tokens": 900_000}),
        big_line("user", 2_000),  # hält den Turn aus dem Fenster mit der Compact-Zeile
        compact_line(30_000),
        big_line("attachment", 300),
    ]))
    s = runway.read_session(str(p))
    # Die Compact-Zeile nennt kein Modell. Ohne den Turn davor fiele die
    # Rechnung aufs 200K-Fenster zurück und zeigte das Fünffache.
    assert (s["total"], s["window"], s["pct"]) == (30_000, 1_000_000, 3)


def test_max_tail_covers_largest_measured_gap():
    # Gemessen am 21.10.2026 über 86 Logs aus 14 Tagen: der größte Abstand
    # zwischen zwei usage-/Compact-Zeilen war 15,1 MB (ein tool_result).
    # Eine kleinere Grenze lässt genau diese Sessions wieder leer aussehen.
    assert runway.MAX_TAIL_BYTES >= 15_100_000


def test_read_session_gives_up_at_max_tail(tmp_path, monkeypatch):
    # Ohne Grenze läse ein Log ohne verwertbare Zeile bei jedem Poll komplett.
    # Jenseits der Grenze bleibt die Session sichtbar leer, statt dass ein
    # uralter Wert auftaucht.
    _small_windows(monkeypatch, max_tail=800)
    p = tmp_path / "s.jsonl"
    p.write_text(make_log("/proj/a", [
        turn_line("claude-opus-5", {"input_tokens": 300_000}),
        big_line("user", 2_000),
    ]))
    assert runway.read_session(str(p)) is None


# --- find_active_sessions ---


# --- find_active_sessions: Degraded-Fallback ---


# --- running_claude_pids ---

def test_running_claude_procs_matches_comm_exactly(monkeypatch):
    # Exact-Match festzurren: weder startswith noch Substring darf hier greifen.
    out = (
        " 100 Wed Jul 29 20:05:49 2026 claude\n"
        " 101 Wed Jul 29 20:05:49 2026 claude-helper\n"
        " 102 Wed Jul 29 20:05:49 2026 node\n"
        " 103 Wed Jul 29 20:05:49 2026 /Applications/Claude.app/Contents/Helpers/x\n"
    )
    monkeypatch.setattr(runway.subprocess, "check_output", lambda *a, **k: out)
    assert runway.running_claude_procs() == {"100": "Wed Jul 29 20:05:49 2026"}


def test_running_claude_procs_preserves_padded_day(monkeypatch):
    # `ps` polstert den Tag rechtsbündig auf zwei Stellen und Claude Code schreibt
    # genau diesen String in die Statusdatei. Wortweises Zerlegen verlöre das
    # zweite Leerzeichen — der Vergleich in find_active_sessions schlüge dann an
    # jedem 1.–9. eines Monats für jede Session fehl.
    out = " 100 Sat Aug  1 08:21:05 2026     claude\n"
    monkeypatch.setattr(runway.subprocess, "check_output", lambda *a, **k: out)
    assert runway.running_claude_procs() == {"100": "Sat Aug  1 08:21:05 2026"}


def test_running_claude_procs_handles_wide_pid_column(monkeypatch):
    # Die Breite der PID-Spalte richtet sich nach der größten PID auf dem System.
    # Der Zeitstempel darf deshalb nicht an fester Absolutposition geschnitten
    # werden, sondern erst hinter der PID.
    out = ("    100 Sat Aug  1 08:21:05 2026     claude\n"
           " 999999 Sat Aug  1 09:00:00 2026     claude\n")
    monkeypatch.setattr(runway.subprocess, "check_output", lambda *a, **k: out)
    assert runway.running_claude_procs() == {
        "100": "Sat Aug  1 08:21:05 2026",
        "999999": "Sat Aug  1 09:00:00 2026",
    }


def test_running_claude_procs_asks_ps_in_utc_c_locale(monkeypatch):
    # procStart in der Statusdatei ist UTC/C-Locale. Fragt Runway das System
    # in Lokalzeit, passt der Vergleich nie und die Menubar bliebe leer.
    calls = []
    monkeypatch.setattr(runway.subprocess, "check_output",
                        lambda *a, **k: calls.append((a, k)) or "")
    runway.running_claude_procs()
    env = calls[0][1]["env"]
    assert env["LC_ALL"] == "C" and env["TZ"] == "UTC"


def test_running_claude_procs_uses_absolute_binary_with_timeout(monkeypatch):
    calls = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        return " 100 claude\n"

    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    runway.running_claude_procs()
    args, kwargs = calls[0]
    assert args[0][0] == "/bin/ps"
    assert kwargs["timeout"] == runway.SUBPROCESS_TIMEOUT


def test_running_claude_procs_returns_none_on_missing_ps(monkeypatch):
    def fake(*args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory: '/bin/ps'")

    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    assert runway.running_claude_procs() is None


def test_running_claude_procs_returns_none_on_ps_timeout(monkeypatch):
    def fake(*args, **kwargs):
        raise subprocess.TimeoutExpired([runway.PS_BIN], runway.SUBPROCESS_TIMEOUT)

    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    assert runway.running_claude_procs() is None


def test_running_claude_procs_returns_none_on_ps_failure(monkeypatch):
    def fake(*args, **kwargs):
        raise subprocess.CalledProcessError(1, [runway.PS_BIN])

    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    assert runway.running_claude_procs() is None


# --- Degraded-Modus: keine Benachrichtigungen ---


def _notify_stub():
    return types.SimpleNamespace(_thresholds={})


def test_notify_fires_above_red_threshold(monkeypatch):
    calls = []
    monkeypatch.setattr(runway, "notify", lambda *a: calls.append(a))
    # Name mit Anführungszeichen: er muss unverändert durchgereicht werden,
    # sonst zerlegt er später das AppleScript.
    runway.Runway._notify(_notify_stub(),
                          [{"sid": "s1", "name": 'proj "x"', "pct": 95}])
    assert len(calls) == 1
    assert calls[0][0] == 'Runway · proj "x"'


def test_notify_stays_silent_in_degraded_mode(monkeypatch):
    # Im Fallback weiß Runway nicht, welcher Ordner wirklich läuft — und ein
    # flackernder Fallback würde dieselbe Warnung immer wieder feuern.
    calls = []
    monkeypatch.setattr(runway, "notify", lambda *a: calls.append(a))
    runway.Runway._notify(_notify_stub(),
                          [{"sid": "s1", "name": "x", "pct": 95,
                            "degraded": True}])
    assert calls == []


# --- Statusdateien (~/.claude/sessions/<pid>.json) ---

@pytest.fixture(autouse=True)
def isolate_dirs(tmp_path, monkeypatch):
    """Schirmt alle gelesenen Orte ab, damit kein Test je echte
    lokale Daten sieht — sonst hinge die Suite am Zustand des Entwicklerrechners."""
    monkeypatch.setattr(runway, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(runway, "SETTINGS_FILE", tmp_path / "settings.json")


def write_status(tmp_path, pid, sid, cwd="/proj/a", name=None,
                 kind="interactive", proc_start="Wed Jul 29 20:05:49 2026",
                 **extra):
    d = tmp_path / "sessions"
    d.mkdir(exist_ok=True)
    data = {"pid": pid, "sessionId": sid, "cwd": cwd, "kind": kind,
            "procStart": proc_start, "name": name or f"proj-{pid}"}
    data.update(extra)
    (d / f"{pid}.json").write_text(json.dumps(data))


def write_log(tmp_path, sid, total, project="p1", model="claude-opus-4-8"):
    d = tmp_path / "projects" / project
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sid}.jsonl"
    p.write_text(make_turns("/proj/a", [(model, {"input_tokens": total})]))
    return p


def test_read_status_files_parses_all(tmp_path):
    write_status(tmp_path, 100, "sid-a")
    write_status(tmp_path, 200, "sid-b")
    got = {s["pid"]: s["sessionId"] for s in runway.read_status_files()}
    assert got == {100: "sid-a", 200: "sid-b"}


def test_read_status_files_skips_broken_json(tmp_path):
    write_status(tmp_path, 100, "sid-a")
    (tmp_path / "sessions" / "999.json").write_text("{ kaputt")
    assert [s["sessionId"] for s in runway.read_status_files()] == ["sid-a"]


def test_read_status_files_missing_dir_returns_empty(tmp_path):
    assert runway.read_status_files() == []


def test_session_log_path_finds_file_in_any_project_dir(tmp_path):
    write_log(tmp_path, "sid-a", 100_000, project="p1")
    want = write_log(tmp_path, "sid-b", 200_000, project="p2")
    assert runway.session_log_path("sid-b") == str(want)


def test_session_log_path_returns_none_when_missing(tmp_path):
    write_log(tmp_path, "sid-a", 100_000)
    assert runway.session_log_path("sid-unbekannt") is None


def test_session_log_path_ignores_subagent_logs(tmp_path):
    # Subagenten-Logs liegen eine Ebene tiefer unter <projekt>/<sid>/subagents/.
    # Nagelt das `*` gegen ein versehentliches `**` fest.
    sub = tmp_path / "projects" / "p1" / "sid-a" / "subagents"
    sub.mkdir(parents=True)
    (sub / "sid-a.jsonl").write_text("{}\n")
    assert runway.session_log_path("sid-a") is None


# --- find_active_sessions (neu: pro Session, nicht pro Ordner) ---

PSTART = "Wed Jul 29 20:05:49 2026"


def _alive(*pids):
    return {str(p): PSTART for p in pids}


def test_find_active_lists_each_session_in_same_cwd_separately(tmp_path, monkeypatch):
    # Die Anforderung: drei Terminals im selben Ordner sind drei Sessions.
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100, 200))
    write_status(tmp_path, 100, "sid-a", cwd="/proj/a", name="proj-a-7d")
    write_status(tmp_path, 200, "sid-b", cwd="/proj/a", name="proj-a-91")
    write_log(tmp_path, "sid-a", 240_000)
    write_log(tmp_path, "sid-b", 170_000)
    got = {s["name"]: s["pct"] for s in runway.find_active_sessions()}
    assert got == {"proj-a-7d": 24, "proj-a-91": 17}


def test_find_active_excludes_dead_pid(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100))
    write_status(tmp_path, 100, "sid-a")
    write_status(tmp_path, 999, "sid-tot")   # Karteileiche: Datei da, Prozess weg
    write_log(tmp_path, "sid-a", 100_000)
    write_log(tmp_path, "sid-tot", 900_000)
    assert [s["sid"] for s in runway.find_active_sessions()] == ["sid-a"]


def test_find_active_excludes_recycled_pid(tmp_path, monkeypatch):
    # PID lebt und heißt claude, ist aber ein anderer Prozess als der,
    # der die Statusdatei geschrieben hat.
    monkeypatch.setattr(runway, "running_claude_procs",
                        lambda: {"100": "Thu Jul 30 08:00:00 2026"})
    write_status(tmp_path, 100, "sid-a", proc_start=PSTART)
    write_log(tmp_path, "sid-a", 100_000)
    assert runway.find_active_sessions() == []


def test_find_active_keeps_session_on_single_digit_day(tmp_path, monkeypatch):
    # Bewusst gegen echte `ps`-Ausgabe statt gegen ein gemocktes running_claude_procs:
    # der Bug saß im Parser, nicht im Vergleich. Nur diese Kette deckt ihn ab.
    # An jedem 1.–9. eines Monats polstert `ps` den Tag ("Aug  1") — ging die
    # Polsterung verloren, verschwand jede Session aus der Menubar.
    monkeypatch.setattr(runway.subprocess, "check_output",
                        lambda *a, **k: " 100 Sat Aug  1 08:21:05 2026     claude\n")
    write_status(tmp_path, 100, "sid-a", proc_start="Sat Aug  1 08:21:05 2026")
    write_log(tmp_path, "sid-a", 100_000)
    assert [s["sid"] for s in runway.find_active_sessions()] == ["sid-a"]


def test_find_active_ignores_non_interactive_kinds(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100, 200))
    write_status(tmp_path, 100, "sid-a", kind="interactive")
    write_status(tmp_path, 200, "sid-bg", kind="daemon")
    write_log(tmp_path, "sid-a", 100_000)
    write_log(tmp_path, "sid-bg", 100_000)
    assert [s["sid"] for s in runway.find_active_sessions()] == ["sid-a"]


def test_find_active_prefers_explicit_log_path(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100))
    other = write_log(tmp_path, "woanders", 400_000, project="p9")
    write_status(tmp_path, 100, "sid-a", logPath=str(other))
    write_log(tmp_path, "sid-a", 100_000)
    assert runway.find_active_sessions()[0]["total"] == 400_000


def test_find_active_keeps_session_without_usable_turn(tmp_path, monkeypatch):
    # Frisch gestartet oder gerade ge-/clear-t: läuft, hat aber noch nichts
    # gerechnet. Muss sichtbar bleiben, sonst verschwindet ein echtes Terminal.
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100))
    write_status(tmp_path, 100, "sid-leer")
    d = tmp_path / "projects" / "p1"
    d.mkdir(parents=True)
    (d / "sid-leer.jsonl").write_text(
        make_turns("/proj/a", [("<synthetic>", {"input_tokens": 0})]))
    result = runway.find_active_sessions()
    assert len(result) == 1
    assert result[0]["pct"] is None


def test_find_active_keeps_session_without_log_file(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100))
    write_status(tmp_path, 100, "sid-ohne-log")
    result = runway.find_active_sessions()
    assert len(result) == 1 and result[0]["pct"] is None


def test_find_active_sorts_by_pct_desc_with_empty_last(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100, 200, 300))
    write_status(tmp_path, 100, "sid-klein", name="klein")
    write_status(tmp_path, 200, "sid-leer", name="leer")
    write_status(tmp_path, 300, "sid-gross", name="gross")
    write_log(tmp_path, "sid-klein", 100_000)
    write_log(tmp_path, "sid-gross", 800_000)
    assert [s["name"] for s in runway.find_active_sessions()] == ["gross", "klein", "leer"]


def test_find_active_empty_when_no_status_files(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100))
    assert runway.find_active_sessions() == []


def test_find_active_no_live_process_is_not_a_fallback(tmp_path, monkeypatch):
    # Leere Prozessliste heißt "keine Session" — nicht "Erkennung kaputt".
    monkeypatch.setattr(runway, "running_claude_procs", lambda: {})
    write_status(tmp_path, 100, "sid-a")
    write_log(tmp_path, "sid-a", 500_000)
    assert runway.find_active_sessions() == []


def test_find_active_shows_all_status_files_when_pid_check_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "running_claude_procs", lambda: None)
    write_status(tmp_path, 999, "sid-tot")   # PID lebt nicht — wird trotzdem gezeigt
    write_log(tmp_path, "sid-tot", 300_000)
    result = runway.find_active_sessions()
    assert len(result) == 1
    assert result[0]["degraded"] is True


def test_find_active_normal_sessions_are_not_degraded(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100))
    write_status(tmp_path, 100, "sid-a")
    write_log(tmp_path, "sid-a", 100_000)
    assert runway.find_active_sessions()[0]["degraded"] is False


def test_find_active_logs_warning_when_pid_check_fails(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(runway, "running_claude_procs", lambda: None)
    write_status(tmp_path, 100, "sid-a")
    with caplog.at_level(logging.WARNING, logger="runway"):
        runway.find_active_sessions()
    assert caplog.records


def test_find_active_no_warning_in_normal_mode(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100))
    write_status(tmp_path, 100, "sid-a")
    with caplog.at_level(logging.WARNING, logger="runway"):
        runway.find_active_sessions()
    assert not caplog.records


def test_read_session_without_cwd_still_reports_usage(tmp_path):
    # Identität kommt jetzt aus der Statusdatei — das Log wird nur noch
    # gefragt, wie voll es ist.
    p = tmp_path / "s.jsonl"
    p.write_text(json.dumps({"foo": "bar"}) + "\n" + json.dumps(
        {"message": {"usage": {"input_tokens": 250_000}, "model": "claude-opus-4-8"}}) + "\n")
    assert runway.read_session(str(p))["pct"] == 25


# --- Anzeige ---

def test_menu_label_uses_session_name(tmp_path):
    s = {"name": "proj-a-7d", "pct": 24, "total": 240_000, "window": 1_000_000}
    assert runway.menu_label(s) == "● proj-a-7d — 24% of 1M"


def test_menu_label_for_session_without_pct(tmp_path):
    s = {"name": "proj-a-7f", "pct": None, "total": None, "window": None}
    assert runway.menu_label(s) == "○ proj-a-7f — empty so far"


def test_notify_skips_sessions_without_pct(monkeypatch):
    calls = []
    monkeypatch.setattr(runway, "notify", lambda *a: calls.append(a))
    runway.Runway._notify(_notify_stub(), [{"sid": "s1", "name": "x", "pct": None}])
    assert calls == []


def test_notify_tracks_thresholds_per_session_id(monkeypatch):
    # Zwei Sessions im selben Ordner dürfen sich die Schwelle nicht teilen.
    calls = []
    monkeypatch.setattr(runway, "notify", lambda *a: calls.append(a))
    stub = _notify_stub()
    runway.Runway._notify(stub, [{"sid": "s1", "name": "a", "pct": 95},
                                 {"sid": "s2", "name": "b", "pct": 95}])
    assert len(calls) == 2


def test_find_active_excludes_dead_pid_without_proc_start(tmp_path, monkeypatch):
    # Ohne procStart in der Statusdatei ist die Prozessliste der einzige Wächter.
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100))
    write_status(tmp_path, 999, "sid-tot", proc_start=None)
    write_log(tmp_path, "sid-tot", 900_000)
    assert runway.find_active_sessions() == []


# --- v1.4.4: Prozessname als Pfad + Widerspruchsprüfung ---

def test_running_claude_procs_matches_full_path(monkeypatch):
    # Claude Code startet inzwischen aus ~/.local/bin, und `ps -o comm=` meldet
    # den vollen Pfad. Der nackte Name muss weiter gelten: fällt Claude Code
    # darauf zurück, darf die Erkennung nicht erneut kippen.
    out = (
        " 100 Wed Jul 29 20:05:49 2026 /Users/x/.local/bin/claude\n"
        " 101 Wed Jul 29 20:05:49 2026 claude\n"
        " 102 Wed Jul 29 20:05:49 2026 /Applications/Claude.app/Contents/Helpers/x\n"
        " 103 Wed Jul 29 20:05:49 2026 /usr/local/bin/claude-helper\n"
    )
    monkeypatch.setattr(runway.subprocess, "check_output", lambda *a, **k: out)
    assert runway.running_claude_procs() == {
        "100": "Wed Jul 29 20:05:49 2026",
        "101": "Wed Jul 29 20:05:49 2026",
    }


def test_unrecognized_counts_live_session_that_was_not_displayed(tmp_path, monkeypatch):
    # Der Kern: Prozess läuft, Startzeit passt — trotzdem kam nichts in der
    # Anzeige an. Dann liegt der Fehler bei uns, nicht beim Nutzer.
    monkeypatch.setattr(runway, "running_procs", lambda: _alive(100))
    write_status(tmp_path, 100, "sid-a")
    assert runway.live_registered_sessions() == 1


def test_unrecognized_ignores_dead_pid(tmp_path, monkeypatch):
    # Normalfall Feierabend: letztes Terminal zu, Statusdatei bleibt liegen,
    # weil Claude Code erst beim nächsten Start aufräumt. Kein Fehler.
    monkeypatch.setattr(runway, "running_procs", lambda: _alive(100))
    write_status(tmp_path, 999, "sid-tot")
    assert runway.live_registered_sessions() == 0


def test_unrecognized_ignores_recycled_pid(tmp_path, monkeypatch):
    # PID lebt, gehört aber einem anderen Prozess — erkennbar an der Startzeit.
    monkeypatch.setattr(runway, "running_procs", lambda: _alive(100))
    write_status(tmp_path, 100, "sid-a", proc_start="Mon Jul 27 08:00:00 2026")
    assert runway.live_registered_sessions() == 0


def test_unrecognized_ignores_non_interactive(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "running_procs", lambda: _alive(100))
    write_status(tmp_path, 100, "sid-bg", kind="bg")
    assert runway.live_registered_sessions() == 0


def test_unrecognized_silent_when_ps_unusable(tmp_path, monkeypatch):
    # Fällt `ps` aus, meldet das bereits der Degraded-Pfad. Zwei Meldungen für
    # denselben Defekt würden verwischen, welche greift.
    monkeypatch.setattr(runway, "running_procs", lambda: None)
    write_status(tmp_path, 100, "sid-a")
    assert runway.live_registered_sessions() == 0


def test_unrecognized_counts_all_affected_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "running_procs", lambda: _alive(100, 101))
    write_status(tmp_path, 100, "sid-a")
    write_status(tmp_path, 101, "sid-b")
    assert runway.live_registered_sessions() == 2


def test_broken_menu_lines_singular_and_plural():
    assert runway.broken_menu_lines(1) == [
        "⚠️ Detection broken",
        "1 session is running but not shown",
    ]
    assert runway.broken_menu_lines(3) == [
        "⚠️ Detection broken",
        "3 sessions are running but not shown",
    ]


# --- v1.4.5: procStart ist Pflicht, aber nur für die Anzeige ---

def test_find_active_excludes_live_pid_without_proc_start(tmp_path, monkeypatch):
    # Ohne Zeitstempel lässt sich nicht belegen, dass die PID noch derselben
    # Session gehört — eine neu vergebene Nummer würde eine beendete Session
    # wiederbeleben. Für die Anzeige zählt nur, was verifizierbar ist.
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100))
    write_status(tmp_path, 100, "sid-a", proc_start=None)
    write_log(tmp_path, "sid-a", 100_000)
    assert runway.find_active_sessions() == []


def test_unverifiable_session_still_triggers_the_contradiction(tmp_path, monkeypatch):
    # Gegenstück zum Test darüber, und der eigentliche Punkt der Asymmetrie:
    # Die Anzeige ist streng, die Widerspruchsprüfung bleibt großzügig. Sonst
    # verschwänden Sessions ohne procStart lautlos — genau die Fehlerklasse,
    # gegen die 1.4.4 gebaut wurde. Dieser Test startet grün; er hält die
    # Großzügigkeit fest, damit niemand später beide Stellen gleich verschärft.
    monkeypatch.setattr(runway, "running_procs", lambda: _alive(100))
    write_status(tmp_path, 100, "sid-a", proc_start=None)
    assert runway.live_registered_sessions() == 1


# --- v1.5.0: Klick auf eine Session-Zeile holt ihr Terminal-Fenster nach vorn ---

# Echte `ps -o tty=,lstart=`-Ausgabe, per `od -c` abgenommen. Die Polsterung ist
# der Punkt: `ps` füllt die tty-Spalte rechts auf und hängt hinter lstart noch
# vier Leerzeichen an. Eine Implementierung mit rstrip("\n") bestünde eine
# Fixture ohne diese Leerzeichen und lieferte real "/dev/ttys000 " — ein Pfad,
# der nie einen Tab trifft. Genau die Falle des v1.4.3-Bugs.
PS_TTY_LINE = "ttys000  Fri Sep  4 07:13:14 2026    \n"
PS_NO_TTY_LINE = "??       Fri Sep  4 07:10:21 2026    \n"
TTY_PSTART = "Fri Sep  4 07:13:14 2026"


def _two_call_stub(ps_out=PS_TTY_LINE, osa_out="ok\n", osa_exc=None, calls=None):
    """Stub für beide check_output-Aufrufe von reveal_terminal.

    Muss verzweigen: ps und osascript laufen über denselben gepatchten Namen.
    Ein `lambda *a, **k: ps_out` beantwortete auch osascript mit der tty-Zeile
    und ließe Tests aus dem falschen Grund umfallen."""
    def fake(*args, **kwargs):
        if calls is not None:
            calls.append((args, kwargs))
        if args[0][0] == runway.PS_BIN:
            return ps_out
        if osa_exc is not None:
            raise osa_exc
        return osa_out
    return fake


def test_terminal_tty_strips_ps_column_padding(monkeypatch):
    monkeypatch.setattr(runway.subprocess, "check_output",
                        lambda *a, **k: PS_TTY_LINE)
    assert runway.terminal_tty(1360, TTY_PSTART) == "/dev/ttys000"


def test_terminal_tty_rejects_recycled_pid(monkeypatch):
    # Der Klick-Pfad muss die Zuordnung PID→Session genauso belegen wie die
    # Anzeige (find_active_sessions, Zeile 273). Ein zweiter PID-Konsument, der
    # sie nur glaubt, holte im Zweifel ein fremdes Fenster nach vorn — und das
    # sähe exakt wie Erfolg aus.
    monkeypatch.setattr(runway.subprocess, "check_output",
                        lambda *a, **k: PS_TTY_LINE)
    assert runway.terminal_tty(1360, "Tue Sep  8 15:12:42 2026") is None


def test_terminal_tty_none_without_controlling_terminal(monkeypatch):
    monkeypatch.setattr(runway.subprocess, "check_output",
                        lambda *a, **k: PS_NO_TTY_LINE)
    assert runway.terminal_tty(1, "Fri Sep  4 07:10:21 2026") is None


@pytest.mark.parametrize("exc", [
    OSError("boom"),
    subprocess.TimeoutExpired(["/bin/ps"], 5),
    subprocess.CalledProcessError(1, ["/bin/ps"]),
])
def test_terminal_tty_returns_none_when_ps_fails(monkeypatch, exc):
    def fake(*a, **k):
        raise exc
    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    assert runway.terminal_tty(1360, TTY_PSTART) is None


def test_terminal_tty_asks_ps_in_utc_c_locale(monkeypatch):
    # procStart steht in der Statusdatei genau in diesem Format. Ohne LC_ALL/TZ
    # verglichen wir zwei verschiedene Schreibweisen derselben Zeit.
    seen = {}
    def fake(*args, **kwargs):
        seen.update(kwargs)
        seen["argv"] = args[0]
        return PS_TTY_LINE
    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    runway.terminal_tty(1360, TTY_PSTART)
    assert seen["env"]["LC_ALL"] == "C"
    assert seen["env"]["TZ"] == "UTC"
    assert seen["argv"][0] == runway.PS_BIN
    assert seen["timeout"] == runway.SUBPROCESS_TIMEOUT


def test_reveal_terminal_ok(monkeypatch):
    monkeypatch.setattr(runway.subprocess, "check_output", _two_call_stub())
    assert runway.reveal_terminal(1360, TTY_PSTART) == "ok"


def test_reveal_terminal_notfound(monkeypatch):
    monkeypatch.setattr(runway.subprocess, "check_output",
                        _two_call_stub(osa_out="notfound\n"))
    assert runway.reveal_terminal(1360, TTY_PSTART) == "notfound"


def test_reveal_terminal_denied_when_automation_is_blocked(monkeypatch):
    # Verweigerte Freigabe ist mit zwei Klicks behoben, "kein Terminal-Tab" ist
    # Normalbetrieb. Beides in einen Text zu werfen wäre der v1.4.4-Fehler.
    exc = subprocess.CalledProcessError(1, ["/usr/bin/osascript"])
    exc.stderr = "execution error: Not authorized to send Apple events to Terminal. (-1743)"
    monkeypatch.setattr(runway.subprocess, "check_output",
                        _two_call_stub(osa_exc=exc))
    assert runway.reveal_terminal(1360, TTY_PSTART) == "denied"


def test_reveal_terminal_skips_osascript_without_tty(monkeypatch):
    calls = []
    monkeypatch.setattr(runway.subprocess, "check_output",
                        _two_call_stub(ps_out=PS_NO_TTY_LINE, calls=calls))
    assert runway.reveal_terminal(1, "Fri Sep  4 07:10:21 2026") == "notfound"
    assert [c[0][0][0] for c in calls] == [runway.PS_BIN]


def test_reveal_terminal_hands_the_script_to_osascript_on_stdin(monkeypatch):
    # Das "-" ist zwingend: ohne es liest osascript das Argument als Dateinamen
    # und bricht ab. Fällt beim Refactor sonst still weg.
    calls = []
    monkeypatch.setattr(runway.subprocess, "check_output",
                        _two_call_stub(calls=calls))
    runway.reveal_terminal(1360, TTY_PSTART)
    args, kwargs = calls[-1]
    assert args[0] == [runway.OSASCRIPT_BIN, "-", "/dev/ttys000"]
    assert kwargs["input"] == runway.REVEAL_SCRIPT
    assert kwargs["text"] is True


def test_session_callbacks_each_row_carries_its_own_pid():
    # Die Falle, die keiner der isolierten Tests sieht: teilen sich die Lambdas
    # die Schleifenvariable (late binding), öffnet jede Zeile das Fenster der
    # zuletzt gebauten Session — ein Klick, ein Fenster kommt nach vorn,
    # ununterscheidbar vom Erfolg.
    seen = []
    sessions = [
        {"name": "a", "pct": 50, "total": 1, "window": 2, "pid": 100,
         "proc_start": "PS-A", "degraded": False},
        {"name": "b", "pct": 10, "total": 1, "window": 2, "pid": 200,
         "proc_start": "PS-B", "degraded": False},
    ]
    entries = runway.session_callbacks(sessions, lambda *a: seen.append(a),
                                       lambda *a: None)
    for _label, cb in entries:
        cb(object())
    assert seen == [(100, "PS-A"), (200, "PS-B")]


def test_session_callbacks_stay_inert_in_degraded_mode():
    # Ohne Prozessliste stehen ungeprüfte Karteileichen im Menü. Deren PID kann
    # längst neu vergeben sein — ein Klick holte dann ein fremdes Fenster nach
    # vorn. Dieselbe Begründung, aus der _notify() im Degraded-Modus schweigt.
    sessions = [{"name": "a", "pct": None, "total": None, "window": None,
                 "pid": 100, "proc_start": "PS-A", "degraded": True}]
    assert [cb for _label, cb in runway.session_callbacks(
        sessions, lambda *a: None, lambda *a: None)] == [None]


def test_session_callbacks_stay_inert_without_proc_start():
    sessions = [{"name": "a", "pct": None, "total": None, "window": None,
                 "pid": 100, "proc_start": None, "degraded": False}]
    assert [cb for _label, cb in runway.session_callbacks(
        sessions, lambda *a: None, lambda *a: None)] == [None]


def test_session_callbacks_keep_the_menu_label():
    sessions = [{"name": "a", "pct": 50, "total": 1_000, "window": 2_000,
                 "pid": 100, "proc_start": "PS-A", "degraded": False}]
    labels = [label for label, _cb in runway.session_callbacks(
        sessions, lambda *a: None, lambda *a: None)]
    assert labels == [runway.menu_label(sessions[0])]


def test_find_active_carries_pid_and_proc_start(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100))
    write_status(tmp_path, 100, "sid-a")
    write_log(tmp_path, "sid-a", 100_000)
    got = runway.find_active_sessions()
    assert (got[0]["pid"], got[0]["proc_start"]) == (100, PSTART)


def test_reveal_starts_the_work_off_the_main_thread(monkeypatch):
    # Ein AppleEvent blockiert, solange der Freigabedialog offen steht. Synchron
    # im Main-Thread hieße: Menüleiste eingefroren, und der Timeout killt den
    # Dialog, bevor der Nutzer entschieden hat.
    started = {}
    class FakeThread:
        def __init__(self, target=None, args=(), daemon=None):
            started["args"] = args
            started["daemon"] = daemon
        def start(self):
            started["started"] = True
    monkeypatch.setattr(runway.threading, "Thread", FakeThread)
    stub = types.SimpleNamespace(_reveal_worker=lambda *a: None)
    opener = lambda *a: "ok"
    runway.Runway._in_background(stub, opener, 100, "PS-A")
    assert started["args"] == (opener, 100, "PS-A")
    assert started["daemon"] is True
    assert started["started"] is True


def test_reveal_worker_stays_silent_on_success(monkeypatch):
    calls = []
    monkeypatch.setattr(runway, "call_after", lambda *a: calls.append(a))
    stub = types.SimpleNamespace(_reveal_failed=lambda *a: None)
    seen = []
    runway.Runway._reveal_worker(stub, lambda *a: seen.append(a) or "ok",
                                 100, "PS-A")
    assert seen == [(100, "PS-A")]
    assert calls == []


def test_reveal_worker_reports_failure_on_the_main_thread(monkeypatch):
    calls = []
    monkeypatch.setattr(runway, "call_after", lambda *a: calls.append(a))
    stub = types.SimpleNamespace(_reveal_failed=lambda *a: None)
    runway.Runway._reveal_worker(stub, lambda *a: "notfound", 100, "PS-A")
    assert len(calls) == 1
    assert calls[0][1] == "notfound"


@pytest.mark.parametrize("result", ["notfound", "denied"])
def test_reveal_failed_alerts_instead_of_notifying(monkeypatch, result):
    # rumps.notification erreicht diese App nachweislich nicht: Runway steht
    # nicht in com.apple.ncprefs, und macOS unterdrückt Mitteilungen der
    # Vordergrund-App. rumps.alert zeichnet die App selbst.
    seen = []
    monkeypatch.setattr(runway.rumps, "alert", lambda *a, **k: seen.append(k))
    runway.Runway._reveal_failed(types.SimpleNamespace(), result)
    assert len(seen) == 1


def test_reveal_failed_names_the_cause():
    # Zwei Ursachen, zwei Texte. Die eine ist mit zwei Klicks behoben, die
    # andere ist Normalbetrieb — ein gemeinsamer Text zeigte dauerhaft auf die
    # falsche Ursache.
    assert runway.REVEAL_MESSAGES["notfound"] != runway.REVEAL_MESSAGES["denied"]
    assert "Automation" in runway.REVEAL_MESSAGES["denied"]


# --- v1.5.1: Mitteilungen laufen über osascript ---

def test_notify_hands_title_and_message_to_osascript_as_arguments():
    # Belegt, warum argv und nicht Interpolation: ein Session-Name mit
    # Anführungszeichen erzeugt im Skripttext einen AppleScript-Syntaxfehler
    # (real geprüft: "-2740"), als Argument geht er unverändert durch.
    calls = []
    import unittest.mock as mock
    with mock.patch.object(runway.subprocess, "check_output",
                           side_effect=lambda *a, **k: calls.append((a, k)) or ""):
        runway.notify('obsidian "4f" 🔴', "Context 80% full")
    args, kwargs = calls[0]
    assert args[0] == [runway.OSASCRIPT_BIN, "-", 'obsidian "4f" 🔴', "Context 80% full"]
    assert kwargs["input"] == runway.NOTIFY_SCRIPT
    assert kwargs["text"] is True


@pytest.mark.parametrize("exc", [
    OSError("boom"),
    subprocess.TimeoutExpired(["/usr/bin/osascript"], 5),
    subprocess.CalledProcessError(1, ["/usr/bin/osascript"]),
])
def test_notify_survives_a_broken_osascript(monkeypatch, caplog, exc):
    # Eine gescheiterte Warnung darf den Poll nicht abreißen lassen — sonst
    # bliebe die Menüleiste beim letzten Wert stehen, ohne Hinweis.
    def fake(*a, **k):
        raise exc
    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    with caplog.at_level(logging.WARNING, logger="runway"):
        runway.notify("Runway", "Context 80% full")
    assert caplog.records


def test_notify_script_takes_its_text_from_arguments():
    # Steht der Text im Skript statt in argv, ist die Escaping-Falle zurück.
    assert "item 1 of argv" in runway.NOTIFY_SCRIPT
    assert "item 2 of argv" in runway.NOTIFY_SCRIPT


def test_notify_names_runway_in_the_title():
    # Die Mitteilung erscheint unter dem Symbol des Skripteditors — ohne
    # "Runway" im Titel wäre nicht erkennbar, woher die Warnung kommt.
    calls = []
    import unittest.mock as mock
    with mock.patch.object(runway, "notify", lambda *a: calls.append(a)):
        runway.Runway._notify(_notify_stub(),
                              [{"sid": "s1", "name": "vault", "pct": 95}])
    assert calls[0][0] == "Runway · vault"


def test_notify_recommends_compact_not_clear():
    # /clear wirft die Sitzung weg, /compact verdichtet sie und behält die
    # Arbeit. Bei Platzmangel ist das der richtige Rat.
    calls = []
    import unittest.mock as mock
    with mock.patch.object(runway, "notify", lambda *a: calls.append(a)):
        runway.Runway._notify(_notify_stub(),
                              [{"sid": "s1", "name": "vault", "pct": 95}])
    assert "/compact" in calls[0][1]
    assert "/clear" not in calls[0][1]
    # Wortlaut festgenagelt: ein Mitteilungs-Banner zeigt rund zwei Zeilen,
    # längerer Text wird abgeschnitten.
    assert calls[0][1] == "Context 95% full — /compact to free space"


# --- v1.5.1: Fenstergröße statt absoluter Tokenzahl ---

@pytest.mark.parametrize("n,expected", [
    (1_000_000, "1M"),
    (200_000, "200K"),
    (2_000_000, "2M"),
    (500, "500"),
])
def test_fmt_window(n, expected):
    assert runway.fmt_window(n) == expected


def test_menu_label_shows_the_window_so_a_wrong_model_is_visible():
    # Kennt context_window_for() ein Modell nicht, fällt es auf 200K zurück und
    # der Prozentsatz wird zu hoch. Die Fenstergröße ist die einzige Stelle, an
    # der das auffällt — ohne sie sähe der Fehlerfall aus wie ein echter hoher
    # Stand.
    unknown = {"name": "neu", "pct": 84, "total": 168_000,
               "window": runway.DEFAULT_CONTEXT_WINDOW}
    known = {"name": "neu", "pct": 84, "total": 840_000, "window": 1_000_000}
    assert runway.menu_label(unknown) == "🔴 neu — 84% of 200K"
    assert runway.menu_label(known) == "🔴 neu — 84% of 1M"
    assert runway.menu_label(unknown) != runway.menu_label(known)


# --- v1.6.0: Wo die Session läuft ---

DESKTOP_ID = "local_c11d4052-d62d-4822-8cd3-d1044704a833"


@pytest.fixture(autouse=True)
def forbid_real_open(monkeypatch):
    """Kein Test darf je die echte Desktop-App ansteuern: ein durchgerutschter
    Aufruf holte mitten im Testlauf ein Fenster nach vorn. Literal statt
    runway.OPEN_BIN, damit die Sperre nicht an der Konstante hängt, die sie
    bewacht."""
    real = subprocess.check_output
    def guard(*args, **kwargs):
        if args and args[0] and args[0][0] == "/usr/bin/open":
            raise AssertionError("test tried to run the real /usr/bin/open")
        return real(*args, **kwargs)
    monkeypatch.setattr(runway.subprocess, "check_output", guard)


@pytest.mark.parametrize("entrypoint,expected", [
    ("cli", "terminal"),
    # Ältere Claude-Code-Versionen schreiben das Feld nicht. Was nicht gemeldet
    # wird, bleibt Terminal — sonst stünde plötzlich jede alte Session als
    # "other" im Menü.
    (None, "terminal"),
    ("", "terminal"),
    ("claude-desktop", "desktop"),
    ("claude-desktop-3p", "desktop-3p"),
    ("claude-vscode", "editor"),
    ("sdk-cli", "script"),
    ("sdk-ts", "script"),
    ("sdk-py", "script"),
    ("local-agent", "other"),
    ("something-new", "other"),
])
def test_surface_maps_entrypoints(entrypoint, expected):
    assert runway.surface(entrypoint) == expected


def _row(name="a", pct=24, **extra):
    s = {"name": name, "pct": pct, "total": 240_000, "window": 1_000_000}
    s.update(extra)
    return s


@pytest.mark.parametrize("extra,suffix", [
    ({}, ""),
    ({"entrypoint": "cli"}, ""),
    # Leer darf kein hängendes " · " erzeugen.
    ({"entrypoint": None}, ""),
    ({"entrypoint": ""}, ""),
    ({"entrypoint": "claude-desktop"}, " · Desktop"),
    ({"entrypoint": "claude-desktop-3p"}, " · Desktop"),
    ({"entrypoint": "claude-vscode"}, " · Editor"),
    ({"entrypoint": "sdk-cli"}, " · Script"),
    ({"entrypoint": "local-agent"}, " · other"),
])
def test_menu_label_marks_where_the_session_runs(extra, suffix):
    # Anlass: 4 Terminal-Tabs offen, Runway zeigte 6 — zwei liefen in der
    # Desktop-App. Terminal ist der Normalfall und bleibt unmarkiert.
    assert runway.menu_label(_row(**extra)) == f"● a — 24% of 1M{suffix}"


def test_menu_label_marks_an_empty_desktop_session_too():
    s = _row(pct=None, total=None, window=None, entrypoint="claude-desktop")
    assert runway.menu_label(s) == "○ a — empty so far · Desktop"


def test_find_active_carries_where_the_session_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100, 200))
    write_status(tmp_path, 100, "sid-a", entrypoint="claude-desktop",
                 hostSessionId=DESKTOP_ID)
    write_status(tmp_path, 200, "sid-b")  # ältere Version: beide Felder fehlen
    write_log(tmp_path, "sid-a", 200_000)
    write_log(tmp_path, "sid-b", 100_000)
    got = {s["pid"]: (s["entrypoint"], s["host_session_id"])
           for s in runway.find_active_sessions()}
    assert got == {100: ("claude-desktop", DESKTOP_ID), 200: (None, None)}


def _click_row(pid, entrypoint=None, host=None, degraded=False,
               proc_start=PSTART):
    return {"name": f"s{pid}", "pct": 10, "total": 1, "window": 2, "pid": pid,
            "proc_start": proc_start, "degraded": degraded,
            "entrypoint": entrypoint, "host_session_id": host}


def test_session_callbacks_send_desktop_rows_to_the_desktop_app():
    # Zwei Desktop-Zeilen mit verschiedenen Kennungen, keine davon als letzte:
    # teilten sich die Lambdas die Schleifenvariable, öffnete jede Zeile die
    # zuletzt gebaute Session — und das sähe in der App wie Erfolg aus.
    terminal, desktop = [], []
    sessions = [
        _click_row(100, "claude-desktop", "local_aaa"),
        _click_row(200, "cli"),
        _click_row(300, "claude-desktop", "local_bbb"),
        _click_row(400),
    ]
    entries = runway.session_callbacks(sessions,
                                       lambda *a: terminal.append(a),
                                       lambda *a: desktop.append(a))
    for _label, cb in entries:
        cb(object())
    assert desktop == [("local_aaa",), ("local_bbb",)]
    assert terminal == [(200, PSTART), (400, PSTART)]


def test_session_callbacks_keep_everything_else_on_the_terminal_path():
    # Desktop mit Drittanbieter-Backend: die App sperrt Deep-Links dort selbst,
    # und `open` meldete trotzdem Erfolg — ein Klick ohne jede Wirkung. Der
    # Terminal-Pfad endet dagegen sichtbar bei "notfound". Dasselbe für Editor
    # und Skripte. Eine cli-Zeile mit hostSessionId (geerbte Variable) bleibt
    # Terminal: entscheidend ist der Ort, nicht das Vorhandensein einer Kennung.
    terminal, desktop = [], []
    sessions = [
        _click_row(100, "claude-desktop-3p", "local_aaa"),
        _click_row(200, "claude-vscode"),
        _click_row(300, "sdk-cli"),
        _click_row(400, "cli", "local_bbb"),
        _click_row(500, "local-agent"),
    ]
    entries = runway.session_callbacks(sessions,
                                       lambda *a: terminal.append(a),
                                       lambda *a: desktop.append(a))
    for _label, cb in entries:
        cb(object())
    assert desktop == []
    assert [pid for pid, _ in terminal] == [100, 200, 300, 400, 500]


@pytest.mark.parametrize("row", [
    _click_row(100, "claude-desktop", "local_aaa", degraded=True),
    _click_row(100, "claude-desktop", "local_aaa", proc_start=None),
])
def test_session_callbacks_desktop_rows_follow_the_same_guard(row):
    # Der Desktop-Sprung braucht pid und procStart selbst nicht. Die Regel gilt
    # trotzdem für alle Zeilen: im Degraded-Modus steht im Menü womöglich eine
    # Karteileiche, und "eine Zeile ist klickbar, die andere nicht" wäre aus
    # dem Menü heraus nicht zu verstehen.
    entries = runway.session_callbacks([row], lambda *a: None, lambda *a: None)
    assert [cb for _label, cb in entries] == [None]


def _open_stub(calls, exc=None):
    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        if exc is not None:
            raise exc
        return ""
    return fake


def test_open_desktop_session_hands_the_link_to_open(monkeypatch):
    calls = []
    monkeypatch.setattr(runway.subprocess, "check_output", _open_stub(calls))
    assert runway.open_desktop_session(DESKTOP_ID) == "ok"
    args, kwargs = calls[0]
    # Absoluter Pfad aus demselben Grund wie PS_BIN: py2app erbt keinen PATH.
    assert args[0] == ["/usr/bin/open",
                       f"claude://code/continue?session={DESKTOP_ID}"]
    assert kwargs["timeout"] == runway.SUBPROCESS_TIMEOUT


def test_open_desktop_session_accepts_the_longest_id_the_app_does(monkeypatch):
    calls = []
    monkeypatch.setattr(runway.subprocess, "check_output", _open_stub(calls))
    assert runway.open_desktop_session("local_" + "a" * 64) == "ok"


@pytest.mark.parametrize("host_id", [
    None,
    "",
    "local_",
    # "last" nimmt die App an und öffnet die *jüngste* Session — die falsche,
    # und es sähe aus wie Erfolg.
    "last",
    # Pythons `$` passt auch vor einem abschließenden Zeilenumbruch, das `$`
    # der App nicht. Deshalb fullmatch.
    "local_abc\n",
    "local_" + "a" * 65,
    "local_x&session=last",
    # Eine CLI-sessionId ist keine Desktop-Kennung.
    "8b4cad53-026e-412e-8d82-27122d1ac554",
])
def test_open_desktop_session_refuses_ids_the_app_would_misread(monkeypatch, host_id):
    calls = []
    monkeypatch.setattr(runway.subprocess, "check_output", _open_stub(calls))
    assert runway.open_desktop_session(host_id) == "notfound"
    assert calls == []


@pytest.mark.parametrize("exc", [
    OSError("boom"),
    subprocess.TimeoutExpired(["/usr/bin/open"], 5),
    subprocess.CalledProcessError(1, ["/usr/bin/open"]),
])
def test_open_desktop_session_reports_a_failed_open(monkeypatch, caplog, exc):
    monkeypatch.setattr(runway.subprocess, "check_output", _open_stub([], exc))
    with caplog.at_level(logging.WARNING, logger="runway"):
        assert runway.open_desktop_session(DESKTOP_ID) == "desktop_failed"
    assert caplog.records


def test_every_click_result_has_a_message(monkeypatch):
    # Ein Ergebnis ohne Text wäre ein KeyError in einem rumps-Callback — rumps
    # schluckt ihn, und der Klick bliebe ohne jede Reaktion. Deshalb laufen
    # hier die echten Rückgabewerte beider Öffner durch _reveal_failed.
    results = set()
    monkeypatch.setattr(runway.subprocess, "check_output",
                        _open_stub([], OSError("boom")))
    results.add(runway.open_desktop_session(DESKTOP_ID))
    results.add(runway.open_desktop_session("last"))
    monkeypatch.setattr(runway.subprocess, "check_output",
                        _two_call_stub(ps_out=PS_NO_TTY_LINE))
    results.add(runway.reveal_terminal(1, "Fri Sep  4 07:10:21 2026"))
    exc = subprocess.CalledProcessError(1, ["/usr/bin/osascript"])
    exc.stderr = "Not authorized to send Apple events to Terminal. (-1743)"
    monkeypatch.setattr(runway.subprocess, "check_output",
                        _two_call_stub(osa_exc=exc))
    results.add(runway.reveal_terminal(1360, TTY_PSTART))
    assert results == {"desktop_failed", "notfound", "denied"}
    seen = []
    monkeypatch.setattr(runway.rumps, "alert", lambda *a, **k: seen.append(k))
    for r in results:
        runway.Runway._reveal_failed(types.SimpleNamespace(), r)
    assert len(seen) == len(results)


def test_notfound_names_both_places_runway_can_reach():
    # Seit 1.6.0 landen hier auch Editor-, Skript- und Drittanbieter-Desktop-
    # Sessions. Der Text muss sagen, wohin Runway springen *kann* — der alte
    # nannte nur Terminal.app und wäre bei einer Desktop-Zeile falsch gewesen.
    msg = runway.REVEAL_MESSAGES["notfound"]
    assert "Terminal.app" in msg
    assert "Claude Desktop" in msg


def test_desktop_failure_is_told_apart_from_notfound():
    assert (runway.REVEAL_MESSAGES["desktop_failed"]
            != runway.REVEAL_MESSAGES["notfound"])
    assert "Claude Desktop" in runway.REVEAL_MESSAGES["desktop_failed"]


def test_reveal_runs_the_terminal_opener_in_background():
    seen = []
    stub = types.SimpleNamespace(_in_background=lambda *a: seen.append(a))
    runway.Runway._reveal(stub, 100, "PS-A")
    assert seen == [(runway.reveal_terminal, 100, "PS-A")]


def test_open_desktop_runs_the_desktop_opener_in_background():
    seen = []
    stub = types.SimpleNamespace(_in_background=lambda *a: seen.append(a))
    runway.Runway._open_desktop(stub, DESKTOP_ID)
    assert seen == [(runway.open_desktop_session, DESKTOP_ID)]


def test_update_wires_each_row_to_its_own_opener(monkeypatch):
    # Die Verdrahtung in update() prüft sonst niemand: beide Öffner auf
    # _reveal gelegt, bestünde jeder Test oben — und jeder Desktop-Klick endete
    # bei "notfound".
    sessions = [_click_row(100, "claude-desktop", DESKTOP_ID),
                _click_row(200, "cli")]
    monkeypatch.setattr(runway, "find_active_sessions", lambda: sessions)
    class FakeItem:
        def __init__(self, title, callback=None):
            self.title, self.callback = title, callback
    monkeypatch.setattr(runway.rumps, "MenuItem", FakeItem)
    items, terminal, desktop = [], [], []
    stub = types.SimpleNamespace(
        title=None,
        _rebuild_menu=items.extend,
        _notify=lambda s: None,
        _reveal=lambda *a: terminal.append(a),
        _open_desktop=lambda *a: desktop.append(a),
    )
    runway.Runway.update(stub, None)
    for item in items:
        item.callback(item)
    assert desktop == [(DESKTOP_ID,)]
    assert terminal == [(200, PSTART)]
    assert items[0].title.endswith(" · Desktop")


# --- v1.6.4: Gemessen wird bis zum automatischen Zusammenfassen ---

def _compact_case(tmp_path, monkeypatch, setting=None, version="2.1.339",
                  model="claude-opus-5-5", total=328_017):
    """Eine laufende Session samt Einstellungsdatei → (pct, window)."""
    monkeypatch.setattr(runway, "running_claude_procs", lambda: _alive(100))
    extra = {"version": version} if version else {}
    write_status(tmp_path, 100, "sid-a", **extra)
    write_log(tmp_path, "sid-a", total, model=model)
    if setting is not None:
        (tmp_path / "settings.json").write_text(json.dumps(
            {"modelSettings": {model: {"autoCompactWindow": setting}}}))
    s = runway.find_active_sessions()[0]
    return s["pct"], s["window"]


@pytest.mark.parametrize("setting", ["auto", None])
def test_opus_5_5_on_auto_is_measured_against_400k(tmp_path, monkeypatch, setting):
    # Der Fall vom 8.12.2026: Claude Code meldete rund 80 %, Runway 32 %.
    assert _compact_case(tmp_path, monkeypatch, setting) == (82, 400_000)


@pytest.mark.parametrize("version,window", [
    ("2.1.334", 400_000),    # ab hier gilt "auto" als rund 400K
    ("2.1.333", 1_000_000),
    ("2.1.99", 1_000_000),   # als Text verglichen wäre 99 größer als 334
    ("2.2.0", 400_000),
    (None, 1_000_000),
    ("kaputt", 1_000_000),
])
def test_auto_window_depends_on_the_version(tmp_path, monkeypatch, version, window):
    assert _compact_case(tmp_path, monkeypatch, "auto", version)[1] == window


@pytest.mark.parametrize("model,setting,window", [
    ("claude-opus-5-5", 1_000_000, 1_000_000),    # fester Wert schlägt "auto"
    ("claude-sonnet-5-5", 500_000, 500_000),      # gilt für jedes Modell
    ("claude-haiku-4-5", 1_000_000, 200_000),     # nie größer als das Modell
    ("claude-sonnet-5-5", "auto", 1_000_000),     # 400K nur bei Opus 5.5 gemessen
    ("claude-sonnet-5-5", 0, 1_000_000),          # unbrauchbar, keine Division durch 0
    ("claude-sonnet-5-5", True, 1_000_000),       # True ist in Python eine 1
])
def test_window_follows_the_setting(tmp_path, monkeypatch, model, setting, window):
    assert _compact_case(tmp_path, monkeypatch, setting, model=model)[1] == window


@pytest.mark.parametrize("content", [
    "{halb geschrieben", "[]", '{"modelSettings": []}',
    '{"modelSettings": {"claude-opus-5-5": null}}',
])
def test_unusable_settings_file_does_not_stop_the_display(tmp_path, monkeypatch, content):
    (tmp_path / "settings.json").write_text(content)
    assert _compact_case(tmp_path, monkeypatch) == (82, 400_000)
