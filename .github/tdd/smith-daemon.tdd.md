# Opt-in Smith daemon: verification

Source: the requested CLI behavior, not a separate plan file. Ordinary `smith`
keeps its temporary backend behavior. `smith daemon` opens the UI with a shared
backend, and explicit management commands work without Ink.

| Guarantee | Check | Result |
|---|---|---|
| Management actions, invalid arguments, startup errors and reconnect never launch a fallback UI/backend | `shell/src/daemon.test.ts` (CLI and unit) | PASS, 5 tests |
| Concurrent start, reuse, restart, graceful shutdown, stale records, foreign listener, log bounds, identity mismatch and readiness races | `server/tests/test_daemon.py` (unit and real Uvicorn integration) | PASS, 32 tests |
| Only the daemon survives closing its launching shell | macOS PTY with temporary HOME; open `shell/bin/smith.js` with and without `daemon`, reach SMITH SETUP, send Tab and SIGHUP | PASS, ordinary mode freed 8140; daemon retained its nonce across a subsequent ordinary shell, restart changed PID, stop freed 8140 |

RED: `tsc -p tsconfig.json` initially failed with TS2307 for `./daemon.js`;
pytest could not import `app.daemon`. A later regression test failed with
`AssertionError: read owner during startup` before readiness was checked first.

## Regression and second adversarial review on 2026-12-18

The [first review](../../docs/analysis/2026-12-18-smith-daemon-review.md)
reproduced stale requests, unwanted service activation, lost or duplicated
scheduled work and maintenance failures. The
[second review](../../docs/analysis/2026-12-18-smith-daemon-regression.md)
maps each case to a fix, observed outcome and remaining verification limits.
The earlier development entries below preserve their original measurements.

| Gate | Current result |
|---|---|
| Engine and replay | 1,513 passed, one Linux bubblewrap skip on macOS. Replay passed 26/26. |
| Server | 489 passed and five opted-out provider tests. Includes 23 real SQLite recovery cases, 61 login-service cases and 20 scheduler cases. |
| Shell and PTY | 354 passed, build succeeded. Biome reported 14 warnings and one informational message. All five terminal checks passed. |
| Failed reconnect | Both stale and wrong-identity probes rejected submission with zero subsequent requests. All five previously missing POST operations are required. |
| Job failure and recovery | One model call after failed reply insertion. Six competing jobs all ran. An active job survived a 901-second clock jump. A second SQLite connection could write immediately after aborted recovery and finalization. |
| User service managers | A disposable macOS launchd job restarted the real backend after a forced exit. A Linux VM ran systemd user units with a simulated worker. Manual starts kept login disabled. Both cleaned up. |
| Memory | A 32-second compile completed. A second pass consumed evidence appended mid-compile. Shutdown while waiting for the file lock completed within one second. |

No persistent login, logout, host reboot, actual long sleep, full Linux
worker or paid model was exercised. Third-party effects still require
idempotency and reconciliation.

## Development acceptance on 2026-12-18

Login startup and crash recovery are opt-in. The earlier passes below record
the development sequence and their test counts at that time.

| Scenario | Verification | Outcome |
|---|---|---|
| Manual CLI lifetimes | `python3 shell/scripts/test-daemon.py` after building the shell and installing server dependencies | Ordinary terminal hangup released 8140. Manual daemon survived hangup, reused the same nonce for both clients, exposed logs, restarted with a new nonce and stopped cleanly. |
| Login registration | `server/tests/test_login_service.py`, `shell/src/daemon.test.ts` | Temporary homes, simulated service managers and real verifier subprocesses covered enable, pause, disable, refusal of changed jobs, rollback even after a second manager error, and invalid, expired or rejected receipts. |
| macOS process recovery | Real launchd, temporary job label and HOME, no persistent registration | The generated plist passed plutil. An isolated copy used a unique label and a clean environment. Killing only that test job caused launchd to create a healthy worker with a new PID and nonce. Graceful FIFO stop left the port free beyond the 15-second throttle. A second cycle exercised enable twice, restart, stop, start, disable, then checked that the test job was unloaded. |
| Scheduled work with no open terminal | `server/tests/test_daemon_scheduling.py` | A launcher exited. A real worker executed due work via SQLite, HTTP and an offline ReplayLLM. A second task ran after restart without repeating the first. |
| Expired task leases | `server/tests/test_auto_task_repo.py` | Recover at startup and on later polls, including disabled and manual tasks. Preserve active leases, later edits and results. Retry an unstarted slot, skip one with an existing run. |
| Shutdown during memory maintenance | `test_runtime_ownership.py` and `test_memory_maintenance.py` | Wait for in-flight writes and current-profile tasks before releasing ownership. Leave interrupted maintenance pending and other profiles untouched. |

