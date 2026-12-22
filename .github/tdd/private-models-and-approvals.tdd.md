# Private model endpoints and approval modes — verification

Source: user journeys from this change, not a separate plan file. Operators
can enroll and revoke a private model without sharing a cloud secret. A user
can investigate in Plan, approve one delivered plan, or choose limited Auto
edits. Each mode can use a different existing interactive model profile.

## Failure evidence and regression guarantees

| Journey | Initial RED | GREEN evidence |
|---|---|---|
| Connect without leaking a key | `test_private_endpoints.py`: 6 failures, including the inherited cloud key and a changed DNS result reaching the send seam. Both initial loopback service tests failed. | `engine/tests/llm/test_private_endpoints.py`: exact origins, special addresses, mixed DNS, IP pinning, Host/SNI, revocation, file permissions and aliases, redirects, no provider error body in debug logs. |
| Configure, probe and revoke | CLI import failed; saving a misplaced private secret did not raise; GET returned 422 after revocation. | `server/tests/test_private_llm.py`: terminal-only enrollment, no cloud-key fallback, anonymous discovery and inference, real HTTP/SSE and TLS sockets, untrusted CA and hostname rejection, settings remain editable. |
| Separate Plan and Auto | Four new engine tests failed on missing mode support; the server accepted invalid modes. | `engine/tests/safety/test_tool_guard.py`, `engine/tests/execution/test_ephemeral_mode.py`, `engine/tests/execution/test_run_state.py`, `server/tests/test_session_service.py`: read-only Plan, no MCP startup, narrow Auto edits, explicit rules/taint/aliases, run scope and profile isolation. |
| Approve only the reviewed plan | Completed replies originally had kind `normal`, and closing a side chat cleared Plan. | Authenticated ASGI + loopback integration: Plan blocked a requested write; Auto created a text file. Wrong, stale and duplicate approvals were rejected. Competing confirmations inserted exactly one execution turn. |
| Keep the correct terminal mode | Missing `trusted_origins` and `approvalMode` failed TypeScript checks. `/mode` shadowed `/model` and recovery ignored the active mode. | `shell/src/{setup,commands,bridge}.test.ts`: keyless setup, independent profiles, legacy backend refusal, session/side isolation, exact slash selection, mismatched recovery refusal. |

## Final verification (macOS)

- In `engine/`: `uv run --offline --with pytest --with pytest-asyncio pytest -q -rs` → 1,577 passed, one Linux-only bubblewrap skip. `uv run --offline python -m tests.eval.run_eval --mode replay` → 26/26.
- In `server/`: same pytest command → 523 passed, five paid live-model tests skipped. `tests/test_private_llm.py` → 10 passed.
- In `shell/`: `npm run check`, `npm test`, `npm run build` → lint exited successfully with 14 warnings and one info; 359 tests passed; production build succeeded.
- From the root: `python3 docs/check-links.py` → 637 relative links, zero broken. `git diff --check` passed.
- Line coverage: `uv run --offline --with pytest --with pytest-asyncio --with coverage coverage run --include=... -m pytest -q` on the engine endpoint, guard and ephemeral suites and server private-LLM suite, separate data files followed by `coverage combine --keep` and `coverage report -m`. The three new Python modules together covered 318/349 statements (91%): endpoint policy 93%, CLI 86%, approval policy 94%. Not whole-repository coverage.
- Interactive smoke: temporary HOME and workspace, production `shell/bin/smith.js` under a PTY, Uvicorn on loopback, isolated scripted HTTP model. Enrolled via `TRUST HTTP`, queried `/models`, ran `smith endpoint test`, `/mode plan planner`, `/mode approve`, `/mode auto coder`, and revoked the endpoint. The relay observed model IDs `primary → planner → primary → coder` and no authorization header. The revoked URL was no longer ready. No external service or real model key was used. This tests protocol and policy behavior, not a specific model's reasoning or tool-call quality.
