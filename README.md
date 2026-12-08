# Runway

[![Tests](https://github.com/volkermaxmeyer/runway/actions/workflows/tests.yml/badge.svg)](https://github.com/volkermaxmeyer/runway/actions/workflows/tests.yml)
[![Release](https://img.shields.io/github/v/release/volkermaxmeyer/runway)](https://github.com/volkermaxmeyer/runway/releases)
[![License](https://img.shields.io/github/license/volkermaxmeyer/runway)](LICENSE)

A tiny macOS menubar app that shows how full the context window of every active Claude Code session is — before a session unexpectedly runs out of room.

When you run several Claude Code sessions, you can't see how close any of them is to filling its context window until it starts dropping earlier messages. Runway makes that visible at a glance (● / 🟡 / 🔴 + percent) and warns you per session at 60% and 80%, so you can wrap up or start fresh in time.

![Runway in the menubar](docs/screenshot.png)

## What it looks like

- The menubar shows the **fullest** active session; with several open, it appends the count — e.g. `🟡 72% · 3` (that's the max, not a sum).
- Clicking opens a dropdown with **one line per running session**, including several in the same folder: session name, percent, and the context window it is measured against. That window is there for a reason: when Claude ships a model Runway doesn't know, it falls back to 200K and the percentage comes out too high — `of 200K` where you expected `of 1M` is the only place that shows.
- **Lines that aren't Terminal sessions say where they run:** `· Desktop` for the Claude Desktop app, `· Editor` for the VS Code extension (VS Code, Cursor and Windsurf share it and can't be told apart), `· Script` for `claude -p` and SDK runs, `· other` for anything newer. Terminal stays unmarked.
- **Clicking a session line takes you to it** — the Terminal tab it is already running in, or the session in the Claude Desktop app. Nothing is restarted, no second process on the same log. Sessions Runway can't reach (tmux, iTerm, editors) stay listed and say so when clicked.
- **Claude Desktop keeps sessions running in the background** after you've moved on. They count — in the number, the maximum and the warnings — until you close them in the app or quit it. That is usually the answer to "why does Runway show more sessions than I have open?"
- A session that is running but hasn't produced a turn yet (freshly started, or just after `/clear`) shows as `○ … — empty so far` instead of disappearing.
- Sessions disappear as soon as their `claude` process exits — not on a timer.
- `● --` means no session is open. `● ?` means something is wrong with Runway itself: a session is verifiably running and yet nothing reaches the display. The two used to look identical, which is how a broken process filter once went unnoticed for five days.

## How it works

- Claude Code registers every running process in `~/.claude/sessions/<pid>.json` — with its `sessionId`, working directory, a derived name and where it runs (`entrypoint`). Runway reads that: identity comes from the status file, liveness from the process list, and the session log is asked only how full it is. One source per question.
- Polls every 15s. Liveness is `ps` — the status file is a registration, not a heartbeat: its timestamp only moves on status changes, and Claude Code cleans up dead entries when the *next* session starts, not on a timer.
- Two guards against a stale entry: the process must still be a `claude`, and its start time must match the `procStart` recorded in the status file (a recycled PID would otherwise resurrect a finished session). Both `ps` and Claude Code report that timestamp in `LC_ALL=C TZ=UTC`, so Runway asks in the same format.
- The log file is found by searching `~/.claude/projects/*/<sessionId>.jsonl`, never by rebuilding the path from the working directory: Claude Code encodes folder names over UTF-16 units and Python over code points, so paths containing emoji would silently resolve differently. The single `*` also keeps subagent logs, which live one level deeper, structurally out.
- Only `kind: "interactive"` sessions are shown — background and daemon processes don't belong in the dropdown.
- Context = `input_tokens + cache_creation_input_tokens + cache_read_input_tokens` from the last real assistant turn. Interrupted requests leave a `<synthetic>` placeholder carrying an all-zero usage block; those are ignored, otherwise a full session would read as 0%.
- `/compact` writes no usage block, only a `compact_boundary` system line holding `compactMetadata.postTokens`. That counts as a turn too, so the figure drops immediately instead of waiting for the next request. A real turn after it wins again — `postTokens` doesn't yet include the system prompt, tools and skills the next request rebuilds.
- If `ps` itself fails, Runway shows the registered sessions unchecked, logs a warning to stderr and stays silent — better one stale line than a blank menubar. If `~/.claude/sessions/` is missing entirely, the menubar shows `● --` plus a warning: loud, not silently wrong.
- Context window per model: Opus / Sonnet / Fable / Mythos → 1M, Haiku 5.5 → 1M, older Haiku → 200K, unknown → 200K (conservative).
- **The percentage runs up to the point where Claude Code compacts on its own**, not to the end of the model's window. A fixed `autoCompactWindow` per model in `~/.claude/settings.json` is used as is. On `auto` (or with no setting), Opus 5.5 counts as 400K from Claude Code 2.1.334 on; other models stay at their full window until measured. Not read: project settings and the `CLAUDE_CODE_AUTO_COMPACT_WINDOW` variable.
- Notifications fire once per threshold crossing (60% yellow, 80% red), tracked per session id.
- **Threshold warnings go out through `osascript`, not through the app itself.** macOS will not let Runway post notifications under its own identity: the deprecated API rumps uses delivers into the notification database but nothing is ever shown, the modern one answers `NotificationsNotAllowed`, and the app never appears under System Settings → Notifications, so there is nothing to switch on. Both trace to the ad-hoc signature. Notifications therefore arrive attributed to Script Editor — cosmetically wrong, and **turning off Script Editor's notifications silences these warnings too**. The menubar stays the channel that cannot fail.
- A Desktop line is opened with `claude://code/continue?session=<hostSessionId>`, a link Claude Desktop registers for itself; the id comes from the same status file. The link is not documented. If it is switched off — on Anthropic's side, or by the app when a third-party backend is configured — a click does nothing and Runway can't tell. Desktop sessions with a third-party backend therefore get the label but no jump.
- **Automation permission:** the first click on a Terminal session line makes macOS ask whether Runway may control Terminal. The app is ad-hoc signed, and macOS ties that permission to a checksum of the whole bundle — so **every `make install` invalidates it** and the dialog returns once. That is expected, not a bug.

It reads only the start of each log (to skip subagent logs) and the end (for the latest usage or compact boundary) rather than whole files, so it stays cheap even with large sessions.

## Requirements

macOS. Python 3. Claude Code **2.1.x or newer** — Runway reads `~/.claude/sessions/`, which older versions don't write. That directory is Claude Code's own internal bookkeeping, not a public API; if a future version changes it, Runway shows `● --` and says so in the log rather than showing something wrong. The jump into Claude Desktop likewise relies on an undocumented link; if that changes, only the jump breaks.

There's no prebuilt binary — you build the app bundle from source (below).

## Build & install

```bash
git clone https://github.com/volkermaxmeyer/runway.git
cd runway
python3 -m venv venv
./venv/bin/pip install -r requirements.txt

make install                         # build + deploy to /Applications + restart + smoke test
```

Other targets: `make run` (run directly, no bundle — the menu then shows "dev"), `make test` (requires `./venv/bin/pip install -r requirements-dev.txt`), `make smoke`, `make icon`, `make build`, `make clean`.

Use `make install` rather than building by hand. A running `.app` is a frozen snapshot with no link to the source, so "committed" and "installed" drift apart silently — that happened here for two weeks. The version at the bottom of the dropdown is the check: if it doesn't match `setup.py`, the deploy is missing. Since v1.4.4 `make install` also ends with a smoke test against the real machine: it compares the deployed version with `setup.py` and verifies that Runway actually sees the sessions that are running. It reports without failing the build — the install succeeded either way.

<details>
<summary>What <code>make install</code> does</summary>

```bash
./venv/bin/python setup.py py2app    # build the bundle → dist/Runway.app
pkill -x Runway; ditto dist/Runway.app /Applications/Runway.app
touch /Applications/Runway.app       # required: ditto keeps the old bundle date, so macOS caches the old icon
open /Applications/Runway.app
./venv/bin/python smoke_test.py     # does the deployed app see what's actually running?
```
</details>

Runway is menubar-only (no Dock icon). For autostart, add it as a Login Item (System Settings → General → Login Items).

## Tech

- [`rumps`](https://github.com/jaredks/rumps) for the menubar, [`py2app`](https://py2app.readthedocs.io/) for the bundle, [`pillow`](https://python-pillow.org/) for the icon.
- Single file: `runway.py`.
- Built with [Claude Code](https://claude.com/claude-code) — see `CLAUDE.md` for the project context.

## Version history

- **V1.6.4** (2026-12-08) — fixed Opus 5.5 sessions reading far too empty. Since 2.1.334 Claude Code compacts Opus 5.5 near 400K when the window is set to `auto`, and since 2.1.336 its status line counts against that limit. Runway still measured against 1M: 32% in the menubar where Claude Code said about 80%, and the 60% / 80% warnings could never fire before compaction. The 400K is a constant, because the exact value is not in any file Runway reads. Compaction after a long idle pause happens earlier and is not predicted. Tests 152 → 170
- **V1.6.3** (2026-12-07) — fixed Haiku 5.5 sessions reading five times too full. Runway matched every Haiku to the 200K window of Haiku 4.5, but Haiku 5.5 has 1M, so a session at 160K tokens would have shown 80% and a red warning instead of 16%. Found in a routine check, not from a wrong reading; the 1M figure is what Claude Code itself reports for the model. Older Haiku versions stay at 200K. Tests 151 → 152
- **V1.6.2** (2026-10-21) — fixed sessions flipping to "empty so far" in the middle of work. Runway read only the last 256 KB of a session log, and a single line can be far larger: a screenshot Claude reads in lands as one line of 650 KB, the largest measured was 15 MB, and after `/compact` Claude Code often writes more than 256 KB of attachments before the next turn — 20 of 54 real compacts. Until the next reply there was nothing to read, so a session at 30% looked brand new. Runway now reads further back only when the last 256 KB hold no figure, up to 16 MB, and keeps going until it also knows the model; otherwise a compact line alone would be measured against the 200K fallback window and read five times too high. A first fix that remembered each session's last value was dropped before release: it would have kept showing the pre-compact figure for hours. Replayed against 86 real logs: wrong 213 times before, never after. Tests 147 → 151
- **V1.6.1** (2026-09-22) — the macOS automation prompt ("Runway wants access to control Terminal") explained itself in German, the last user-visible string that missed the switch to English in V1.5.1. The suite reads `runway.py`, not `setup.py`, so it could not notice.
- **V1.6.0** (2026-09-22) — the dropdown says where each session runs, and a click on a Claude Desktop session opens it in the app. Prompted by Runway showing six sessions with four Terminal tabs open: the other two were Desktop sessions, one untouched for a day, which the app keeps alive in the background. Lines now carry `· Desktop`, `· Editor`, `· Script` or `· other`; Terminal stays unmarked. The Desktop jump uses the app's own session link and refuses `last`, which the app accepts and answers with the most recent session — the wrong one, looking like success. Also fixes a false alarm in the smoke test, which reported a parsing bug whenever only Desktop sessions were open. Tests 102 → 147
- **V1.5.1** (2026-09-08) — fixed threshold warnings that never reached the screen. rumps posts through `NSUserNotification`, deprecated since 10.14; on macOS 26 the warnings still land in the notification database — three of them on 7 September, one reading "Kontext bei 60%" — but are never presented, and `com.volkermaxmeyer.runway` is absent from `com.apple.ncprefs`, so it cannot even be enabled. The modern API refuses outright with `UNErrorCodeNotificationsNotAllowed`. Warnings now go out via `osascript`, which has the registered identity Runway lacks. A warning feature that never warns looks exactly like one whose threshold was never crossed — which is why this survived since V1. The warning also names Runway now (the notification carries Script Editor's icon, so without it the source is a guess) and recommends `/compact` rather than `/clear`, which discards the work instead of condensing it. The interface is English throughout from this version on; it used to be German while the docs were not, down to the thousands separators. Menu lines now read `52% of 1M` instead of `52% (520.958 / 1.000.000)`: the absolute count repeated the percentage, while the window is the one figure that exposes a misidentified model. Tests 94 → 102
- **V1.5.0** (2026-09-08) — session lines in the dropdown are clickable: a click brings the Terminal window that session is running in to the front. The mapping runs session → `pid` → `tty` → Terminal tab, and re-checks `procStart` on the way, so a recycled PID cannot pull up a stranger's window. Failures name their cause — "not in a Terminal.app tab" and "automation not permitted" are different problems and get different messages. They are shown as an alert, not a notification: Runway is not registered for notifications with macOS, so that channel would have been silent. Tests 71 → 94
- **V1.4.6** (2026-08-20) — fixed the menubar keeping the pre-`/compact` figure. `/compact` writes no usage block, so the last real turn stayed the newest thing Runway could see and a session freshly compacted from 305K to 10K still read 30%. The `compact_boundary` line it does write carries `postTokens`, which is now read as a turn in its own right. Wrong in the dangerous direction: it warned red on a session that was empty. Tests 67 → 71
- **V1.4.5** (2026-08-06) — `procStart` is now required, not optional. Without that timestamp there is no way to prove a PID still belongs to the session that registered it, so a recycled number could resurrect a finished session; such an entry is no longer displayed. Deliberately asymmetric: the contradiction check from v1.4.4 stays lenient and still counts it, so the case surfaces as `● ?` instead of vanishing silently. Two guards, one per side. Tests 65 → 67
- **V1.4.4** (2026-08-06) — fixed every session disappearing after Claude Code moved to `~/.local/bin`: `ps -o comm=` reports the path a process was started from, and the filter compared that whole string against `claude`. It now compares the file name, so the path can move again without breaking anything. Also adds a contradiction check — if a registered session's process is verifiably alive and nothing reaches the display, the menubar shows `● ?` and the dropdown says why, instead of looking exactly like "no session open". That silence is why this bug went unnoticed for five days. Tests 57 → 65
- **V1.4.3** (2026-08-01) — fixed the menubar showing "no active session" while sessions were running, on the 1st–9th of a month only. `ps` right-pads single-digit days (`Aug  1`) and Claude Code copies that string verbatim into its status file; the parser rebuilt the timestamp with `split()`/`join()`, collapsing the padding, so the liveness check failed for every session. Timestamps are now cut as a fixed-width block behind the PID. No v1.4.2 release — that number went to an interim symptom fix, superseded the same day. Tests 54 → 57
- **V1.4.1** (2026-07-30) — fixed sessions with non-ASCII characters in their path (e.g. emoji) silently dropping out of the dropdown when the app was launched from Finder: GUI processes inherit no locale, so the status files are now read with an explicit UTF-8 encoding
- **V1.4.0** (2026-07-29) — **one line per session instead of one per folder.** Several terminals in the same directory are now listed individually, using the session names Claude Code derives. Runway resolves sessions via `~/.claude/sessions/<pid>.json` instead of inferring them from `lsof` and log timestamps, which removes the folder collapsing, the 24h scan window and a whole class of stale-session display bugs. A running session without a turn yet stays visible as "noch leer". Roughly 3× faster per poll
- **V1.3.1** (2026-07-29) — fixed the menubar reading 0% while sessions were running (interrupted requests leave a zero-usage placeholder that was taken at face value); hardened process detection with absolute binary paths, timeouts and a degraded fallback. No v1.3.0 — that number went to an interim build whose "fullest session wins" rule proved a regression and was reverted
- **V1.2.3** (2026-07-21) — running version now shown in the menu (read from the bundle, so `setup.py` stays the single source); added a `Makefile` (`make install` builds and deploys to `/Applications` in one step) to prevent source/binary drift
- **V1.2.2** (2026-07-06) — fixed a flicker where open sessions briefly vanished if idle for a few seconds; process liveness is now the sole source of truth for "active"
- **V1.2.1** (2026-07-06) — active-session detection now cross-checks running claude processes, fixing stale display after restart
- **V1.2.0** (2026-07-05) — session count in the menubar
- **V1.1.1** (2026-07-05) — custom sneaker icon
- **V1.1** (2026-07-04) — renamed to "Runway"
- **V1** (2026-05-15) — first release as "token-tracker" (AI Makers Club, Week 002)

Releases are git-tagged (`vX.Y.Z`).

## License

MIT — see [LICENSE](LICENSE).
