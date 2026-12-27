<div align="center">
  <img src="https://github.com/user-attachments/assets/257ef2be-c81a-416b-94ff-e9af7913a3ad" alt="EvidentRAG" width="600" />
</div>

# EvidentRAG

Adaptive Retrieval-Augmented Generation engine that answers with **sentence-level
citation traces** back to the evidence it used. EvidentRAG picks a retrieval
strategy per query, blends dense and lexical search, reranks results, and remembers
which evidence helped (and which didn't) across conversations.

## Features

- **Adaptive retrieval (ARAG).** Routes questions through direct, multi-hop,
  comparison, aggregation or conversation strategies.
- **Evidence Retrieval Memory (ERM).** Tracks evidence feedback to influence
  future retrieval.
- **Citation traces.** Links answer sentences to their supporting evidence.
- **Hybrid retrieval and reranking.** Combines dense and lexical search using
  Reciprocal Rank Fusion, then reranks the results.
- **Multimodal ingestion.** Processes PDF text and image anchors using Gemini
  embeddings.
- **Streaming answers.** Streams progress and answers over Server-Sent Events.

## Architecture

```mermaid
flowchart LR
    classDef client fill:#6366f1,stroke:#4338ca,color:#fff,stroke-width:2px
    classDef api fill:#7c3aed,stroke:#5b21b6,color:#fff,stroke-width:2px
    classDef pipeline fill:#8b5cf6,stroke:#6d28d9,color:#fff,stroke-width:2px
    classDef store fill:#0d9488,stroke:#0f766e,color:#fff,stroke-width:2px
    classDef external fill:#d97706,stroke:#b45309,color:#fff,stroke-width:2px

    C["React client"]:::client
    API["FastAPI<br/>REST and SSE"]:::api
    Redis[("Redis<br/>events and coordination")]:::store
    RabbitMQ[("RabbitMQ<br/>durable job delivery")]:::store
    subgraph Worker["Standalone worker and scheduler"]
        Ingest["PDF ingestion"]:::pipeline
        Query["Adaptive query pipeline<br/>retrieve, rerank, generate"]:::pipeline
    end
    PG[("PostgreSQL<br/>documents, chats and ERM")]:::store
    QD[("Qdrant<br/>evidence index")]:::store
    Files[("Document storage")]:::store
    Models["Gemini and Cohere APIs"]:::external

    C -->|"HTTP / SSE"| API
    API -->|"commit job and outbox"| PG
    PG -->|"outbox dispatch"| RabbitMQ
    RabbitMQ -->|"durable jobs"| Worker
    Worker -->|"events"| Redis
    Redis -->|"stream events"| API
    API <--> PG
    API <--> Files
    Ingest <--> PG
    Ingest <--> QD
    Ingest <--> Files
    Query <--> PG
    Query <--> QD
    Ingest --> Models
    Query --> Models
```

Query and ingestion use durable PostgreSQL job/outbox records and RabbitMQ
consumers unconditionally; the application no longer has ARQ dispatch paths or
durable-dispatch flags. Redis remains for events and coordination, not job
dispatch. This describes the current code, not verified production deployment
state: production queue and release state are unknown. See the [durable dispatch
cutover and ARQ retirement runbook](docs/agents/durable-dispatch-cutover.md)
for the historical pre-removal drain procedure and prior-release rollback
safeguards. After code removal, rollback requires a prior compatible release;
accepted durable work must be carefully drained and reconciled, never blindly
replayed into ARQ.

## Tech stack

| Layer | Choices |
|---|---|
| Backend | FastAPI, SQLAlchemy, Python 3.13 and uv |
| Frontend | React 19, Vite, assistant-ui, Tailwind and Bun |
| Storage | PostgreSQL, RabbitMQ, Qdrant, Redis and document storage |
| Models | Gemini embeddings and generation; Cohere reranking |
| Infrastructure | Docker Compose |

## Start developing

Requirements: Docker Desktop with Docker Compose, and credentials for the services
you intend to use.

1. Copy `.env.example` to `.env.docker` if you do not already have one. Keep
   `.env.docker` private and do not commit credentials.
2. Configure the model endpoints and API keys described below.
3. From the repository root, run:

   ```powershell
   docker compose --env-file .env.docker -f docker-compose.dev.yml up -d --build
   ```

4. Open [http://localhost:13000](http://localhost:13000). The API is at
   [http://localhost:18000](http://localhost:18000), with interactive API
   documentation at [http://localhost:18000/docs](http://localhost:18000/docs).

This starts one Compose project containing the frontend, backend, worker,
PostgreSQL, Qdrant and Redis. The readiness container exits after its checks
finish. Source changes reload automatically; dependency changes require a rebuild.
Reloading the worker may interrupt an active job.

Local accounts are created at `/api/v1/auth/register` and sign in at
`/api/v1/auth/login`; the API sets an HTTP-only session cookie used by API calls,
document assets, and SSE streams. Passwords are Argon2-hashed, and each account
gets a separate data owner. Registration is closed by default; an operator may
temporarily enable it with `AUTH_SIGNUP_ENABLED=true` to create accounts, then
disable it again. Login and signup are rate-limited per client IP and
username/IP using Redis; Redis errors fail closed. The client IP is taken from
the direct connection, not `X-Forwarded-For`. If deployed behind a proxy, only
configure trusted-proxy handling at the edge/application boundary; do not accept
client-supplied forwarding headers as identity.

For deployment, set `AUTH_SESSION_SECRET` to a unique random value of at least
32 characters, `AUTH_COOKIE_SECURE=true`, and `AUTH_ALLOWED_ORIGINS` to a
comma-separated list of exact browser origins (scheme/host/port, no path or
wildcards), e.g. `https://rag.example.com`. CORS allows credentials only for
these origins. Browser clients must send requests with credentials enabled;
login/signup/logout and every unsafe cookie-authenticated request must include
an `Origin` exactly matching this allowlist. SameSite cookies are defense in
depth, not a replacement for Origin validation. A development secret is
generated at process startup and sessions are invalidated when the server
restarts. Existing data with legacy `demo-owner` attribution is not reassigned
automatically: it remains inaccessible until an administrator performs a
deliberate ownership assignment.

Treat authentication as a private-launch prerequisite, not as evidence that a
deployment is production-ready. Terminate HTTPS at a trusted edge, serve the
browser and API from the intended origin, and configure that exact origin in
`AUTH_ALLOWED_ORIGINS`; secure cookies will not work over plain HTTP. Keep the
session secret stable across API replicas and releases (rotating it invalidates
existing sessions). Leave signup disabled except during a controlled account
creation window. Before granting access, explicitly decide whether legacy
`demo-owner` documents/chats are to remain inaccessible or be assigned to a
specific account through a reviewed, auditable operation; never assign them
implicitly to the first registrant. Confirm login, logout, authenticated
document assets, and SSE paths through the real HTTPS origin before launch.

The backend currently runs Alembic upgrade-to-head during startup. For an
existing deployment, take and verify a restorable PostgreSQL backup, inspect the
current revision and pending migrations, and plan migration as a coordinated
release step before bringing up API/worker processes. Do not have multiple
independent releases migrate the same database concurrently. Verify the resulting
revision and service behavior before accepting submissions; a successful
container start is not a substitute for migration or recovery evidence. This
repository does not establish a production migration/restore rehearsal.

```powershell
# Inspect services and logs
docker compose --env-file .env.docker -f docker-compose.dev.yml ps -a
docker compose --env-file .env.docker -f docker-compose.dev.yml logs -f api worker-query worker-ingestion

# Stop services without deleting their data
docker compose --env-file .env.docker -f docker-compose.dev.yml stop
```

`DEV_FRONTEND_PORT` and `DEV_API_PORT` can override the host ports. The default
project is `evidentrag-docker-dev`; Compose project overrides can select other
resources. Named volumes retain database, Qdrant and document data. **Do not use
`down -v` if you need that data.** PostgreSQL credentials initialize a new
volume; changing them later does not change an existing database.

For deployment, `docker compose --env-file .env.docker up -d --build` uses
`docker-compose.yml` and serves the built client through the backend on port
8000. This is separate from the development project. Before starting a newer
Qdrant version against existing data, back it up and follow the
[Qdrant upgrade guidance](docs/previous-operations-guide.md#upgrading-an-existing-qdrant-volume);
never upgrade across minor versions blindly.

The deployment Compose definition has two worker services: `worker-query` runs with
`WORKER_WORKLOAD=query` and owns Query consumers plus scheduled maintenance;
`worker-ingestion` runs with `WORKER_WORKLOAD=ingestion` and owns ingestion
consumers, without scheduled maintenance. Their prefetch defaults are 4 and 1
respectively and are configurable; these defaults are not capacity guarantees.
The API owns outbox dispatch. Scale or roll these roles only with a deployment-
specific plan and verified broker, database, storage, and recovery behavior.

Ingestion backlog admission is opt-in. Set `INGESTION_ADMISSION_ENABLED=true`
and configure positive `INGESTION_GLOBAL_LIMIT` and `INGESTION_PER_OWNER_LIMIT`
values based on measured capacity. Queued and running jobs, including retries,
count against these limits; full capacity returns HTTP 429 before upload storage
or retry state changes. Outstanding ingestion jobs without an owner block new
admission until investigated. These limits do not bound provider concurrency.

To inspect missing ready/current document points without modifying data, run
`uv run python -m app.application.operator.missing_points --owner-id <owner-id>`
from `server/` using the target database and Qdrant configuration. Optional
`--max-documents`, `--max-points`, `--batch-size`, and `--max-requests` bound
the scan. The JSON distinguishes absent IDs from document-payload mismatches;
`scan_complete` means the configured bounds were not exceeded, not that the
result is an atomic snapshot. The diagnostic does not validate vector contents
or repair data; investigate findings before taking action.

## Model configuration

`.env.example` lists the configuration defaults. Compose uses `.env.docker` for
application settings and interpolation; shell variables take precedence for
Compose interpolation. Changes to container environment settings require
recreating the affected services. Inside a container, `localhost` refers to that
container; use `host.docker.internal` for a service on the Docker host.

| Purpose | Variables | Notes |
|---|---|---|
| Answer generation and routing | `LLM_API_BASE`, `LLM_API_KEY`, `GENERATION_MODEL`, `UTILITY_MODEL` | The example uses Google's OpenAI-compatible endpoint and `gemini-3.5-flash-lite` for both models. Set `LLM_API_KEY` to a valid Gemini API key. |
| Text and image embeddings | `GEMINI_API_BASE`, `GEMINI_API_KEY`, `GEMINI_EMBEDDING_MODEL`, `GEMINI_EMBEDDING_DIMENSIONS` | Defaults use Google's API, `gemini-embedding-2` and 768 dimensions. A valid Gemini API key and model access are required. |
| Reranking | `RERANKER_API_BASE`, `RERANKER_API_KEY`, `RERANKER_MODEL` | Defaults use Cohere's v2 API and `rerank-english-v3.0`; supply a valid Cohere API key and an available model. |

Gemini embeddings and Cohere reranking do not provide the generation gateway
automatically: all three capabilities must be configured separately. Your
`.env.docker` may override the example defaults. Other settings cover document
limits, scheduling, database connections and optional OpenTelemetry; see
`.env.example`. The development Compose file overrides the internal PostgreSQL,
Qdrant, Redis and document-storage addresses.

The development stack also includes RabbitMQ. `RABBITMQ_URL` is
`amqp://guest:guest@localhost:5672/` in `.env.example` and
`amqp://guest:guest@rabbitmq:5672/` in `.env.docker`; `RABBITMQ_JOB_EXCHANGE` and
`RABBITMQ_DEAD_LETTER_EXCHANGE` default to `jobs` and `jobs.dead`. Query and
ingestion dispatch use the durable PostgreSQL outbox and RabbitMQ path
unconditionally; there is no `DURABLE_QUERY_DISPATCH` runtime flag or ARQ
fallback in the current code. Stopping a running message requires the durable
dispatch path. Older pre-removal releases used different flag-based behavior;
see the [cutover and rollback runbook](docs/agents/durable-dispatch-cutover.md)
before applying guidance to one of those releases. `SERVICE_VERSION`, `COMMIT_SHA`,
`SERVICE_INSTANCE_ID` and `REGION` are optional runtime metadata for logs and
OpenTelemetry; when empty, the package version, git short hash, a generated
instance ID and `unknown` region are used.

## API

The running server's `/docs` and `/openapi.json` are the authoritative endpoint
reference. The current API includes document upload, listing, retrieval, deletion
and retry; threads and messages with streamed events; sentence-trace ratings; model
context; and `/health`. A healthy API and storage stack do not prove that external
model providers are reachable or that their credentials are valid.

## Development baseline

After real ingestion and all background work have finished, the development
snapshot tool can capture the existing project's PostgreSQL, Qdrant and document
volumes. Restore replaces subsequent changes, including chats, uploads and scores.
It is destructive and requires explicit confirmation. Review the
[baseline prerequisites, commands and recovery instructions](docs/previous-operations-guide.md#post-ingestion-development-baseline)
before using it. The end-to-end application ingestion and restore workflow has
not yet been verified.

The older `server/app/seed/seed_demo_data.py` resets application tables and Qdrant;
it is not a safe substitute for a post-ingestion snapshot.

## Testing

From the repository root, run the server suite against the existing development
Compose project:

```powershell
.\scripts\test-dev.ps1
```

This requires the existing `evidentrag-docker-dev` PostgreSQL, Qdrant and Redis
containers to be running, plus the project's `rabbitmq` container (the script starts
it if it is stopped). It never creates containers or a second Compose project. If
services are stopped, start those existing containers from the repository root with:

```powershell
docker compose --project-name evidentrag-docker-dev -f docker-compose.dev.yml start postgres qdrant redis rabbitmq
```

The test runner exposes services on loopback ports for host-run tests, uses a dedicated
`test_ownership` database, Redis DB 1 and a separate Qdrant collection, and
creates/removes a temporary database for publication tests. Integration fixtures
may reset the test database schema, never the app database. RabbitMQ integration
tests run against the project's `rabbitmq` service; this script sets
`RABBITMQ_TEST_URL` (`amqp://guest:guest@127.0.0.1:5672/`) after checking
`rabbitmq-diagnostics -q ping`, and they are skipped only when it is unset. The opt-in
snapshot round-trip test is also skipped because it starts a separate disposable
Compose project.

For the fast/offline checks, or when the dev services are unavailable, run:

```powershell
# Server, from server/
uv run basedpyright
uv run pytest
uv run ruff check . --fix
uv run ruff format .

# Client, from client/
bun run typecheck
bun run test
bun run fix
bun run check
```

A plain `uv run pytest` may skip service-dependent tests. See [`AGENTS.md`](AGENTS.md)
for the contributor workflow and
[dependency audit instructions](docs/previous-operations-guide.md#dependency-audits).

## Project structure

- `server/` — FastAPI backend, worker and tests
- `client/` — React frontend
- `docker-compose.dev.yml` — hot-reload development stack
- `docker-compose.yml` — deployment stack
- `.env.example` — configuration template
- `GLOSSARY.md` and `docs/` — domain and operational documentation

## License

Released under the [MIT License](LICENSE).
