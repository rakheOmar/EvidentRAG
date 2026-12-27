<div align="center">
  <img src="https://github.com/user-attachments/assets/257ef2be-c81a-416b-94ff-e9af7913a3ad" alt="EvidentRAG" width="600" />
</div>

# EvidentRAG

Adaptive Retrieval-Augmented Generation with **sentence-level citation traces** back to the exact text and figures that supported each answer.

Instead of running the same retrieval pass for every question, EvidentRAG routes each query to a tailored strategy, blends dense and lexical search, reranks results, and tracks which evidence helped across conversations.



https://github.com/user-attachments/assets/7c042597-85a2-41ca-b2e6-3d41dc502840



## Highlights

- **Adaptive query routing (ARAG):** Classifies each question into `simple`, `multi_hop`, `comparison`, `aggregation`, or `conversation` (answers from thread memory with zero retrieval).
- **Sentence-level citations:** Streams structured answers with clickable inline badges linked to source passages, page numbers, and cropped PDF figures.
- **Hybrid retrieval & reranking:** Combines dense and lexical Qdrant search via Reciprocal Rank Fusion, then reranks with Cohere.
- **Evidence Retrieval Memory (ERM):** Uses sentence-level feedback ratings to boost or penalize evidence on future queries.
- **Multimodal PDF ingestion:** Extracts structured text, tables, and figure images via Docling and embeds both text and visuals with Gemini.
- **Durable async jobs:** Commits query and ingestion work through a PostgreSQL transactional outbox to RabbitMQ, streaming live progress and answers over SSE via Redis.
- **Per-user isolation:** Argon2-hashed local accounts with HTTP-only session cookies, Origin checks, and owner-scoped storage and retrieval.

## Architecture

### Query flow

![EvidentRAG query flow](docs/assets/query-flow.svg)

### Ingestion flow

![EvidentRAG ingestion flow](docs/assets/ingestion-flow.svg)

Editable Excalidraw sources: [`query-flow.excalidraw`](docs/assets/query-flow.excalidraw) · [`ingestion-flow.excalidraw`](docs/assets/ingestion-flow.excalidraw)

## Tech stack

| Layer | Technologies |
|---|---|
| Frontend (`client/`) | React 19, Vite, Tailwind CSS, assistant-ui, Bun |
| Backend (`server/`) | FastAPI, SQLAlchemy, Alembic, Python 3.13, `uv` |
| Data & messaging | PostgreSQL 17, Qdrant, RabbitMQ, Redis |
| Parsing & models | Docling, Gemini (generation & `gemini-embedding-2`), Cohere reranking |
| Observability | OpenTelemetry + OpenObserve |

## Quick start

### Prerequisites

- Docker Desktop with Docker Compose
- A **Gemini API key** (generation, routing, and embeddings)
- A **Cohere API key** (reranking)

### 1. Configure environment

```powershell
Copy-Item .env.example .env.docker
```

Fill in the three model sections in `.env.docker` (do not commit `.env.docker`):

| Capability | Variables | Example defaults |
|---|---|---|
| Generation & routing | `LLM_API_BASE`, `LLM_API_KEY`, `GENERATION_MODEL`, `UTILITY_MODEL` | Google OpenAI-compatible endpoint, `gemini-3.5-flash-lite` |
| Text & image embeddings | `GEMINI_API_BASE`, `GEMINI_API_KEY`, `GEMINI_EMBEDDING_MODEL`, `GEMINI_EMBEDDING_DIMENSIONS` | `gemini-embedding-2` (`768` dims) |
| Reranking | `RERANKER_API_BASE`, `RERANKER_API_KEY`, `RERANKER_MODEL` | Cohere v2 API, `rerank-english-v3.0` |

To create local accounts during development, set `AUTH_SIGNUP_ENABLED=true` in `.env.docker`.

### 2. Start the stack

```powershell
docker compose --env-file .env.docker -f docker-compose.dev.yml up -d --build
```

| Service | URL |
|---|---|
| App (`web`) | [http://localhost:13000](http://localhost:13000) |
| API (`api`) | [http://localhost:18000](http://localhost:18000) (docs at [`/docs`](http://localhost:18000/docs)) |
| Observability (`openobserve`) | [http://localhost:5080](http://localhost:5080) |

Host ports can be overridden with `DEV_FRONTEND_PORT`, `DEV_API_PORT`, and `DEV_OBSERVABILITY_PORT`.

### 3. Manage the stack

```powershell
# Check status and tail app logs
docker compose --env-file .env.docker -f docker-compose.dev.yml ps -a
docker compose --env-file .env.docker -f docker-compose.dev.yml logs -f api worker-query worker-ingestion

# Stop without deleting data
docker compose --env-file .env.docker -f docker-compose.dev.yml stop
```

> **Note:** Named volumes (`evidentrag-docker-dev_*`) persist PostgreSQL, Qdrant, RabbitMQ, OpenObserve, and uploaded documents. Avoid `down -v` if you want to keep ingested PDFs and chats.

### Deployment Compose

For a production-style single-origin build (`api` serves the built client on port `8000`), use `docker-compose.yml`:

```powershell
docker compose --env-file .env.docker up -d --build
```

Set a stable random `AUTH_SESSION_SECRET` (32+ chars), `AUTH_COOKIE_SECURE=true`, and exact `AUTH_ALLOWED_ORIGINS` (no wildcards) behind HTTPS. Leave `AUTH_SIGNUP_ENABLED=false` outside controlled account-creation windows. See [durable-dispatch-cutover.md](docs/agents/durable-dispatch-cutover.md) for queue topology details.

## Testing & checks

### Full service-backed suite (from repo root)

Requires the dev `postgres`, `qdrant`, `redis`, and `rabbitmq` containers:

```powershell
.\scripts\test-dev.ps1
```

Tests run against temporary disposable PostgreSQL databases, Redis DB `1`, and a separate Qdrant collection—never the app database.

### Fast local checks

```powershell
# Server (from server/)
uv run ruff check .
uv run ruff format --check .
uv run basedpyright
uv run pytest tests/unit

# Client (from client/)
bun run typecheck
bun run test
bun run check
```

## Project structure

```text
client/                  React 19 + Vite web app
server/
  app/api/               FastAPI HTTP & SSE routes
  app/application/       ARAG query pipeline, ERM, and Docling ingestion
  app/infrastructure/    PostgreSQL, Qdrant, Redis, RabbitMQ, model clients
  migrations/            Alembic schema migrations
  tests/                 Unit, integration, and e2e tests
scripts/                 Dev test runner, snapshot, and load-test scripts
docs/
  adr/                   Architecture decision records
  assets/                Excalidraw & SVG flow diagrams
GLOSSARY.md              Domain vocabulary
docker-compose.dev.yml   Hot-reload development stack
docker-compose.yml       Single-origin deployment stack
```

## Docs

- [Domain glossary](GLOSSARY.md)
- [Architecture decision records](docs/adr/)
- [Durable dispatch runbook](docs/agents/durable-dispatch-cutover.md)
- [Load testing guide](docs/agents/load-test.md)

## License

Released under the [MIT License](LICENSE).