Local checks used the server's Python 3.12 environment and offline uv cache.
The separate engine environment lacked installed project dependencies.
From the repository root, run the following with the application dependencies installed.
The shell test suite needs a temporary HOME with a private test auth token.

```bash
(cd server && uv run --offline --no-sync --with pytest --with pytest-asyncio pytest -q --tb=short -rs)
(cd engine && uv run --offline --project ../server --no-sync --with pytest --with pytest-asyncio python -m pytest -q --tb=short -rs)
(cd engine && ../server/.venv/bin/python -m tests.eval.run_eval --mode replay)
(cd shell && npm run check && npm test && npm run build)
python3 shell/scripts/test-daemon.py
python3 docs/check-links.py
```

Server passed 420 tests with 5 paid-provider skips. Engine passed 1,506 with
one Linux bubblewrap skip. Replay passed all 26 cases. Shell passed 348 and
built successfully. Biome reported 14 warnings and one informational result.
No real provider was contacted. The Linux systemd path was checked with
fixtures only. No full logout, login, or host reboot was performed.

## Hardening pass 1

- The second ASGI lifespan previously entered startup and marked two live runs
  interrupted. `tests/test_runtime_ownership.py` now verifies that the loser
  cannot initialize, drain the winner, or erase pending approval; a real exit
  still permits recovery. The stale-shell regression reached the launcher before
  the fix. `src/dev-server.test.ts` now asserts refusal instead.
- The paused test worker previously exited after a failed restart. A real
  SIGSTOP/SIGCONT test now verifies expiry, continued health and a fresh stop.
  Other cases cover renamed owner metadata, bounded writer waits, diagnostics
  during restart, and oversized output. No signal is sent to a saved PID.
- Shell fixtures check the controller path, current owner nonce on reconnect,
  stale/incomplete contracts and successful restart. Real CLI status/logs/stop
  passed on macOS with uv absent from PATH and a missing project asset root.

Validation: from `server`, `uv run --offline --no-sync --with pytest --with pytest-asyncio pytest -q --tb=short`
reported 342 passed, 5 skipped. The first full run exposed non-closeable mock
clients leaking from `test_config_loader.py`; that fixture now uses its own manager.
From `shell`, `npm run check`, `npm run build` and `npm test` passed (343 tests;
temporary HOME and auth token; existing lint warnings). `node --test --experimental-test-coverage --test-coverage-include='**/dist/daemon.js' dist/daemon.test.js`
reported 100% lines. Standard-library `trace.Trace` on `tests/test_daemon.py`
and `tests/test_runtime_ownership.py` (17 passed) measured 189/225 lines for
`app/daemon.py`, 22/22 for `runtime_ownership.py`, and 60/69 for `daemon_log.py`.
No model calls, login registration, or live Linux validation. A permanently
unresponsive worker is not force-killed; a timeout does not mean it stopped.

## Hardening pass 2: displaced state and diagnostic failures

- RED: moving the control directory or swapping the owner during stop produced
  `DID NOT RAISE RuntimeError`. A malformed control path caused a launch failure
  with an empty log. One write error also ended all subsequent log writes.
- GREEN: `tests/test_daemon.py` checks a live lease outside the replaceable
  directory, shutdown identity changes, concurrent launches in independent
  interpreters, startup error capture, rate-limited log recovery and descriptor
  cleanup. `pytest -q tests/test_daemon.py tests/test_runtime_ownership.py`:
  23 passed. The three real-process cases selected by `-k 'separate_launcher
  or moved_control or timed_out_restart'` passed on three consecutive runs.
- Full server check: `uv run --offline --no-sync --with pytest --with pytest-asyncio pytest -q --tb=short`
  returned 348 passed and 5 opt-in skips (353 collected). From `shell`,
  `node --test dist/daemon.test.js dist/dev-server.test.js` returned 10 passed.
  The parent data directory and its independent lease must remain intact.

## Hardening pass 3: launch confirmation and crash recovery

- RED: a launcher exiting immediately after health left the provisional worker
  alive. The scheduler ran before confirmation, and a normal client accepted a
  `starting` backend. Tests failed on all three paths before the fixes.
- GREEN: `tests/test_daemon.py` and `tests/test_runtime_ownership.py` now cover
  abrupt launcher loss, rejection, timeout, no premature scheduling, 503 for
  authenticated application requests while starting, and selective recovery
  after the test's own child is killed. Startup preparation still initializes the
  database and reconciles interrupted runs before this handshake.
