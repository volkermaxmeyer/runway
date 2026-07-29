# Runway — project context

macOS menubar app: shows the context fill level of all active Claude Code sessions (● / 🟡 / 🔴 + percent), warns per session at 60% / 80%. A single-user tool, deliberately kept simple — no over-engineering.

## Structure

- `runway.py` — the whole app (single file, rumps). Deliberately not split into modules: at ~230 lines that would be structure for its own sake.
- `test_runway.py` — pytest regression net over the GUI-free logic (50 tests). The outside world (`PROJECTS_DIR`, `running_claude_cwds`, `subprocess`) is replaced via monkeypatch, so `runway.py` needs no dependency injection. Fixtures are synthetic and inline — never commit real session logs, they leak local paths and project names into a public repo.
- `setup.py` — py2app configuration; **the single source of truth for the version number**
- `Makefile` — `make install` / `make test` / `make run` / `make icon`
- `make_icon.py` — generates `icon.icns` from `icon_source.png` (sneaker motif, via pillow)
- Installed at `/Applications/Runway.app`, autostart via Login Item (System Settings → Login Items). An earlier LaunchAgent was removed on 2026-07-05 (it ran in parallel with the Login Item → duplicate menubar icon).

## Build & deploy

```bash
make test        # pytest (needs: ./venv/bin/pip install -r requirements-dev.txt)
make run         # dev: run directly, no bundle (menu shows "dev")
make install     # build + deploy to /Applications + restart, in one step
```

**Commit ≠ deploy.** The installed `.app` is a frozen snapshot with no link to the source; every commit after it creates silent drift and nothing warns you. This repo shipped an old binary for two weeks that way. After a behaviour change: bump the version in `setup.py`, run `make install`, then check the version line at the bottom of the dropdown — if it doesn't match, the deploy is missing.

`build/` and `dist/` are throwaway artifacts (in .gitignore).

## Maintenance

- **When new Claude models ship:** check/extend `CONTEXT_WINDOWS` in `runway.py`. Unknown models fall back conservatively to 200K (the displayed percent is then too high — noticeable, but harmless).
- The calculation was validated against `/context` on 2026-07-04 (< 1 percentage point deviation).

## Versioning

- V1 was called "token-tracker" (AI Makers Club, Week 002); since V1.1 (2026-07-04) it's "Runway". Releases are git-tagged (`vX.Y.Z`) and pushed. Version numbers stay tied to runtime behaviour: tests-only or docs-only changes get **no** bump.

## How this gets built

Runway is written with Claude Code. Two habits did most of the work, and both are worth keeping.

**Test first, and watch the test fail.** Every behaviour change starts with a test that is red for the right reason — the failure message gets read, not assumed. A test written after the code passes immediately, which proves nothing: it can't tell you it would have caught the bug. Two of the rules in `find_active_sessions` exist only because a test failed the way it was supposed to.

**Split the roles, and let the reviewer look wider than the task.** For the v1.3.1 work the job ran through three separate agents with clean context: an *architect* who only planned, a *writer* who only implemented that plan under TDD, and a *reviewer* who saw the finished diff without knowing the reasoning behind it.

The payoff wasn't where it was expected. The architect caught a flaw in the plan itself — the proposed `timeout=5` would have made the freeze *worse*, because continuing with the remaining PIDs after a timeout adds up to the entire poll interval. And the reviewer's real find sat outside the assignment: a change made an hour earlier, already deployed, that looked like an improvement and was a regression. Fresh context is what made that visible; the author couldn't see it, having just argued themselves into it.

The reviewer's evidence came from **mutation testing** — deliberately breaking a production line and checking whether a test actually goes red. 21 mutations, 18 caught, one genuine gap closed (a constant that no test pinned down), two provably equivalent. That is the difference between "the tests pass" and "the tests would notice".

**Corollary, learned the hard way:** when fixing a bug, fix the cause and nothing else. The 0% bug came entirely from the `<synthetic>` parsing. A neighbouring rule got "improved" in the same pass, and that addition — not the fix — was the only regression of the day.
