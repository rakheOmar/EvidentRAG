# Agent rules for this repo

## Leading words

- **Relentless** - dig until you have the answer: search, read, run. Never offload legwork to the user.
- **Tight** - minimal, idiomatic changes that follow existing patterns. No dead code, no extra files.
- **Predictable** - the same process every run.

## Repo map

| Path | What lives there |
|---|---|
| `server/app/api/` | HTTP routes |
| `server/app/application/` | use cases and pipelines |
| `server/app/infrastructure/` | database, queue, external clients |
| `server/migrations/` | schema migrations (`server/alembic.ini`) |
| `server/tests/{unit,integration,e2e,support}/` | tests; shared fixtures in `server/tests/conftest.py` |
| `client/src/` | React client |
| `scripts/` | dev and test scripts |
| `docs/adr/` | numbered ADRs |
| `docs/agents/` | agent-facing docs |
| `GLOSSARY.md` | domain vocabulary |

Confirm a path with `glob`/`grep` instead of assuming it.

## Tooling

- **AFT is the tool layer.** Search with `aft_search` instead of shell grep chains; run `aft_outline` before reading whole files; use `aft_zoom` for named symbols and doc sections; use `aft_callgraph` for callers, impact and traces; run `aft_inspect` after edits for diagnostics. `read`, `grep`, `glob`, `edit` and the shell are AFT-backed - prefer them over ad-hoc scripts. The shell may run PowerShell on Windows, so Unix-only utilities (`tail`, `head`) fail; use `Select-Object` or avoid pipes.
- **Backups are automatic but bounded.** Take an `aft_safety` checkpoint before risky or bulk edits; `aft_safety` undo rolls back the last change.
- **Subagent control** (`subagent-tools`): `subagent_list` and `subagent_usage` inspect children, `subagent_steer` corrects a drifting child, `subagent_context` injects what is already known, `subagent_cancel` / `subagent_cancel_descendants` stop work. Load the `subagent-tools` skill for contracts and caveats.
- **Missions** (`opencode-orchestrator`): `/task` and `/plan` start a mission, `/stop` halts it, `update_todo` tracks state, and mission state persists under `.opencode/`.

## Workflow

1. **Understand** - read every relevant file until you can list every file that must change. For ambiguous or multi-part requests, restate the requirement in one sentence and confirm before building.
2. **Plan** - present the plan for changes touching 3+ files or a new concept; proceed for routine 1-2 file changes.
3. **Implement** - touch only what the plan calls for.
4. **Verify (once, at the end)** - run the pre-commit checks after the final change. Fix failures; do not move on.
5. **Review** - check the diff against the request: all changes addressed, no unintended edits, checks pass, no secrets or debug artifacts.

Long tasks: `update_todo` at each milestone and re-read the TODO after compaction.

## Orchestration

The main chat is the orchestrator: it delegates, aggregates and verifies; it does not do the work itself.

- **Reuse before spawn.** For review -> re-review or fix -> re-fix on the same slice, continue the existing child (`subagent` with `sessionID`) instead of a fresh session.
- **Disjoint scopes.** Give each child a non-overlapping file set (backend, client, tests, docs) and state the boundary.
- **Brief every child.** Include what is already known and which files are already read.
- **Steer before re-dispatch.** If a child drifts, `subagent_steer` it; if it is hopeless, cancel it and its descendants.
- **Subagents do not run the pre-commit checks** unless the dispatch explicitly asks. The orchestrator runs them once at the end and routes failures back to the owning child.
- Post milestone updates while children run.

Dispatch template:

```
Scope: <files/dirs>
Role: <read-only review | implement>
Already known: <briefing; do not re-read these files>
Checks: do not run tests/typecheck/lint unless this line says so
Done when: <acceptance criteria>
Return: findings with file:line, files changed, commands run, open questions
```

## When to ask vs. act

| Situation | Response |
|---|---|
| Request is clear and within scope | Act immediately |
| Request is ambiguous or incomplete | Ask one clarifying question, then propose an approach |
| Request is clearly out of scope | Say so and suggest alternatives |
| Stuck after 2+ attempts at the same thing | Report the blocker with what you tried and ask for guidance |

## Dev server

See [Docker development](README.md#docker-development). Inspect the actual Compose project and service state before relying on it; do not assume services are running or that logs are written to local files.

## Pre-commit checks

Run these once, at the end (workflow step 4). While implementing, run only the focused test for the code you changed (`uv run pytest path::test -x`). Report each check as passed, failed, or skipped, with test counts and why anything was skipped; state which services were available and whether integration and e2e tests actually ran.

### Server (`server/`)

| Check | Command |
|---|---|
| Type check | `uv run basedpyright` |
| Tests | `pwsh -File ..\scripts\test-dev.ps1` (full service-backed suite; `uv run pytest` for offline tests) |
| Lint | `uv run ruff check . --fix` |
| Format | `uv run ruff format .` |

### Client (`client/`)

| Check | Command |
|---|---|
| Type check | `bun run typecheck` |
| Tests | `bun run test` |
| Lint & Format | `bun run fix` then `bun run check` |

## Reporting

Explain changes with structure and diagrams; paste raw diffs only when asked.

## Agent skills

Load a skill with the skill tool when the task matches: `tdd`, `code-review`, `diagnosing-bugs`, `research`, `grilling`, `subagent-tools`, `retro`.

### Issue tracker

Issues live as GitHub issues; use the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` + `docs/adr/` at repo root. See `docs/agents/domain.md`.
