# Runway — project context

macOS menubar app: shows the context fill level of all active Claude Code sessions (● / 🟡 / 🔴 + percent), warns per session at 60% / 80%. A single-user tool, deliberately kept simple — no over-engineering.

## Structure

- `runway.py` — the whole app (single file, rumps). Deliberately not split into modules: at ~300 lines that would be structure for its own sake.
- `test_runway.py` — pytest regression net over the GUI-free logic (102 tests). The outside world (`SESSIONS_DIR`, `PROJECTS_DIR`, `running_claude_procs`, `subprocess`) is replaced via monkeypatch, so `runway.py` needs no dependency injection. An autouse fixture points **both** read directories at `tmp_path` — without it the suite would silently read the developer's real sessions and pass or fail depending on the machine. Fixtures are synthetic and inline — never commit real session logs, they leak local paths and project names into a public repo.
- `smoke_test.py` — the counterpart to the suite: runs against the **real** machine (`make smoke`, and automatically at the end of `make install`). Asks the three questions the suite structurally cannot: is the version in `/Applications` the one in `setup.py`, does Runway see the sessions that are verifiably running, and does the click path resolve them to real Terminal tabs? Three outcomes — passed, failed, or skipped when no session is open; a skip must never read as a pass.
- `setup.py` — py2app configuration; **the single source of truth for the version number**
- `Makefile` — `make install` / `make test` / `make run` / `make icon`
- `make_icon.py` — generates `icon.icns` from `icon_source.png` (sneaker motif, via pillow)
- Installed at `/Applications/Runway.app`, autostart via Login Item (System Settings → Login Items). An earlier LaunchAgent was removed on 2026-07-05 (it ran in parallel with the Login Item → duplicate menubar icon).

**Language: everything the user or the terminal sees is English, everything explaining the code is German.** Menu entries, notifications, alerts, `log.warning` output, `smoke_test.py` and the `Makefile` are English; comments and docstrings are German and stay that way. Until v1.5.1 the interface was German while the docs were English, down to `520.958` with German thousands separators in an otherwise English project. When adding a string, ask which side of that line it falls on.

## Build & deploy

```bash
make test        # pytest (needs: ./venv/bin/pip install -r requirements-dev.txt)
make smoke       # check the deployed app against the real machine
make run         # dev: run directly, no bundle (menu shows "dev")
make install     # build + deploy to /Applications + restart + smoke, in one step
```

**The suite and the smoke test cover different things, and the difference is the point.** `test_runway.py` redirects the outside world to `tmp_path` — status files, logs and `ps` output are all invented there. That is correct for a regression net, but it means the suite never touches the boundary where every real bug in this project has come from: how `ps` formats its output, where Claude Code is installed, which locale a GUI process inherits. On 6 August, 65 green tests and a blind menubar were true at the same time. `smoke_test.py` asks the same questions against the actual machine, which is why it runs at the end of every `make install`. A failing smoke test does **not** fail the deploy: the install worked, the software just doesn't do what it should — two different statements.

**Commit ≠ deploy.** The installed `.app` is a frozen snapshot with no link to the source; every commit after it creates silent drift and nothing warns you. This repo shipped an old binary for two weeks that way. After a behaviour change: bump the version in `setup.py`, run `make install`, then check the version line at the bottom of the dropdown — if it doesn't match, the deploy is missing.

**The automation permission dies with every deploy.** Since v1.5.0 Runway sends AppleEvents to Terminal, which macOS gates behind a per-app grant. The bundle is ad-hoc signed — `codesign -dvvv` shows `flags=0x2(adhoc)`, no Team ID — so the grant is bound to a checksum of the whole bundle, and `make install` produces a new one every time. Even a bare version bump invalidates it. This was measured, not assumed, and deliberately accepted rather than fixed with a signing certificate: one dialog per deploy is cheaper than a keychain dependency nobody remembers in four months. The cost is a stale entry per build under System Settings → Privacy & Security → Automation. If that ever becomes the annoying part, sign the bundle in the Makefile with a self-signed cert — then the designated requirement carries an identifier instead of a hash, and the grant survives.

