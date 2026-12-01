<div align="center">
  <img src="https://github.com/user-attachments/assets/257ef2be-c81a-416b-94ff-e9af7913a3ad" alt="EvidentRAG" width="600" />
</div>

# EvidentRAG

Adaptive Retrieval-Augmented Generation engine that answers with **sentence-level
citation traces** back to the evidence it used. EvidentRAG picks a retrieval
strategy per query, blends dense and lexical search, reranks with a
cross-encoder, and remembers which evidence actually helped (and which didn't)
across conversations.


## Features

- **Adaptive retrieval (ARAG).** A router classifies each query into one of five
  strategies and runs the matching pipeline, instead of hitting one fixed RAG
  flow.
- **Evidence Retrieval Memory (ERM).** A persistent store of evidence with
  weights that boost useful evidence and penalize misleading evidence, so answers
  get sharper the more the system is used.
- **Citation traces.** Every sentence in an answer is linked to the specific
  evidence chunk it came from — not just a list of sources at the end.
- **Hybrid retrieval + reranking.** Dense embeddings fused with BM25 via
  Reciprocal Rank Fusion, then reranked with a cross-encoder for the final top-k.
- **Multimodal ingestion.** PDF text plus image anchors embedded with Gemini
  Embedding 2, so figures and tables enter the same knowledge base as prose.
- **Streaming answers.** Progress and the final answer stream over Server-Sent
  Events, so the UI updates as retrieval and generation happen.


## Architecture

```mermaid
flowchart LR
    classDef client fill:#6366f1,stroke:#4338ca,color:#fff,stroke-width:2px
    classDef api fill:#7c3aed,stroke:#5b21b6,color:#fff,stroke-width:2px
    classDef pipeline fill:#8b5cf6,stroke:#6d28d9,color:#fff,stroke-width:2px
    classDef ingest fill:#6b7280,stroke:#4b5563,color:#fff,stroke-width:2px
    classDef pg fill:#0d9488,stroke:#0f766e,color:#fff,stroke-width:2px
    classDef qd fill:#0891b2,stroke:#0e7490,color:#fff,stroke-width:2px
    classDef rd fill:#d97706,stroke:#b45309,color:#fff,stroke-width:2px

    C["Client (Vite + assistant-ui)"]:::client

    subgraph API["API Server"]
        EP["REST / SSE Streaming"]:::api
        OT["OpenTelemetry"]:::api
    end

    subgraph Worker["Worker (ARQ)"]
        direction LR
        AR["ARAG Router"]:::pipeline --> QW["Query Rewriter"]:::pipeline --> HR["Hybrid Retrieval"]:::pipeline --> RK["RRF + Rerank"]:::pipeline --> ER["ERM"]:::pipeline
        IN["Ingestion Pipeline (PDF + image → chunks)"]:::ingest
    end

    subgraph Stores["Data Stores"]
        PG[("Postgres (pgvector)")]:::pg
        QD[("Qdrant (vector + BM25)")]:::qd
        RD[("Redis (queue, cache, pub/sub)")]:::rd
    end

    C -->|"HTTP / SSE"| API
    API -.->|"enqueue"| RD
    RD -.->|"dequeue"| Worker
    RD -.->|"SSE events"| API
    Worker --- PG
    Worker --- QD
    Worker --- RD
```

A request hits the FastAPI API, which enqueues the work on Redis. The ARQ worker
runs ingestion and query pipelines against Postgres (documents, knowledge bases,
evidence, pgvector) and Qdrant (dense + BM25 indexes), then streams results back
over SSE.


## Tech stack

| Layer     | Choices |
|-----------|---------|
| Backend   | FastAPI, SQLAlchemy (async), ARQ, Qdrant client, Redis, httpx — Python 3.13, managed with uv 0.11.2 |
| Frontend  | React 19 + Vite (via `vp`), assistant-ui, Tailwind, ultracite — Node 22, Bun 1.4.4 |
| Storage   | PostgreSQL (pgvector), Qdrant, Redis |
| Infra     | Multi-stage `Dockerfile` (client build → server image) + `server/Dockerfile` for the worker; `docker-compose.yml` wires Postgres/Qdrant/Redis/backend/worker |

The embedding client supplies an HTTPX transport so OpenTelemetry can trace
outbound Google GenAI requests even though GenAI 3 defaults to `httpx2`.


## Docker deployment

**Existing Qdrant data?** Follow the [volume upgrade instructions](#upgrading-an-existing-qdrant-volume)
before starting the stack.

```bash
# 1. Create the compose env file from the template
cp .env.example .env.docker

# 2. Edit .env.docker and fill in at least your LLM / embedding credentials
#    (see "Configuration" below)

# 3. Build and start the stack
docker compose --env-file .env.docker up --build
```

- API:       http://localhost:8000
- Worker:    runs as the `worker` compose service
- Client:    http://localhost:8000 (built client served by the backend)

Compose uses `.env.docker` for application settings and, with `--env-file`,
for Postgres credential interpolation. For services on the host, replace
`localhost` in container-side endpoint settings with `host.docker.internal`.

### Seed demo data (optional)

To populate a knowledge base with the bundled samples, run the seeding script
from the backend container:

```bash
docker compose exec backend python -m app.seed.seed_demo_data
```


### Upgrading an existing Qdrant volume

Do not start the new Compose image directly against a volume from Qdrant 1.18.
Back up the data and verify the backup first. Follow the
[Qdrant upgrade guide](https://qdrant.tech/documentation/upgrades/): upgrade the
server one minor version at a time, using the latest patch of each intermediate
minor (1.18 → 1.19 → 1.20), and verify it is healthy at each step before
proceeding. Upgrade clients after the server. Review the 1.20 internal
authentication changes for your deployment. Preserve the backup until the
migration is verified; do not delete or recreate the volume to upgrade.

For the single-node Compose deployment, the following Bash example upgrades an
existing 1.18.2 volume. Run it from the project directory, with enough free disk
space for a backup. If the current version is older than 1.18, follow the
upstream guide through every earlier minor first. For clusters, custom security
settings, or remote Docker hosts, use the upstream procedure instead.

Run each block separately and **stop on any failed command**. Do not paste the
entire procedure into a shell: the manual checkpoints protect the data. The
backup contains potentially sensitive evidence; use a private local directory
outside the repository on an encrypted filesystem, restrict access and retain
an independent protected copy.

Use the same shell, Compose project, environment and Docker context throughout.
This example requires Python 3 and the unmodified Compose volume configuration.
Choose an existing private backup parent outside the repository; the commands
create a unique directory and never overwrite an earlier archive.

```bash
BACKUP_PARENT='<absolute-private-directory-outside-repository>'
test -d "$BACKUP_PARENT" || exit 1
BACKUP_PARENT="$(cd "$BACKUP_PARENT" && pwd -P)"
REPO="$(git rev-parse --show-toplevel)"
case "$BACKUP_PARENT/" in "$REPO/"*) echo "Backup must be outside the repository" >&2; exit 1;; esac
umask 077
BACKUP_DIR="$(mktemp -d "$BACKUP_PARENT/qdrant-backup.XXXXXXXX")" || exit 1

# Stop all writers before taking a consistent backup. Never use `down -v`.
docker compose stop backend worker qdrant || exit 1
QDRANT_CONTAINER="$(docker compose ps -aq qdrant)" || exit 1
test -n "$QDRANT_CONTAINER" || { echo "No existing Qdrant container" >&2; exit 1; }
test "$(docker inspect -f '{{.State.Running}}' "$QDRANT_CONTAINER")" = false || exit 1
QDRANT_VOLUME="$(docker inspect -f '{{range .Mounts}}{{if and (eq .Destination "/qdrant/storage") (eq .Type "volume")}}{{.Name}}{{end}}{{end}}' "$QDRANT_CONTAINER")" || exit 1
test -n "$QDRANT_VOLUME" || { echo "No named Qdrant storage volume" >&2; exit 1; }
docker volume inspect "$QDRANT_VOLUME" >/dev/null || exit 1

# Ensure Compose will use the exact volume mounted by the existing container.
check_qdrant_volume() {
  docker volume inspect "$QDRANT_VOLUME" >/dev/null || return 1
  docker compose config --format json | python3 -c '
import json, sys
c = json.load(sys.stdin)
mounts = [v for v in c["services"]["qdrant"]["volumes"] if v["target"] == "/qdrant/storage"]
assert len(mounts) == 1 and mounts[0]["type"] == "volume"
assert c["volumes"][mounts[0]["source"]]["name"] == sys.argv[1]
' "$QDRANT_VOLUME"
}
check_qdrant_volume || { echo "Compose volume does not match existing storage" >&2; exit 1; }
printf 'Backing up existing volume: %s\n' "$QDRANT_VOLUME"
```

**Checkpoint:** Confirm the printed volume is the intended data, and that all
writers and Qdrant are stopped. Do not proceed if the project or mount is wrong.

```bash
check_qdrant_volume || exit 1
docker run --rm --mount "type=volume,src=$QDRANT_VOLUME,dst=/data,readonly" \
  --mount "type=bind,src=$BACKUP_DIR,dst=/backup" alpine \
  sh -c 'umask 077; tar czf /backup/storage.tar.gz -C /data .' || exit 1
tar tzf "$BACKUP_DIR/storage.tar.gz" > /dev/null || exit 1
printf 'Backup: %s\n' "$BACKUP_DIR/storage.tar.gz"
```

**Checkpoint:** Restore and validate the archive in a separate disposable
volume using Qdrant 1.18.2 before proceeding; an archive listing alone does not
prove recoverability. Confirm expected collections and representative point
contents, and retain an independent protected copy.

For example, restore into a newly created volume, never the original volume:

```bash
RESTORE_NAME="qdrant-restore-$(basename "$BACKUP_DIR")"
if docker volume inspect "$RESTORE_NAME" >/dev/null 2>&1; then
  echo "Restore volume already exists; stop and choose a new name" >&2
  exit 1
fi
docker volume create "$RESTORE_NAME" || exit 1
docker run --rm --mount "type=volume,src=$RESTORE_NAME,dst=/data" \
  --mount "type=bind,src=$BACKUP_DIR,dst=/backup,readonly" alpine \
  tar xzf /backup/storage.tar.gz -C /data || exit 1
docker run -d --rm --name "$RESTORE_NAME" -p 127.0.0.1::6333 \
  --mount "type=volume,src=$RESTORE_NAME,dst=/qdrant/storage" \
  qdrant/qdrant:v1.18.2 || exit 1
docker port "$RESTORE_NAME" 6333
```

Use the printed localhost port to inspect `/readyz`, `/collections`, and
representative point payloads and vectors. Only after confirming this is the
disposable restore container and volume, clean them up:

```bash
docker stop "$RESTORE_NAME"
docker volume rm "$RESTORE_NAME"
```

**Checkpoint:** Proceed only after the restored data has been verified.

```bash
# Temporarily override only the Qdrant image for the intermediate minor.
cat > "$BACKUP_DIR/qdrant-upgrade.override.yml" <<'EOF'
services:
  qdrant:
    image: qdrant/qdrant:v1.19.2
EOF
check_qdrant_volume || exit 1
docker compose -f docker-compose.yml -f "$BACKUP_DIR/qdrant-upgrade.override.yml" up -d qdrant
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/qdrant/storage"}}{{.Name}}{{end}}{{end}}' "$(docker compose ps -aq qdrant)")" = "$QDRANT_VOLUME" || exit 1
curl --fail http://localhost:6333/readyz
curl --fail http://localhost:6333/collections
```

**Checkpoint:** Verify expected collections and representative points on 1.19.2.
Stop and investigate failures before running the next block.

```bash
docker compose -f docker-compose.yml -f "$BACKUP_DIR/qdrant-upgrade.override.yml" stop qdrant
check_qdrant_volume || exit 1
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/qdrant/storage"}}{{.Name}}{{end}}{{end}}' "$(docker compose ps -aq qdrant)")" = "$QDRANT_VOLUME" || exit 1
docker compose up -d qdrant
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/qdrant/storage"}}{{.Name}}{{end}}{{end}}' "$(docker compose ps -aq qdrant)")" = "$QDRANT_VOLUME" || exit 1
curl --fail http://localhost:6333/readyz
curl --fail http://localhost:6333/collections
```

**Checkpoint:** Verify collections and representative points on 1.20.3 before
restarting clients.

```bash
docker compose up -d --build backend worker
```

Wait for readiness if a check initially fails; stop and investigate any failed
check rather than continuing. Restoring a backup is a separate recovery operation: stop
Qdrant and restore to a separate volume using the matching original server
version, not over the migrated volume.

## Local development

The primary Windows workflow runs the API, worker, and Vite locally, with
Postgres, Qdrant, and Redis in Docker. Install Docker Desktop, Python 3.13 + uv,
Node 22 + Bun, and PowerShell 7 (`pwsh`).

From the repository root, prepare credentials and dependencies once:

```powershell
Copy-Item .env.example .env.local
# Edit .env.local with your model endpoints and credentials.
Push-Location server
uv sync --frozen
Pop-Location
Push-Location client
bun install --frozen-lockfile
Pop-Location
```

Start everything with one command:

```powershell
pwsh -NoProfile -File ./dev.ps1
```

Open http://127.0.0.1:5173; Vite proxies API requests to
http://127.0.0.1:8000. API and frontend source changes reload automatically;
restart the command after worker code changes. Both backend processes use the
same `DOCUMENT_STORAGE_PATH`, relative to `server/` unless absolute. Ctrl+C
requests local process shutdown but deliberately leaves Docker infrastructure and
its named volumes intact. Local processes run in a Windows job: after a short
grace period, remaining descendants are terminated even if a wrapper exits first.
Each launch writes a new `logs/session-*/` directory (including separate
`*.error.log` files); they may contain sensitive application data.

Subsequent launches automatically reuse the same still-running infrastructure
when its container IDs match this worktree's record in `logs/infrastructure/`.
The launcher checks their Compose configuration and never recreates them.
It also requires healthy Postgres and Redis containers and a ready Qdrant.
Unrecorded projects require explicit `-ReuseInfrastructure`; stopped or changed
containers require manual investigation or a different project and ports.
Concurrent launcher startup for the same project is serialized by a Windows
mutex; other Docker commands do not honor this lock and must not change the
project while the launcher is inspecting or starting it.
PostgreSQL credentials only initialize a new
database volume; editing an env file does not update an existing database.
Assignments in the selected env file override the parent environment; other
inherited variables remain available. Compose uses the same selected file, not
an implicit `.env`. Empty PostgreSQL credentials are rejected because Compose
would otherwise substitute defaults. Other explicit empty assignments remain
empty; if the installed PowerShell cannot preserve them, the launcher stops and
asks for an upgrade. The launcher prevents Python from loading an additional
default env file. Launcher port parameters and local service addresses override
both. Telemetry is
disabled by default. If enabled, configure its endpoint for the host, not a
Docker-only service hostname.

To avoid an existing stack's ports or data, choose a different project and ports:

```powershell
pwsh -File ./dev.ps1 -Project evidentrag-other -PostgresPort 15432 -QdrantPort 16333 -QdrantGrpcPort 16334 -RedisPort 16379 -ApiPort 18000 -FrontendPort 15173
```

To start infrastructure alone, run `docker compose --env-file .env.local -p evidentrag-dev up -d
postgres qdrant redis` with the intended credentials before creating its volumes.
Compose can recreate existing project containers; inspect the project before running
this command. Do not run the deployment stack on the same ports at
the same time. The optional Compose `dev` profile exposes a containerized Vite
server on port 3000; it is not the live-edit workflow.


## Configuration

All configuration is environment-driven. The authoritative, fully-commented set
of variables lives in `.env.example` for both local and Compose environments.
The main groups are:

| Group        | Purpose | Notable variables |
|--------------|---------|-------------------|
| LLM          | Generation + routing models and gateways | `LLM_API_BASE`, `LLM_API_KEY`, `GENERATION_MODEL`, `UTILITY_MODEL` |
| Embeddings   | Dense + multimodal embedding models | `GEMINI_API_KEY`, `GEMINI_EMBEDDING_MODEL`, `GEMINI_EMBEDDING_DIMENSIONS` |
| Retrieval    | Reranking | `RERANKER_API_BASE`, `RERANKER_API_KEY`, `RERANKER_MODEL` |
| Ingestion    | Document storage and limits | `DOCUMENT_STORAGE_PATH`, `MAX_DOCUMENT_UPLOAD_BYTES` |
| AI scheduler | API call concurrency and rate limits | `AI_RETRY_WINDOW_SECONDS`, `LLM_GENERATION_CONCURRENCY` |
| Postgres     | Relational + pgvector store | `POSTGRES_*` |
| Qdrant       | Vector + BM25 index | `QDRANT_URL`, `EVIDENCE_COLLECTION_NAME` |
| Redis        | Queue + ERM cache | `REDIS_URL` |
| App / observability | Logging and OTEL | `LOG_LEVEL`, `OTEL_ENABLED`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME` |

> `.env.local` is gitignored and holds your real secrets. Never commit it.

### Optional local OpenObserve

OpenObserve is not started with the default stack. Set `ZO_ROOT_USER_EMAIL` and
`ZO_ROOT_USER_PASSWORD` in your shell (or use Docker Compose's `--env-file`),
then start it with `docker compose --profile observability up -d openobserve`.
The UI is available at http://localhost:5080. The named volume persists its
data and initial account; use a strong password and do not commit credentials.

Configure both the API and worker processes with:

```dotenv
OTEL_ENABLED=true
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
OTEL_EXPORTER_OTLP_ENDPOINT=http://openobserve:5080/api/default
OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic%20<base64-email-colon-password>
```

For processes running on the host, replace `openobserve` with `localhost`.
For Compose, put these settings in the gitignored `.env.docker` and recreate
the backend and worker. Compose interpolation for the `ZO_ROOT_USER_*` values
is separate from the backend/worker `env_file`: supply those values via the
shell or `docker compose --env-file .env.docker ...`. Generate the Base64 token
locally from `email:password`, treating it as a secret. HTTP/protobuf appends
`/v1/traces` and `/v1/metrics` to the common endpoint; standard
`OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` and `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`
instead specify full signal URLs, and signal-specific headers override common
headers. OpenObserve ingestion credentials and transport should be secured
appropriately outside local development.

To optionally verify ingestion and query results against a running instance,
set `TEST_OPENOBSERVE_URL` (for example `http://localhost:5080`),
`TEST_OPENOBSERVE_EMAIL`, and `TEST_OPENOBSERVE_PASSWORD`, then run
`cd server && uv run pytest tests/unit/test_otlp_http_integration.py`. This
writes a test trace and metric to the default organization. Log shipping and
dashboards are not included.


## Query routes

The ARAG router picks a strategy per query and the UI labels it accordingly:

| Route        | UI label      | When it's used |
|--------------|---------------|----------------|
| `simple`     | Direct        | Straightforward lookups answerable from one retrieval pass |
| `multi_hop`  | Multi-step    | Questions needing several dependent retrievals to assemble the answer |
| `comparison` | Compare       | "Compare X vs Y" style questions |
| `aggregation`| Synthesis     | Questions asking for a summary or synthesis across many sources |
| `conversation` | From chat  | Follow-ups that rely on the existing conversation context |


## Testing

```bash
# Server (integration/e2e tests skip automatically without a live stack)
cd server
uv run pytest

# Client
cd client
bun run test
```

### Pre-commit checks

Run these before pushing (mirrored by CI):

```bash
# Server
cd server
uv run basedpyright
uv run pytest
uv run ruff check . --fix
uv run ruff format .

# Client
cd client
bun run typecheck
bun run test
bun run fix
bun run check
```


## Project structure

```
.
├── server/              FastAPI API + ARQ worker (uv-managed)
├── client/              React + Vite frontend (assistant-ui)
├── logs/                dev server logs (frontend / backend / worker)
├── Dockerfile           multi-stage: client build → server image
├── docker-compose.yml   postgres + qdrant + redis + backend + worker
├── .env.example         local dev env reference
├── dev.ps1              Windows local-development launcher
├── CONTEXT.md           domain model & ubiquitous language
├── AGENTS.md            contributor workflow & pre-commit checks
└── docs/                ADRs and agent docs
```


## Contributing

Read `AGENTS.md` first — it defines the workflow (understand → plan → implement →
verify → review) and the exact pre-commit commands for both `server/` and
`client/`. The domain terms in `CONTEXT.md` are the canonical vocabulary; use
them in code and docs.


## License

Released under the [MIT License](./LICENSE).
