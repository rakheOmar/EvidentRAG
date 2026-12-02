> Archived operational reference: this document preserves earlier procedures and
> may contain outdated setup instructions. Use the root README for current setup.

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
for Postgres credential interpolation. Shell variables override that file for
Postgres credentials across the database, API, and worker. Changing credentials
does not update an already initialized Postgres volume. For services on the host, replace
`localhost` in container-side endpoint settings with `host.docker.internal`.

### Seed demo data (optional)

To populate a knowledge base with the bundled samples, run the seeding script
from the backend container:

```bash
docker compose exec backend python -m app.seed.seed_demo_data
```


### Upgrading an existing Qdrant volume

**Deployment only:** The procedure below uses `docker-compose.yml` and its
deployment project. Do not run these commands to migrate Docker development data
or select a development volume with them. Development-volume migration requires
a separately verified procedure for that specific project and volume.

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
Identify the existing deployment project with `docker compose ls` and verify it
against the intended containers and volumes. Do not guess the project name: `-p`
overrides other project selection and a wrong name can select or create different
resources. Use the actual deployment's `.env.docker` and unchanged shell
environment; shell variables override values in that file.
This example requires Python 3 and the unmodified Compose volume configuration.
Choose an existing private backup parent outside the repository; the commands
create a unique directory and never overwrite an earlier archive.

```bash
BACKUP_PARENT='<absolute-private-directory-outside-repository>'
COMPOSE_PROJECT='<existing-deployment-project>'
test "$COMPOSE_PROJECT" != '<existing-deployment-project>' && test -n "$COMPOSE_PROJECT" || { echo "Choose the verified deployment project" >&2; exit 1; }
test -f .env.docker || { echo "Missing deployment .env.docker" >&2; exit 1; }
test -d "$BACKUP_PARENT" || exit 1
BACKUP_PARENT="$(cd "$BACKUP_PARENT" && pwd -P)"
REPO="$(git rev-parse --show-toplevel)"
case "$BACKUP_PARENT/" in "$REPO/"*) echo "Backup must be outside the repository" >&2; exit 1;; esac
umask 077
BACKUP_DIR="$(mktemp -d "$BACKUP_PARENT/qdrant-backup.XXXXXXXX")" || exit 1

# Stop all writers before taking a consistent backup. Never use `down -v`.
docker compose -p "$COMPOSE_PROJECT" --env-file .env.docker -f docker-compose.yml stop backend worker qdrant || exit 1
QDRANT_CONTAINER="$(docker compose -p "$COMPOSE_PROJECT" --env-file .env.docker -f docker-compose.yml ps -aq qdrant)" || exit 1
test -n "$QDRANT_CONTAINER" || { echo "No existing Qdrant container" >&2; exit 1; }
test "$(docker inspect -f '{{.State.Running}}' "$QDRANT_CONTAINER")" = false || exit 1
QDRANT_VOLUME="$(docker inspect -f '{{range .Mounts}}{{if and (eq .Destination "/qdrant/storage") (eq .Type "volume")}}{{.Name}}{{end}}{{end}}' "$QDRANT_CONTAINER")" || exit 1
test -n "$QDRANT_VOLUME" || { echo "No named Qdrant storage volume" >&2; exit 1; }
docker volume inspect "$QDRANT_VOLUME" >/dev/null || exit 1

# Ensure Compose will use the exact volume mounted by the existing container.
check_qdrant_volume() {
  docker volume inspect "$QDRANT_VOLUME" >/dev/null || return 1
  docker compose -p "$COMPOSE_PROJECT" --env-file .env.docker -f docker-compose.yml config --format json | python3 -c '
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
docker compose -p "$COMPOSE_PROJECT" --env-file .env.docker -f docker-compose.yml -f "$BACKUP_DIR/qdrant-upgrade.override.yml" up -d qdrant || exit 1
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/qdrant/storage"}}{{.Name}}{{end}}{{end}}' "$(docker compose -p "$COMPOSE_PROJECT" --env-file .env.docker -f docker-compose.yml ps -aq qdrant)")" = "$QDRANT_VOLUME" || exit 1
curl --fail http://localhost:6333/readyz
curl --fail http://localhost:6333/collections
```