**Notifications cannot go out under Runway's own identity.** Fixed in v1.5.1, and worth keeping because the diagnosis cost more than the fix. rumps posts through `NSUserNotification`, deprecated since 10.14. On macOS 26 that call still succeeds and the record lands in `~/Library/Group Containers/group.com.apple.usernoted/db2/db` — three of them on 7 September, one decoding to `body = 'Kontext bei 60%'` — but nothing is ever presented, and `com.volkermaxmeyer.runway` is absent from `com.apple.ncprefs`, so it does not even appear under System Settings → Notifications for the user to enable. The modern API is not a way out: probed under the bundle's real identity, `UNUserNotificationCenter` returns `UNErrorCodeNotificationsNotAllowed`. Same root as the automation grant above — an ad-hoc signature is not an identity macOS will trust. Warnings therefore go out via `osascript`, which carries Script Editor's registered identity; the cost is that disabling Script Editor's notifications silences them, which is why the menubar remains the channel that cannot fail.

**Do not trust `presented` in that database.** It reads 0 for every app, Mail and Script Editor included. An earlier review cited it as evidence that Runway's notifications were suppressed; the column proves nothing, and the real evidence is the missing `ncprefs` entry plus a probe nobody saw.

`build/` and `dist/` are throwaway artifacts (in .gitignore).

CI runs the suite on every push (`.github/workflows/tests.yml`, `pytest -q` on macos-latest). It guards the logic, not the bundle — `make install` stays a local, manual step, and a green badge says nothing about which version is actually deployed.

Changing anything under `.github/workflows/` needs the `workflow` scope on your GitHub token (`gh auth status`); with only `repo`, the API answers with a misleading `404` rather than a permission error.

## Two Claude Code internals this depends on

Both are undocumented and could change in any release. That is accepted deliberately — there is no public API for either — but it is the first thing to check when Runway goes quiet.

- `~/.claude/sessions/<pid>.json` — one file per running process, holding `sessionId`, `cwd`, `kind` and a derived `name`. It is a **registration, not a heartbeat**: `updatedAt` only moves on status changes (measured 83 minutes stale on a live idle session), and dead entries are cleaned up when the *next* session starts, not by a daemon. Never treat file presence as "running"; always cross-check `ps`. Since v1.4.5 `procStart` is **required** for display: without it the PID→session mapping cannot be proven, and showing an unverifiable session is riskier than omitting it. The contradiction check deliberately keeps the looser condition, so an entry dropped this way still surfaces as `● ?` rather than disappearing silently — do not align the two.
- `~/.claude/projects/<encoded-cwd>/<sessionId>.jsonl` — the session log, read for two things: the usage block, and the `compact_boundary` system line `/compact` leaves behind. That line carries no `message` and no usage at all — only `compactMetadata.postTokens` — so a reader that looks for usage alone keeps reporting the pre-compact figure until the next turn happens to run.

Because both can change without warning, the app cross-checks itself: if a registered session's process is verifiably alive (PID present, start time matching) and yet nothing reaches the display, that is a contradiction, not an idle machine. The menubar then shows `● ?` instead of the normal `● --`. Before v1.4.4 both states looked identical, which is exactly how a broken process filter survived five days unnoticed.

Do **not** rebuild the log path from `cwd`. The encoding rule (`[^A-Za-z0-9] → -`) is applied by Claude Code over UTF-16 code units and by Python over code points; a path containing an emoji outside the BMP yields two dashes there and one here. Verified: it matches for 12 of 19 project folders on this machine and silently misses the rest. Search for `<sessionId>.jsonl` instead.

## Maintenance

- **When new Claude models ship:** check/extend `CONTEXT_WINDOWS` in `runway.py`. Unknown models fall back conservatively to 200K (the displayed percent is then too high — noticeable, but harmless).
- The calculation was validated against `/context` on 2026-07-04 (< 1 percentage point deviation).

## Versioning

