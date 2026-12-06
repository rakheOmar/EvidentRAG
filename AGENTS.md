# Agent rules for this repo

## Leading words

- **Relentless** — dig until you have the answer. Search the codebase, read the files,
  run the commands. Never offload legwork to the user.
- **Tight** — every change is minimal, idiomatic, and follows existing patterns.
  No dead code, no commented-out code, no renamed-but-unused variables, no extra files.
- **Predictable** — the same process every run. No skipping steps.

## Workflow

### 1. Understand
Read every file relevant to the request until the problem or intent is clear enough
to plan. A clear understanding is one where you can list every file that needs to
change before you start.

### 2. Plan
For any change touching 3+ files or introducing a new concept, present the plan
to the user before coding. For trivial changes (1-2 files, routine pattern), proceed.

### 3. Implement
Write the code. Stay tight — touch only what the plan calls for. Follow the repo's
conventions: existing libraries, same typing style, same import style.

### 4. Verify
Run every pre-commit check (see below). Every one must pass. If a check fails,
fix the issue — do not move on, do not ask the user.

### 5. Review
Review your diff against the completion criteria before reporting done:
- All requested changes addressed
- No unintended changes (stale imports, extra whitespace, etc.)
- All pre-commit checks pass
- No secrets or debug artifacts committed

## When to ask vs. act

| Situation | Response |
|---|---|
| Request is clear and within scope | Act immediately |
| Request is ambiguous or incomplete | Ask one clarifying question, then propose an approach |
| Request is clearly out of scope | Say so and suggest alternatives |
| You get stuck (2+ failed attempts at the same thing) | Report the blocker with what you tried and ask for guidance |

## Dev server

See [Docker development](README.md#docker-development) for the current stack.
Inspect the actual Compose project and service state before relying on it; do not
assume services are running or logs are written to local files.

## Pre-commit checks

Run these before considering work complete (step 4 above).
Report each check as passed, failed, or skipped, including test counts and reasons
for skips and failures. State which services were available and whether integration
and e2e tests actually ran or were skipped; do not imply full coverage from a
passing test command alone.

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

## Agent skills

### Issue tracker

Issues live as GitHub issues; use the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` + `docs/adr/` at repo root. See `docs/agents/domain.md`.