**Checkpoint:** Verify expected collections and representative points on 1.19.2.
Stop and investigate failures before running the next block.

```bash
docker compose -p "$COMPOSE_PROJECT" --env-file .env.docker -f docker-compose.yml -f "$BACKUP_DIR/qdrant-upgrade.override.yml" stop qdrant || exit 1
check_qdrant_volume || exit 1
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/qdrant/storage"}}{{.Name}}{{end}}{{end}}' "$(docker compose -p "$COMPOSE_PROJECT" --env-file .env.docker -f docker-compose.yml ps -aq qdrant)")" = "$QDRANT_VOLUME" || exit 1
docker compose -p "$COMPOSE_PROJECT" --env-file .env.docker -f docker-compose.yml up -d qdrant || exit 1
test "$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/qdrant/storage"}}{{.Name}}{{end}}{{end}}' "$(docker compose -p "$COMPOSE_PROJECT" --env-file .env.docker -f docker-compose.yml ps -aq qdrant)")" = "$QDRANT_VOLUME" || exit 1
curl --fail http://localhost:6333/readyz
curl --fail http://localhost:6333/collections
```

**Checkpoint:** Verify collections and representative points on 1.20.3 before
restarting clients.

```bash
docker compose -p "$COMPOSE_PROJECT" --env-file .env.docker -f docker-compose.yml up -d --build backend worker || exit 1
```

Wait for readiness if a check initially fails; stop and investigate any failed
check rather than continuing. Restoring a backup is a separate recovery operation: stop
Qdrant and restore to a separate volume using the matching original server
version, not over the migrated volume.

## Docker development

Install Docker Desktop with Compose. From the repository root, copy
`.env.example` to `.env.docker` and set your model credentials. Then start all
services with one command:

```powershell
docker compose --env-file .env.docker -f docker-compose.dev.yml up --build
```

Open http://127.0.0.1:13000. The API is also available on port 18000.
`DEV_FRONTEND_PORT` and `DEV_API_PORT` override those host ports. API, worker,
and frontend source changes reload automatically; Windows filesystem polling
uses extra CPU. Reloading the worker can interrupt an in-flight job. Dependency
or lockfile changes require rebuilding the images and restarting the command.
Both backend services share a document volume. Postgres and Redis must be healthy
and Qdrant ready before the application starts.

