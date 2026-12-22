# openSmith

> A local-first, terminal-native agent workbench.

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![TypeScript](https://img.shields.io/badge/TypeScript-3178C6?style=for-the-badge&logo=typescript&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=for-the-badge&logo=fastapi&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?style=for-the-badge&logo=sqlite&logoColor=white)
![React](https://img.shields.io/badge/React-61DAFB?style=for-the-badge&logo=react&logoColor=black)
![Anthropic](https://img.shields.io/badge/Claude-191919?style=for-the-badge&logo=anthropic&logoColor=white)
![OpenAI](https://img.shields.io/badge/OpenAI-412991?style=for-the-badge&logo=openai&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green?style=for-the-badge)

Smith is a single, always-on agent that runs on your machine. It keeps
conversation context, accumulates memory across sessions, and switches workflows
through skills. One resident agent, one main conversation — no multi-agent
routing layer to reason about (with optional ephemeral read-only `/side` chats
and opt-in isolated sub-agent delegation).

Everything runs locally: the shell, the API server, the execution engine, and
the SQLite database. The only outbound traffic goes to the LLM provider you
configure.

---

## Why One Agent

Multi-agent frameworks spend their complexity budget on orchestration —
delegation, hand-off protocols, shared scratchpads, and the failure modes each of
those introduces. openSmith spends it on the single agent instead:

| Concern | How openSmith handles it |
|---|---|
| Different task types | **Skills** — a task-specific workflow loaded into the prompt, not a separate agent |
| Multi-step work | **Skill chains** — declared pipelines with gates between stages |
| Long-lived context | **Memory** — compiled from evidence, not appended transcripts |
| Dangerous operations | **Tool guard + fact gate + OS sandbox** — non-bypassable boundary, challenge layer, Seatbelt (macOS) / Bubblewrap (Linux), and session taint tracking |
| Correctness of intermediate steps | **Gates** — a stage must produce its contract before the next one runs |

---

## What It Does

- **Interactive terminal** — a single rich Ink shell (`smith`, `smith daemon`, `smith doctor`) with 25 slash commands, mid-turn steering (`/steer`), parallel read-only `/side` chat (`Ctrl+\`, `/promote`), and project history with checkpoint previews
- **Skill-based workflows** — choose an installed skill with `/skill teach TDD 是什么？` or let Smith route an action request. Explicit choices respect the session identity and disabled skills.
- **Skill chains** — requirements research, TDD development, and code review run as gated pipelines with automatic node-level ReAct fallback
- **Real tools & OS sandbox** — 20 built-in tools (eager core schemas + lazy long-tail schemas), sandboxed shell (macOS Seatbelt / Linux `bwrap`) with live stdout/stderr streaming, Git, web search, local credential Vault (`{{vault:NAME}}`), and MCP servers (stdio / streamable HTTP), behind permission levels, session taint tracking, and unified token/wall-clock/USD turn budgets
- **Isolated sub-agent delegation (opt-in)** — ephemeral `explorer`, `reviewer`, and `implementer` sub-agents with optional detached `git worktree` write isolation and live progress streaming
- **Persistent memory** — two budget-capped rendered views (shared `context.md` and project-specific `memory/durable.md`) compiled via changesets, three deterministic guards, LLM review, Dream reclamation, and git snapshots
- **Multi-provider LLM** — OpenAI-compatible and Anthropic (with prompt caching breakpoints & signed thinking block handling), routed by use case (`interactive` / `gate` / `background`)
- **Auditable & regression-tested** — tamper-evident hash chains over audit logs and run traces, diagnostics (`/runs`, `/trace`, `/doctor`), a 26-case deterministic Replay Eval harness, and 4-job GitHub Actions CI

---

## Quick Start

### Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)
- Node.js 22+

### Install

```bash
# Backend
cd server && uv sync

# Terminal shell — build, then link `smith` onto your PATH
cd ../shell && npm ci && npm run build && npm link
```

If an older release left a `smith` from `uv tool install`, remove it first — it
points at the deleted Python CLI and shadows the shell entry point:

```bash
uv tool uninstall agent-smith-server
```

`npm link` symlinks the global `smith` to this working copy rather than copying
it, so `smith` works from any directory and finds `server/` through its own
install path. The trade-off: it breaks if the repository moves, and it picks up
source edits only after `npm run build`. Verify with:

```bash
ls -l "$(which smith)"   # → .../lib/node_modules/smith-shell/bin/smith.js
```

### Configure

Set your LLM provider through environment variables:

```bash
export AGENTSMITH_LLM_PROVIDER=openai          # openai / anthropic
export AGENTSMITH_LLM_API_KEY="sk-..."
export AGENTSMITH_LLM_BASE_URL="https://api.openai.com/v1"
export AGENTSMITH_LLM_MODEL="your-model"
```

Or write `~/.agent-smith/config.yaml`:

```yaml
llm:
  provider: openai
  api_key: sk-...
  base_url: https://api.openai.com/v1
  model: your-model
```

Smith checks the effective interactive model at startup. Environment values are
defaults. Platform YAML, the built-in profile and the runtime profile can
override them in that order. The merged `llm.routes.interactive` overrides the
base fields. `smith doctor` reports the source and missing fields without making
a model call. The settings editor only writes fields you change.

### Private models and approvals

Public relays still require HTTPS and a key. To authorize a **private** backend,
run `smith endpoint add http://127.0.0.1:11434` on the machine running Smith.
Review the prompt before entering `TRUST HTTP`: HTTP exposes prompts and any
key to the network. Prefer HTTPS on a LAN. For an enterprise gateway use
`smith endpoint add https://models.internal:8443 --key --ca-file /absolute/ca.pem`.
`--key` prompts without echo; omit it for anonymous access. Registration replaces
the previous grant. The origin excludes the API path.

Open Smith (or `/reconnect`) and use `/config`: set the protocol, full base URL
(e.g. `http://127.0.0.1:11434/v1` for an OpenAI-compatible server) and model ID.
**Leave the regular API key blank.** Run `smith endpoint test` for one small,
real inference call; `smith endpoint list` shows grants without keys and
`smith endpoint remove <origin>` revokes one. Review the gate and background
routes too if all inference must stay private.

- `/mode plan [profile]`: local read-only investigation; `/mode approve` accepts
  only the latest completed plan and starts execution with the **session model**
  and normal tool approvals. It does not grant Auto privileges.
- `/mode auto [profile]`: permit ordinary new source/text files and targeted
  edits inside the workspace. No blanket approval of commands, network, secrets,
  overwrites, or out-of-workspace actions. Use only in trusted workspaces.
- `/mode default`: restore the session model and ordinary approvals. Configure
  named interactive profiles with `/model add <model-id> <profile>` or YAML.
  Mode choices are independent of provider protocol and never grant endpoint trust.

See the [setup guide](docs/guide/02-快速上手.md) for configuration and limitations.

### Run

```bash
# From any project directory — the backend starts automatically
smith
```

#### Optional local daemon (macOS / Linux)

Plain `smith` reuses a compatible server. With the default address free, it
starts a temporary backend and stops that child on exit. It never registers a
login service. To test this checkout after building, use `./shell/bin/smith.js`
from the repository root in place of a globally installed `smith`.

```bash
smith daemon          # Start or reuse the daemon, then open the same terminal UI
smith daemon start    # Backend only, without the UI
smith daemon status   # Show health, scheduler failure if any, PID and address
smith daemon logs     # Show recent server output
smith daemon restart  # Restart after a code or environment change
smith daemon stop     # Stop the shared daemon until manual start or next enabled login
smith daemon enable   # Opt in to immediate start, login startup and crash recovery
smith daemon disable  # Stop the login service and remove its registration
```

Login startup is **off by default**. Run `smith daemon enable` with the port free
and a built shell and server environment. Stop any manually started daemon
first. This installs a per-user [macOS LaunchAgent](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)
or [Linux systemd user service](https://www.man7.org/linux/man-pages/man5/systemd.service.5.html).
No administrator privileges are needed. The service uses absolute installation
paths and the login manager's environment. Store model settings in your Smith
profile if they are normally available only in the terminal. Enabling unattended
tasks or memory maintenance can incur provider charges.

`stop` pauses the service and keeps its registration. `start` and `restart`
respect the system's login setting. Only `enable` opts in or repairs it.
`status` reports the worker, registration files, login setting and manager
state separately. If the manager is already retrying, use `stop` to pause it.
Use `disable` before moving the installation. If that fails, check `status`
and retry from the original installation and configuration directory.

If a reconnect fails, Smith keeps your draft and pauses requests to the old server.
After checking the service, press Ctrl+R while disconnected or run
`/reconnect`. Review interrupted chats in `/runs`. Nothing is resent
automatically on reconnect.

On lease expiry, the scheduler can retry a reserved job that never entered
execution. It skips a slot that may have produced external effects. A saved
result with `delivery_pending: true` needs only a session write. The next poll
retries that write without calling the model. Make external operations
idempotent and check their outcome before a manual retry. See the
[regression report](docs/analysis/2026-12-18-smith-daemon-regression.md).

If `status` reports `degraded`, plain `smith` can still chat. Task polling and
memory maintenance run independently. For polling, `dispatch_overdue` means no
poll finished for 3 minutes and `retrying` means three consecutive poll errors.
For maintenance, `memory_overdue` means no progress for 35 minutes and
`memory_retrying` means at least three failed batches since the last batch
fully completed. Pending or deferred work preserves the failure count.
A dispatch or reply delivery error counts as a failed poll. Check task
history for individual execution failures.
If the scheduler exited, inspect `smith daemon logs`
and run `smith daemon restart` when it is safe to disconnect clients.

The daemon listens only on `127.0.0.1:8140`. If a temporary shell owns that
port, exit it before starting the daemon. Incompatible servers no longer
trigger a fallback to a second port. Both modes need exclusive ownership of
the same data directory. Stop older versions before upgrading. Unset custom
`SMITH_SERVER_URL` overrides before launching. A newly launched daemon waits
for the CLI to verify its identity and API before initializing the database
or recovering interrupted runs. The scheduler waits until initialization succeeds.
If confirmation fails, the new worker exits. A failed attachment leaves an
existing instance running. Closing the UI after confirmation
leaves the scheduler and memory maintenance running. A streaming chat stays
attached to its terminal. Stopping or restarting disconnects all attached
clients. See [the startup guide](docs/guide/02-快速上手.md).

### Continue a project

The welcome screen shows the most recent task for this checkout. Use `/runs`,
select a task with the arrow keys, then press `1` to compare files, `2` to
resume, or `3` to preview an undo. Press `t` for the trace and `g` for the
global history. Viewing a task does not call the model.

- `/resume` checks the latest task in the open session or, after launch, the
  project. `/resume run <id>` accepts an unambiguous 8–31 character hex prefix
  or the full ID. A later user turn blocks recovery. An interrupted answer
  stays in the conversation until a completed retry saves its replacement.
- `/undo [run-id]` previews file changes. `/undo apply` rechecks the preview
  and skips conflicting files. Review older checkpoints carefully before
  using `/undo legacy`, which also applies entries without write fingerprints.
  Shell commands, Git operations and external actions are outside file undo.

### Context Files

`~/.agent-smith/SMITH.md` is your user-wide instruction file: it applies to every
run. A repository's own `.smith/SMITH.md` holds rules that belong to that project
only. Both are read while a run is assembled, so edits take effect on the next
request without restarting the backend.

Shared preferences live in `~/.agent-smith/agent/context.md`. A checkout's
evidence, durable memory and snapshots live under `~/.agent-smith/agent/projects/<key>/`.
A nested directory shares its Git root. Outside Git, the nearest `.smith/`
directory anchors a project, with the current directory as the fallback.
Existing unassigned memory stays in place. For reviewed single-project data,
see the [migration preview](docs/subsystems/21-记忆系统.md) before starting a
new conversation in that project.

Inside the shell, `/reload` starts a fresh session while keeping the previous one
in history, so the next task begins with the current context.

---

## Architecture

```mermaid
graph LR
    U[User] --> S[Shell · Ink / React]
    S -->|HTTP + SSE| V[Server · FastAPI]
    V --> E[Engine · execution runtime]
    E --> A[Agents · identity / skills / tools]
    E --> C[Common · paths / YAML / SQLite]
    E --> L[LLM provider]
    E --> M[MCP servers]
    L --> R[Execution events]
    M --> R
    R --> V
    V --> S
    S --> O[Response]
```

Dependencies flow one way — `server → engine → common`. The engine never imports
FastAPI, and `agents/` imports nothing from the other layers: it is loaded at
runtime, so its contract is file shape, not Python types.

| Layer | Directory | Responsibility |
|---|---|---|
| Infrastructure | `common/` | Paths, YAML config, SQLite connection, audit hash chain, Vault credential store, sensitive rules SSoT. No business logic. |
| Execution | `engine/` | Agent framework: LLM (Anthropic prompt caching + OpenAI-compatible), ReAct loop (active-turn compaction + read-only batching), pipelines, sub-agents (`worktree` isolation + live progress), memory, skills, tools (eager core schemas + `FileSnapshot` checkpoints), safety (guard/audit/taint/rules), OS sandbox (Seatbelt/`bwrap`/doctor + live streaming), observability. No platform knowledge. |
| Content | `agents/` | Smith's identity seed, pipelines, gates, conditions, sub-agent types, tools, skills, hooks, safety rules. Pure content. |
| Platform | `server/` | FastAPI app: orchestration, session/side-session/checkpoint-rewind/agent/auto-task lifecycle, 51 HTTP/SSE endpoints. |
| Terminal UI | `shell/` | Ink shell (`smith`, `smith daemon`, `smith doctor`). Dual-channel `/side`, `/runs` task recovery, `/undo` preview and confirmation, steering, live progress, approval cards, auto-starts the backend. |

---

## Repository Layout

```
openSmith/
├── .github/workflows/ci.yml    # 4-job GitHub Actions CI (Docs, Engine+Eval, Server, Shell)
├── agents/                     # Content layer — loaded at runtime, never imported
│   ├── conditions/             #   Predicates deciding whether a pipeline node runs
│   ├── gates/                  #   Stage contracts: what a node must produce to advance
│   ├── identities/             #   Identity and route declarations (smith.yaml, coding.yaml)
│   ├── pipelines/              #   Skill-chain definitions
│   ├── safety/                 #   Declarative safety rules (31 dangerous command rules)
│   ├── skills/                 #   Built-in skills, one directory per SKILL.md (16 loadable)
│   ├── smith/                  #   Smith's identity seed: role, style, workflow, hooks
│   ├── subagents/              #   Ephemeral sub-agent type specs (explorer, implementer, reviewer)
│   ├── tools/                  #   20 tool providers (TOOL_META + execute)
│   ├── output_style.md         #   Response style layer injected into the prompt
│   └── README.md
│
├── common/                     # Infrastructure layer — zero business logic
│   ├── config.py               #   Lazy path configuration export
│   ├── database.py             #   SQLite connection management (shared + dedicated)
│   ├── hash_chain.py           #   Tamper-evident audit & trace log hash chain
│   ├── paths.py                #   Single source of truth for the data root (~/.agent-smith)
│   ├── sensitive_rules.py      #   Sensitive path/credential rules SSoT
│   ├── vault.py                #   Local credential store ({{vault:NAME}}) and redactor
│   ├── yaml_utils.py           #   Safe YAML read/write
│   └── pyproject.toml
│
├── engine/                     # Execution layer — the agent framework
│   ├── context/                #   16-layer prompt assembly, fitting, active-turn compaction, DroppedActionLedger
│   ├── execution/              #   Run lifecycle and control flow
│   │   ├── hooks/              #     Pre/Post/Stop tool-lifecycle (timeout-isolated) & extension hooks
│   │   ├── orchestration/      #     Run lifecycle, runtime preparation, agent dispatch, run_state
│   │   ├── pipeline/           #     Pipeline and skill-chain execution with gates & checkpoints
│   │   ├── react/              #     ReAct loop (react_loop.py, react_helpers.py) + read-only tool_batch.py
│   │   ├── routing/            #     Lexical intent routing
│   │   ├── subagent/           #     Ephemeral sub-agent catalog, worktree isolation & progress streaming
│   │   ├── steering.py         #     Mid-turn steering broker and inbox
│   │   └── task_budget.py      #     Unified token / wall-clock / USD turn budgets
│   ├── identity/               #   Identity catalog and route resolution
│   ├── llm/                    #   Provider adapters (Anthropic caching/thinking, OpenAI), config, replay
│   ├── mcp/                    #   MCP client (stdio / streamable HTTP, timeout/cancel) & session pool
│   ├── memory/                 #   Evidence log, changeset compiler, guards, Dream, git snapshots
│   ├── observability/          #   Hash-chained traces, summaries, incidents, diagnosis
│   ├── safety/                 #   ToolGuard, audit_log, FactGate, declarative rules, session taint, approval
│   ├── sandbox/                #   OS isolation (macOS Seatbelt, Linux bwrap), live streaming, preflight, doctor
│   ├── skill/                  #   Skill discovery, loading, and execution
│   ├── tool/                   #   Tool registry (eager core + lazy schemas), ledger, FileSnapshot rewind, truncation
│   ├── tests/                  #   1,578 engine tests + eval/ (26-case deterministic replay eval suite)
│   └── pyproject.toml
│
├── server/                     # Platform layer — FastAPI (51 HTTP/SSE endpoints, 15 services)
│   ├── app/
│   │   ├── infrastructure/     #     Auth token, SQLite schema, repositories, profile seeding
│   │   ├── routers/            #     Thin HTTP/SSE endpoints (agent, config, vault)
│   │   ├── schemas/            #     Request and response models
│   │   ├── services/           #     Orchestration: runtime, sessions, side-chat, rewind, auto-tasks, vault
│   │   ├── utils/              #     5-field cron parser
│   │   └── main.py             #     ASGI entry point
│   ├── docs/
│   ├── tests/                  #   528 server tests
│   └── pyproject.toml
│
├── shell/                      # Terminal UI — Ink / React (25 slash commands)
│   ├── bin/smith.js            #   CLI entry point (smith, smith daemon, smith doctor)
│   ├── src/                    #   Components, transcript rendering, dual-channel store, API bridge, 359 tests
│   ├── scripts/                #   Test runner
│   ├── biome.json              #   Lint and format configuration
│   └── package.json
│
├── docs/                       # Documentation (start at docs/README.md)
│   ├── guide/                  #   01-02: Product positioning & quick start
│   ├── architecture/           #   10-12: System architecture, end-to-end map, glossary
│   ├── subsystems/             #   20-30: Cross-cutting subsystem manuals
│   ├── layers/                 #   40-44: Layer-by-layer code manuals
│   ├── project/                #   50-52: Conventions, roadmap, comparisons
│   ├── archive/                #   Superseded drafts (not current fact)
│   ├── adr/ analysis/ capabilities/ reference/ research/ superpowers/
│   └── check-links.py          #   Relative-link verifier
│
├── .githooks/                  # Repository git hooks
├── AGENTS.md                   # Brief for coding agents working in this repo
├── CLAUDE.md                   # Working brief: architecture, boundaries, verification
└── CONTEXT.md                  # Security & approval glossary
```

---

## Documentation

**Start with [`docs/README.md`](docs/README.md)** — the reading map. Every topic
has exactly one authoritative document, all of it written against the source:

| Where | What |
| --- | --- |
| [`docs/guide/`](docs/guide) | What Smith is, and getting it running |
| [`docs/architecture/`](docs/architecture) | Layers, one request end to end, glossary |
| [`docs/subsystems/`](docs/subsystems) | How each subsystem runs — loop, memory, context, tools & safety, sub-agents, LLM, MCP, observability, routing, skills, sandbox |
| [`docs/layers/`](docs/layers) | What each code layer is responsible for |
| [`docs/project/`](docs/project) | Conventions, roadmap, external comparisons |

Superseded drafts live in [`docs/archive/`](docs/archive) and are **not current
fact** — each carries a banner naming the document that replaced it and why.
Writing and diagram conventions are in
[`docs/00`](docs/00-文档阅读指南与表达规范.md). When documentation and code
disagree, the code wins.

---

## Development

```bash
cd engine && uv run --with pytest --with pytest-asyncio pytest           # Engine tests (1,578)
cd engine && uv run python -m tests.eval.run_eval --mode replay          # Replay eval scorecard (26 cases)
cd server && uv run --with pytest --with pytest-asyncio pytest           # Server tests (528)
cd shell  && npm run check && npm run build && npm test                  # Shell lint, build & tests (359)
python3 docs/check-links.py                                              # Documentation link check
```

Every pull request runs the 4-job GitHub Actions CI matrix in [`.github/workflows/ci.yml`](.github/workflows/ci.yml):
`Docs Links`, `Engine Tests & Replay Eval` (including live Linux `bubblewrap` containment), `Server Tests`, and `Shell Lint, Build & Test`.

Run the backend in the foreground when you need it directly:

```bash
cd server && uv run uvicorn app.main:app --port 8000
```

Note for non-macOS contributors: macOS Seatbelt tests carry `@pytest.mark.skipif(sys.platform != "darwin")` and skip on Linux, while live Linux `bubblewrap` containment tests skip on macOS and run on Ubuntu CI.

---

## Contributing

New capability? Add a **skill**, not an agent. The architecture boundaries in
[`CLAUDE.md`](CLAUDE.md) are enforced by the import graph and by tests — keep
`engine/` free of HTTP concepts, and keep `agents/` importing nothing.

---

## License

MIT
