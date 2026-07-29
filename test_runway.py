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
    ("unknown-model", 200_000),
    ("", 200_000),
    (None, 200_000),
])
def test_context_window_for(model, expected):
    assert runway.context_window_for(model) == expected


# --- fmt ---

@pytest.mark.parametrize("n,expected", [
    (1_234_567, "1.234.567"),
    (1_000_000, "1.000.000"),
    (500, "500"),
    (0, "0"),
])
def test_fmt(n, expected):
    assert runway.fmt(n) == expected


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
    assert s["project"] == "project"
    assert s["project_cwd"] == "/Users/test/project"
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


def test_read_session_no_cwd_returns_none(tmp_path):
    p = tmp_path / "s.jsonl"
    p.write_text(
        json.dumps({"foo": "bar"}) + "\n"
        + json.dumps({"message": {"usage": {"input_tokens": 1}, "model": "opus"}}) + "\n")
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
    s = runway.read_session(str(p))
    assert s["project_cwd"] == "/big/proj"
    assert s["total"] == 250_000


# --- find_active_sessions ---

def test_find_active_no_running_processes(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: set())
    write_active(tmp_path, "a.jsonl", "/proj/a", 500_000, time.time())
    assert runway.find_active_sessions() == []


def test_find_active_includes_matching_cwd(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: {"/proj/a"})
    write_active(tmp_path, "a.jsonl", "/proj/a", 500_000, time.time())
    result = runway.find_active_sessions()
    assert len(result) == 1
    assert result[0]["project"] == "a"


def test_find_active_excludes_nonmatching_cwd(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: {"/proj/other"})
    write_active(tmp_path, "a.jsonl", "/proj/a", 500_000, time.time())
    assert runway.find_active_sessions() == []


def test_find_active_dedups_by_cwd_to_one_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: {"/proj/a"})
    now = time.time()
    write_active(tmp_path, "old.jsonl", "/proj/a", 100_000, now - 100)
    write_active(tmp_path, "new.jsonl", "/proj/a", 200_000, now - 10)
    result = runway.find_active_sessions()
    assert len(result) == 1
    assert result[0]["total"] == 200_000


def test_find_active_prefers_newer_file_when_totals_equal(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: {"/proj/a"})
    now = time.time()
    write_active(tmp_path, "old.jsonl", "/proj/a", 300_000, now - 100)
    p_new = write_active(tmp_path, "new.jsonl", "/proj/a", 300_000, now - 10)
    result = runway.find_active_sessions()
    assert len(result) == 1
    assert result[0]["path"] == str(p_new)


def test_find_active_dedups_by_cwd_keeps_newest_not_fullest(tmp_path, monkeypatch):
    # Die vollste Session zu wählen wäre verlockend, ist aber falsch: die
    # Prozess-Erkennung kennt nur Ordner, keine Dateien. Eine längst beendete,
    # vollere Session würde sonst die laufende verdrängen — und nach /clear
    # 24 h lang einen falschen Wert festhalten.
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: {"/proj/a"})
    now = time.time()
    write_active(tmp_path, "voll-aber-tot.jsonl", "/proj/a", 500_000, now - 3600)
    write_active(tmp_path, "frisch.jsonl", "/proj/a", 20_000, now - 10)
    result = runway.find_active_sessions()
    assert len(result) == 1
    assert result[0]["total"] == 20_000


def test_find_active_excludes_files_older_than_scan_window(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: {"/proj/a"})
    old = time.time() - runway.SCAN_WINDOW_SECONDS - 3600
    write_active(tmp_path, "a.jsonl", "/proj/a", 500_000, old)
    assert runway.find_active_sessions() == []


def test_find_active_sorts_by_pct_desc(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: {"/proj/a", "/proj/b"})
    now = time.time()
    write_active(tmp_path, "a.jsonl", "/proj/a", 800_000, now)   # 80 %
    write_active(tmp_path, "b.jsonl", "/proj/b", 200_000, now)   # 20 %
    result = runway.find_active_sessions()
    assert [s["project"] for s in result] == ["a", "b"]


# --- find_active_sessions: Degraded-Fallback ---

def test_find_active_falls_back_to_mtime_window_on_detection_error(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: None)
    write_active(tmp_path, "a.jsonl", "/proj/x", 500_000, time.time())
    result = runway.find_active_sessions()
    assert len(result) == 1
    assert result[0]["project"] == "x"


def test_find_active_fallback_excludes_files_older_than_ten_minutes(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: None)
    old = time.time() - runway.FALLBACK_WINDOW_SECONDS - 60
    write_active(tmp_path, "a.jsonl", "/proj/x", 500_000, old)
    assert runway.find_active_sessions() == []


def test_find_active_empty_set_is_not_a_fallback(tmp_path, monkeypatch):
    # Kein laufender Prozess ist eine Aussage, kein Fehler — nichts anzeigen.
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: set())
    write_active(tmp_path, "a.jsonl", "/proj/x", 500_000, time.time())
    assert runway.find_active_sessions() == []


def test_find_active_fallback_keeps_newest_per_cwd(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: None)
    now = time.time()
    write_active(tmp_path, "voll.jsonl", "/proj/x", 500_000, now - 60)
    write_active(tmp_path, "frisch.jsonl", "/proj/x", 20_000, now)
    result = runway.find_active_sessions()
    assert len(result) == 1
    assert result[0]["total"] == 20_000


def test_find_active_fallback_logs_warning(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    write_active(tmp_path, "a.jsonl", "/proj/x", 500_000, time.time())

    monkeypatch.setattr(runway, "running_claude_cwds", lambda: None)
    with caplog.at_level(logging.WARNING, logger="runway"):
        runway.find_active_sessions()
    assert [r for r in caplog.records if r.levelno == logging.WARNING]

    caplog.clear()
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: set())
    with caplog.at_level(logging.WARNING, logger="runway"):
        runway.find_active_sessions()
    assert caplog.records == []