Ctrl+C stops this Compose stack without deleting its named volumes. Never use
`down -v` for data you need. The default `evidentrag-docker-dev` project has its
own volumes. Before starting, inspect existing projects and choose another
project name and ports if that name is already in use. Compose's `-p` option or
`COMPOSE_PROJECT_NAME` can override the default and select existing data; Compose
does not refuse such collisions and may recreate that project's containers. Do
not point development at a live Qdrant volume. Do not run the deployment-only
[Qdrant upgrade commands](#upgrading-an-existing-qdrant-volume) against
development data. Before starting a newer server on existing development data,
back it up and obtain a separately verified migration procedure for that exact
project and volume. PostgreSQL credentials only initialize a new volume; changing
them later does not change an existing database.

Compose shell environment variables take precedence over `.env.docker` for
interpolation. API and worker container endpoints override host endpoints in that
file. For an API or telemetry collector running on the host, use
`host.docker.internal`, not container-local `localhost`. Real embedding and
reranking require their configured cloud credentials.


### Post-ingestion development baseline

`scripts/dev_snapshot.py` captures the **existing** development project's
Postgres, Qdrant and document volumes offline; it does not create a second stack.
Choose the Docker context and project after inspecting `docker context ls` and
`docker compose ls`. Use the same checkout, context, project and images when
restoring. Only the unmodified `docker-compose.dev.yml` project and its local
Compose-owned volumes are supported. Do not run concurrent Compose commands,
external writers, Docker automation or modify baseline files during an operation.

Finish ingestion and other jobs first. Both capture and restore stop frontend,
backend and worker, then require running Postgres and Redis, no unfinished
document/message records, and **an entirely empty Redis across all databases**.
Both operations require running, ready Qdrant so restore can also back up a
consistent current state. Backend and worker containers must
exist with the standard local development storage endpoints. Redis may retain completed
job results or caches; inspect and resolve them before explicitly clearing it
yourself if appropriate. Never clear an active queue. A failed capture may leave
the application services stopped; restart them after resolving the problem.

Use a private, access-controlled directory outside the repository, with ample
free space (restore needs space for a staged copy and a full rollback). Archives
contain sensitive documents and database contents. Protect them with filesystem
permissions/encryption and keep an independent backup. Checksums detect accidental
corruption, not a maliciously altered manifest. The baseline is not a replacement
for disaster recovery.

```powershell
# Replace all placeholders with verified values. Destination must not exist.
uv run python scripts/dev_snapshot.py capture <private-path-to-baseline> --context <docker-context> --project <compose-project>

# DESTRUCTIVE: replaces all three current volumes and clears ALL Redis databases.
uv run python scripts/dev_snapshot.py restore <private-path-to-baseline> --context <docker-context> --project <compose-project> --confirm-restore
```

On success, both commands leave the stack stopped. After verifying the outcome, restart
with the same Compose project and environment. Restore validates archive paths,
checksums, Docker context/daemon/project identity, image IDs, migration/model
schema and effective non-secret storage/embedding settings before replacing data.
It also compares application code. After reviewing code changes for storage and
embedding compatibility, `--allow-code-changes` permits a code-only mismatch;
it does not bypass the other checks. Recreate the backend and worker containers
after changing configuration so their inspected settings match the next startup.
The backend and worker image IDs must also match; `--allow-code-changes` does not
override image mismatches. Only version 3 manifests are accepted; older snapshots
cannot establish application-image compatibility and are rejected.
It stages the incoming baseline and retains a complete, independently restorable
uniquely named `<baseline>-rollback-...` directory alongside it for each restore.
The CLI prints the exact path; earlier rollback directories are never overwritten.
If replacement fails, automatic rollback is attempted; inspect errors and
keep the stack stopped until recovery is verified. Redis is not in the rollback:
it is required to be empty before restore and may already have been cleared on
failure. To recover the saved volume state, first start Postgres, Qdrant and Redis and
verify that they are quiescent, then run `restore` against the rollback directory
(this creates another rollback). If damaged services cannot start, or stranded
pending/running records prevent normal restore, use the separately confirmed offline
recovery below instead.

```powershell
# DESTRUCTIVE: replace all three current volumes without starting services.
# Use the exact retained rollback path printed by restore, or a verified baseline.
uv run python scripts/dev_snapshot.py recover <private-path-to-rollback> --context <docker-context> --project <compose-project> --confirm-offline-recovery
```

Stop **all** project containers first, and ensure no other running container uses
any target volume. Recovery verifies the manifest, checksums, target identity,
images and compatibility, but cannot verify quiescence or consistency of the
current damaged volumes. It stages the chosen archives and retains a uniquely
named `<rollback>-pre-recovery-...` copy of all three current volumes before
replacement. This forensic copy may itself be inconsistent, has no restorable
manifest, and must not be mistaken for a validated baseline. If preservation
fails (including insufficient space or unsupported archive entries), recovery
stops before replacement. If replacement is interrupted or fails, keep the stack
stopped and rerun recovery from the original retained archives after resolving the
problem. The selected archives are never removed.

**Redis is not inspected, backed up or cleared by offline recovery.** Its queued
jobs and other keys remain, and may no longer match the recovered database.
Recovery and normal restore both replace current database and document state:
inspect the retained copy and decide what to preserve before proceeding. Do not
run concurrent Docker operations during recovery. Never remove Docker volumes as
part of recovery.

#### Inspect and reconcile work after offline recovery

Keep frontend, backend, worker and all external writers stopped. Do not start the
whole stack: workers can consume jobs and the application may perform startup
reconciliation. First preserve any evidence you may need, including the retained
volume archives and an independent Redis backup made using your established backup
procedure. Redis keys can expire even while no worker runs; starting Redis or
Postgres can itself perform crash recovery or persistence writes. If that is
unacceptable, preserve their underlying storage before starting either service.
The following commands inspect the **existing** containers for the verified
context and project; `start` does not create new containers. If either service
cannot start, stop here and investigate the preserved copies instead.

```powershell
# Replace both placeholders throughout; run from the repository root.
docker --context <docker-context> compose -p <compose-project> -f docker-compose.dev.yml start postgres redis
docker --context <docker-context> compose -p <compose-project> -f docker-compose.dev.yml exec -T redis redis-cli INFO keyspace
# Repeat for each database number reported by INFO; the app normally uses 0.
docker --context <docker-context> compose -p <compose-project> -f docker-compose.dev.yml exec -T redis redis-cli -n 0 --scan
@'
SELECT id, status, title FROM documents WHERE status NOT IN ('ready', 'ready_with_warnings', 'failed', 'deleted');
SELECT id, status FROM messages WHERE status IN ('pending', 'running');
'@ | docker --context <docker-context> compose -p <compose-project> -f docker-compose.dev.yml exec -T postgres sh -c 'exec psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
```

`INFO keyspace` and `--scan` are inventories, not proof that jobs are safe to
replay or discard: keys may expire, and Redis also contains results, caches and
rate-limit state. Key names and query output may be sensitive. Compare the
inventory and pending records with the retained pre-recovery state and the work
you expect. A queued job can refer to a record or document that no longer exists,
or repeat a side effect; a pending record can have no corresponding job. Do not
deserialize untrusted job payloads or assume an empty queue means no stranded work.

Choose deliberately:

- **Preserve or investigate:** leave workers stopped, retain the archives and Redis
  backup, and reconcile jobs and records with someone familiar with the work.
  There is no general automatic replay procedure here.
- **Resume:** only after establishing that each remaining job is valid for the
  recovered state and replay is safe. Resolve stranded records through a
  reviewed application-specific procedure; do not simply edit status fields.
- **Discard:** only after identifying the affected work and explicitly accepting
  its loss, with a verified backup. Clearing Redis deletes *all* databases,
  including unrelated jobs and caches, and does not fix pending database records.
  Do not clear it merely to satisfy the snapshot tool.

After reconciliation, verify the data and service configuration before starting
workers. Stop the inspection services again before another offline recovery.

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

### Dependency audits

From `server/`, reproduce the pinned Python CI audit in PowerShell (the temporary
export contains locked runtime and all dependency groups, including development
dependencies, but not the project itself):

```powershell
uv export --locked --no-hashes --no-emit-project --all-groups -o "$env:TEMP\evidentrag-requirements.txt"
uvx pip-audit==2.10.1 -r "$env:TEMP\evidentrag-requirements.txt" --no-deps --disable-pip --progress-spinner off
```

Stop if the export fails. CI runs this on Linux; environment markers can make
results differ on Windows, so use Linux to reproduce CI's platform coverage.
From `client/`, after `bun install --frozen-lockfile`, audit the full dependency
set and the production subset separately:

```powershell
bun audit
bun audit --production
```

These checks report known advisories for the selected dependency sets, not all
possible vulnerabilities. They do not scan container images or OS packages.
The Bun audits are local procedures, not additional CI gates.


## Project structure

```
.
├── server/              FastAPI API + ARQ worker (uv-managed)
├── client/              React + Vite frontend (assistant-ui)
├── Dockerfile           multi-stage: client build → server image
├── docker-compose.yml   postgres + qdrant + redis + backend + worker
├── .env.example         local dev env reference
├── docker-compose.dev.yml isolated Docker development stack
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