- V1 was called "token-tracker" (AI Makers Club, Week 002); since V1.1 (2026-07-04) it's "Runway". Releases are git-tagged (`vX.Y.Z`), pushed, **and published as a GitHub Release** — `gh release create vX.Y.Z --title "vX.Y.Z — <what changed>" --notes …`. The tag alone is not the release: the README's release badge reads GitHub Releases, so a pushed tag without one leaves the project looking stuck at the previous version. That happened with v1.5.0 and v1.5.1, both tagged and pushed while the badge still said v1.4.6. Notes follow the shape of the existing ones — what changed, what was missed, what it cost — not a changelog line. Version numbers stay tied to runtime behaviour: tests-only or docs-only changes get **no** bump.

## How this gets built

Runway is written with Claude Code. Two habits did most of the work, and both are worth keeping.

**Test first, and watch the test fail.** Every behaviour change starts with a test that is red for the right reason — the failure message gets read, not assumed. A test written after the code passes immediately, which proves nothing: it can't tell you it would have caught the bug. Two of the rules in `find_active_sessions` exist only because a test failed the way it was supposed to.

**A green suite is not coverage — look at what the fixtures never say.** v1.4.3 walked past 54 passing tests because every fixture happened to use a two-digit day of the month, and the bug existed only for single-digit ones. The suite wasn't thin, it was uniform: it exercised the same shape of input over and over. Anything touching dates, times or locale formatting needs the padded *and* the short case written in on purpose — the example that comes to mind naturally never covers both. Same trap, second edge: rewriting an existing test to use real input instead of a mock makes it a new test, and it needs its own red run. The end-to-end test added here went green immediately after that rewrite; only resetting `runway.py` to `HEAD` proved it would have caught the bug at all.

**Make the failure visible, not merely handled.** Every bug this project has had was silent: a wrong number, an empty menubar, a stale session — never a crash. The v1.4.4 case was the clearest. Runway had a degraded mode built exactly for "detection broke", and it did not fire, because it only triggers when `ps` *fails*. Here `ps` worked perfectly and returned a correct list that the filter no longer matched — from the app's point of view, simply no session was running. Worse, the display for "nothing running" and for "detection broken" was the same `● --`. When you depend on someone else's undocumented behaviour, the interesting question is not "does it work" but "what would it look like if it stopped working" — and if the answer is "exactly like the normal case", that is the bug to fix first.

**Split the roles, and let the reviewer look wider than the task.** For the v1.3.1 work the job ran through three separate agents with clean context: an *architect* who only planned, a *writer* who only implemented that plan under TDD, and a *reviewer* who saw the finished diff without knowing the reasoning behind it.

The payoff wasn't where it was expected. The architect caught a flaw in the plan itself — the proposed `timeout=5` would have made the freeze *worse*, because continuing with the remaining PIDs after a timeout adds up to the entire poll interval. And the reviewer's real find sat outside the assignment: a change made an hour earlier, already deployed, that looked like an improvement and was a regression. Fresh context is what made that visible; the author couldn't see it, having just argued themselves into it.

The reviewer's evidence came from **mutation testing** — deliberately breaking a production line and checking whether a test actually goes red. 21 mutations, 18 caught, one genuine gap closed (a constant that no test pinned down), two provably equivalent. That is the difference between "the tests pass" and "the tests would notice".

**Run the three lenses over a plan, not just over a diff.** For v1.4.0 the same split was applied *before* any code existed: architect, implementer and reviewer each examined the proposed design in parallel, with fresh context. It paid off three times over. The design contradicted itself — "drop `lsof`" and "fall back to today's logic" cannot both be true — and nobody had noticed while writing it. The implementer, asked only "where would you stumble", simulated the design against real data and found that one of three running sessions would vanish. And the reviewer, told to attack the premise rather than confirm it, went and read Claude Code's own binary: that is where the `LC_ALL=C TZ=UTC` requirement came from, along with the fact that stale status files are designed behaviour rather than an anomaly. A naive local-time comparison would have left the menubar permanently empty — a bug that ships silently and is miserable to diagnose.

**Corollary, learned the hard way:** when fixing a bug, fix the cause and nothing else. The 0% bug came entirely from the `<synthetic>` parsing. A neighbouring rule got "improved" in the same pass, and that addition — not the fix — was the only regression of the day.