# --- running_claude_pids ---

def test_running_claude_pids_matches_comm_exactly(monkeypatch):
    # Exact-Match festzurren: weder startswith noch Substring darf hier greifen.
    out = (
        " 100 claude\n"
        " 101 claude-helper\n"
        " 102 node\n"
        " 103 /Applications/Claude.app/Contents/Helpers/chrome-native-host\n"
    )
    monkeypatch.setattr(runway.subprocess, "check_output", lambda *a, **k: out)
    assert runway.running_claude_pids() == ["100"]


def test_running_claude_pids_uses_absolute_binary_with_timeout(monkeypatch):
    calls = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        return " 100 claude\n"

    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    runway.running_claude_pids()
    args, kwargs = calls[0]
    assert args[0][0] == "/bin/ps"
    assert kwargs["timeout"] == runway.SUBPROCESS_TIMEOUT


def test_running_claude_pids_returns_none_on_missing_ps(monkeypatch):
    def fake(*args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory: '/bin/ps'")

    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    assert runway.running_claude_pids() is None


def test_running_claude_pids_returns_none_on_ps_timeout(monkeypatch):
    def fake(*args, **kwargs):
        raise subprocess.TimeoutExpired([runway.PS_BIN], runway.SUBPROCESS_TIMEOUT)

    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    assert runway.running_claude_pids() is None


def test_running_claude_pids_returns_none_on_ps_failure(monkeypatch):
    def fake(*args, **kwargs):
        raise subprocess.CalledProcessError(1, [runway.PS_BIN])

    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    assert runway.running_claude_pids() is None


def test_running_claude_cwds_uses_absolute_lsof_with_timeout(monkeypatch):
    calls = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        return "n/proj/a\n"

    monkeypatch.setattr(runway, "running_claude_pids", lambda: ["123"])
    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    runway.running_claude_cwds()
    args, kwargs = calls[0]
    assert args[0][0] == "/usr/sbin/lsof"
    assert kwargs["timeout"] == runway.SUBPROCESS_TIMEOUT


def test_running_claude_cwds_returns_none_when_pids_unavailable(monkeypatch):
    monkeypatch.setattr(runway, "running_claude_pids", lambda: None)
    assert runway.running_claude_cwds() is None


def test_running_claude_cwds_returns_none_on_missing_lsof(monkeypatch):
    def fake(*args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory: '/usr/sbin/lsof'")

    monkeypatch.setattr(runway, "running_claude_pids", lambda: ["123"])
    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    assert runway.running_claude_cwds() is None


def test_running_claude_cwds_returns_none_on_lsof_timeout_without_trying_further_pids(
        monkeypatch):
    calls = []

    def fake(*args, **kwargs):
        calls.append(args)
        raise subprocess.TimeoutExpired([runway.LSOF_BIN], runway.SUBPROCESS_TIMEOUT)

    monkeypatch.setattr(runway, "running_claude_pids", lambda: ["123", "456"])
    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    assert runway.running_claude_cwds() is None
    assert len(calls) == 1


def test_running_claude_cwds_skips_pid_on_called_process_error(monkeypatch):
    def fake(cmd, **kwargs):
        if cmd[3] == "123":
            raise subprocess.CalledProcessError(1, cmd)
        return "n/proj/b\n"

    monkeypatch.setattr(runway, "running_claude_pids", lambda: ["123", "456"])
    monkeypatch.setattr(runway.subprocess, "check_output", fake)
    assert runway.running_claude_cwds() == {"/proj/b"}


def test_running_claude_cwds_returns_empty_set_when_no_pids(monkeypatch):
    monkeypatch.setattr(runway, "running_claude_pids", lambda: [])
    assert runway.running_claude_cwds() == set()


# --- Degraded-Modus: keine Benachrichtigungen ---

def test_fallback_window_is_ten_minutes():
    # Nagelt den Wert selbst fest — er ist im Degraded-Modus das Einzige, was
    # "zeig alles aus 24 h ohne cwd-Filter" verhindert.
    assert runway.FALLBACK_WINDOW_SECONDS == 600


def test_find_active_marks_fallback_sessions_as_degraded(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: None)
    write_active(tmp_path, "a.jsonl", "/proj/x", 500_000, time.time())
    assert runway.find_active_sessions()[0]["degraded"] is True


def test_find_active_normal_sessions_are_not_degraded(tmp_path, monkeypatch):
    monkeypatch.setattr(runway, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(runway, "running_claude_cwds", lambda: {"/proj/a"})
    write_active(tmp_path, "a.jsonl", "/proj/a", 500_000, time.time())
    assert not runway.find_active_sessions()[0].get("degraded")


def _notify_stub():
    return types.SimpleNamespace(_thresholds={})


def test_notify_fires_above_red_threshold(monkeypatch):
    calls = []
    monkeypatch.setattr(runway.rumps, "notification",
                        lambda *a, **k: calls.append(a))
    runway.Runway._notify(_notify_stub(),
                          [{"path": "/p", "project": "x", "pct": 95}])
    assert len(calls) == 1


def test_notify_stays_silent_in_degraded_mode(monkeypatch):
    # Im Fallback weiß Runway nicht, welcher Ordner wirklich läuft — und ein
    # flackernder Fallback würde dieselbe Warnung immer wieder feuern.
    calls = []
    monkeypatch.setattr(runway.rumps, "notification",
                        lambda *a, **k: calls.append(a))
    runway.Runway._notify(_notify_stub(),
                          [{"path": "/p", "project": "x", "pct": 95,
                            "degraded": True}])
    assert calls == []