- macOS, isolated HOME: real Node/uv start, reuse, restart and stop succeeded.
  Omitting one operation from the client's observed OpenAPI response rejected
  the new worker and freed its port; repeating against a confirmed service left
  its PID and health unchanged.
- `uv run --offline --no-sync --with pytest --with pytest-asyncio pytest -q --tb=short`
  in `server` returned 353 passed, 5 opt-in skips. The two targeted files passed
  28 tests under stdlib `trace` (daemon 245/290, runtime ownership 21/21, log
  77/81 lines). In `shell`, `npm run check` (existing warnings), `npm run build`
  and `npm test` with a temporary HOME passed, 344 tests. Node's coverage run on
  `dist/daemon.test.js dist/dev-server.test.js` passed 11 tests, 100% lines for
  `dist/daemon.js`.

## Hardening pass 4: defer profile writes until confirmation

- RED: a rejected startup changed `running` to `cancelled` and modified an
  existing SQLite database. The regression cases in `test_runtime_ownership.py`
  check the run and pending approval files byte-for-byte and validate that a
  fresh profile gets neither a database nor an auth token before confirmation.
- GREEN: preparation now follows consent, and success follows initialization.
  A corrupted test database produced exit code 1 and released the listener;
  a subsequent launch succeeded after isolating the damaged file. A stop that
  times out waiting for the launch lock does not enqueue a delayed shutdown.
- `cd server && uv run --offline --no-sync --with pytest --with pytest-asyncio pytest -q --tb=short`:
  357 passed, 5 skipped, including 25 daemon and 7 ownership tests. In `shell`,
  `node --test dist/daemon.test.js dist/dev-server.test.js`: 11 passed. The real
  macOS CLI with a temporary HOME rejected an incomplete API contract without
  creating a token or SQLite file. This supersedes pass 3's startup timing.

## Hardening pass 5: controller loss and cancellation during setup

- RED: `tests/test_runtime_ownership.py` reproduced three failures: the worker
  ignored control socket EOF during slow activation, a failed scheduler let the
  runtime lease go before backfill cleanup, and an interrupted `to_thread` copy
  outlived that lease.
- GREEN: `pytest -q tests/test_runtime_ownership.py -k 'peer_loss or scheduler_error or cancelled_setup'`
  passed 4 tests, including repeated cancellation of both primary connection
  setup and dedicated backfill setup. The tests use an isolated profile, a
  socket pair and explicit synchronization. Cancellation waits for in-flight
  directory writes rather than rolling back any completed initialization.
- `cd server && uv run --offline --no-sync --with pytest --with pytest-asyncio pytest -q --tb=short`:
  361 passed and 5 opt-in skips (36 files, 366 collected; 25 daemon and 11
  ownership cases). `cd shell && node --test dist/daemon.test.js dist/dev-server.test.js`:
  11 passed. No live provider or login service was used.

## Hardening pass 6: repeated cancellation and late consent

- RED: all six new cases failed. Repeated cancellation interrupted activation,
  backfill, background run cleanup or database close. A delayed readable input
  and an overdue activation could each be accepted after their deadlines.
- GREEN: the same six passed with `pytest -q tests/test_runtime_ownership.py tests/test_daemon.py -k 'repeated_exit or expiring_during_select or commit_past_the_deadline'`.
  The cancellation tests hold real directory locks during teardown; the deadline
  tests advance a controlled clock, not the host clock. They exercise cooperative
  cancellation rather than a forced process kill.
- In `server`, `uv run --offline --no-sync --with pytest --with pytest-asyncio pytest -q --tb=short`:
  367 passed, 5 opt-in skips (372 collected, including 27 daemon and 15 ownership
  tests). In `shell`, `node --test dist/daemon.test.js dist/dev-server.test.js`:
  11 passed. A real macOS CLI run with a temporary HOME reused the first worker,
  restarted with a new PID, then stopped and released the listener.

## Hardening pass 7: scheduler liveness

- RED: scheduler failure, unexpected return and cancellation all left health at
  `ok`. The controller could not distinguish a scheduler outage, and bare chat
  had no warning. The negative controls cover a failed tick and orderly shutdown.
- GREEN: the 51 cases in `tests/test_scheduler.py`, `tests/test_daemon.py`,
  `tests/test_runtime_ownership.py` and `tests/test_health_nonce.py` passed.
  `uv run --offline --no-sync --with pytest --with pytest-asyncio pytest -q --tb=short`
  in `server` returned 372 passed and 5 opt-in skips. In `shell`, `npm run check`
  (existing warnings), `npm run build` and `npm test` passed, 345 tests.
- In a temporary macOS HOME the test worker failed its scheduler after startup.
  Health reported `degraded` and `failed`, status named the scheduler, start
  returned 1 without replacing the worker, ordinary connection returned a warning,
  and stop released the port. Task liveness does not detect stalled ticks.

## Hardening pass 8: progress and slow maintenance

- RED: a held maintenance batch blocked the second poll. Health missed delayed
  dispatch and repeated poll exceptions; the CLI treated a slow scheduler as
  stopped. Cancelling a batch during `services.close()` also released the
  runtime lease before cleanup completed.
- GREEN: tests use a controlled monotonic clock, two synthetic projects and
  explicit barriers. They verify a single active batch, continuing polls,
  recovery on an empty successful poll, per-project progress and both shutdown
  timings. A test that initially still saw degradation on entry to cleanup now
  observes a separate cleanup checkpoint; cleanup itself remains monitored.
- From `server`, `uv run --offline --no-sync --with pytest --with pytest-asyncio pytest -q --tb=short`
  reported 381 passed and 5 opt-in skips (386 collected, 36 files). From `shell`,
  `npm run check` (existing warnings), `npm run build` and `npm test` with a
  temporary HOME passed, 346 tests. No real provider calls or system clock
  changes were required.

## Hardening pass 9: one Dream per completed trigger

- An idle pass holds the project maintenance lock during compilation. A new
  turn reaches the Dream threshold and queues a second worker. When the idle
  pass finishes Dream successfully, that worker must recheck pending work.
- RED: `test_queued_dream_rechecks_pending_after_idle_compile[completed]`
  observed two calls instead of one. GREEN: both cases passed, including the
  retry after an incomplete first attempt. The test uses real locks, markers
  and turn counters with controlled compilation and Dream implementations.
- From `engine`, `uv run --offline --project ../server --no-sync --with pytest --with pytest-asyncio python -m pytest -q --tb=short -rs`
  passed 1,515 tests; one Linux bubblewrap test skipped on macOS. Offline
  replay passed 26/26. The server scheduler, runtime ownership, continuity
  and daemon scheduling suites passed 73 tests. No login settings changed.

## Hardening pass 10: clock rollback and invalid retry markers

- RED: 5 of 8 new engine cases failed. Both compile and Dream stayed deferred
  after a simulated one-day rollback, as did compile with a future timestamp,
  positive infinity or an overflowing exponent.
- GREEN: only ages in `[0, 600)` seconds defer work. A fresh failure re-arms
  the cooldown. A scheduler case verified that an unaffected project stays
  deferred and its warning remains until recovery. The tests used a local
  clock double and temporary files, without changing the host clock.
- Full offline pytest runs using the server project environment: engine 1,523
  passed, one Linux bubblewrap skip; server 490 passed, five opt-in provider
  skips. Offline replay passed 26/26. The shell was unchanged.

## Hardening pass 11: isolate project scan faults

- RED: a directory or marker inspection error prevented a healthy peer from
  running, an invalid index cleared prior failures, and numeric reads of two
  FIFOs exceeded the five-second test deadline. Linked markers were accepted.
- GREEN: five engine cases cover pending, counter and retry metadata. Eight
  scheduler cases cover discovery, initial and final scans, absent or invalid
  indexes, and multiple project errors counted once. All 29 scheduler tests
  passed. Only temporary profiles and isolated child processes were used.
- Offline full suites: engine 1,528 passed, one Linux bubblewrap skip; server
  498 passed, five opt-in provider skips. Replay passed 26/26. The shell was
  unchanged.

## Hardening pass 12: queued memory directory identity

- RED: stale paths reached the maintenance hook after discovery. Replacing a
  directory during an eligibility check could also return a false clean scan.
  Four lock-wait cases did not reject changed directories or metadata.
- GREEN: 14 new scheduler cases exercise moves, replacement, links, completion,
  cooldown, eligibility changes, handoff and bounded cleanup. A two-slot window
  processed five projects in order and released its handles on cancellation.
  Four engine cases use a contended POSIX file lock in a temporary directory.
- Full offline suites: engine 1,532 passed, one Linux bubblewrap skip; server
  512 passed, five opt-in provider skips. Scheduler 43 passed; replay 26/26.
  These cases cover queuing and lock acquisition, not changes during an
  already-running write. The shell was unchanged.
