# Scaling and multi-user refactor plan

Status: proposed; not an implementation or a capacity guarantee.

## Goal and scope

Evolve EvidentRAG from a single-user demo into a private, multi-user system.
Retain the adaptive RAG pipeline, sentence traces, and versioned document
semantics while making work admission, execution, publication, and recovery
explicit. Keep the modular monolith and deploy its API and worker processes
independently.

### Planning workload

- 100,000 unique documents and 1,000,000 indexed Evidence chunks.
- 10,000 registered users and 1,000 daily active users.
- Up to 50 new Queries per second for 10 minutes; 50,000 Queries per day.
- Target at least 95% of accepted Queries completing within one minute.
  One minute is a performance target, not a hard cancellation deadline.
- Minimize rejection during peak load; a numeric rejection budget remains open.
- The earlier 100 concurrent in-flight Queries is not a hard capacity limit:
  at 50 Queries per second, even a 10-second average requires approximately
  500 in flight. Provisioning depends on actual latency and workload mix.

These are targets, not verified capabilities. The peak and daily volumes are
compatible if peaks are short. Provider request and token quotas, route mix,
hardware, and concurrency determine achievable capacity.

### Agreed product constraints

- Each user's documents, Queries, conversations, Answers, and Evidence are
  private. No cross-user sharing is assumed.
- Keep current test documents under a designated demo owner; link data to
  accounts when authentication is implemented. Demo identity is not security.
- Keep a short bounded queue, then reject excess work with a retryable response.
- Separate Query and ingestion worker capacity.
- Recover interrupted work and incomplete publication.
- External AI processing of private content is acceptable with appropriate
  safeguards, provider arrangements, and user disclosure.
- Short outages and manual recovery are acceptable initially; automatic
  failover is deferred. Backups and a recovery procedure are still required.
- Run the full realistic load test last. Normal correctness, security, and
  integration checks accompany implementation.

## Proposed architecture

```mermaid
flowchart LR
    U[Users / load generator] --> API[API and admission control]
    API --> DB[(PostgreSQL: state and outbox)]
    DB --> D[Outbox dispatcher]
    D --> B[Job broker]
    B --> QQ[Query queue]
    B --> IQ[Ingestion queue]
    QQ --> QW[Query workers]
    IQ --> IW[Ingestion workers]
    QW --> AI[AI providers]
    IW --> AI
    QW --> V[(Qdrant)]
    IW --> V
    QW --> DB
    IW --> DB
    QW --> R[(Redis: events, limits, future cache)]
    R --> API
    API --> U
```

PostgreSQL is the authority for ownership, job and document lifecycle, and
completed Answers. The broker delivers work at least once; it is not the
authority for whether a job succeeded. Qdrant is the retrieval index. Redis
supports ephemeral coordination and a future cache, not authorization.

### Technology decisions

| Component | Direction | Status |
|---|---|---|
| FastAPI, PostgreSQL, Qdrant | Retain | Proposed |
| Redis | Retain for rate limits, live events, and future caching | Proposed |
| Broker | RabbitMQ, with separate Query and ingestion queues | Selected target; validate during implementation |
| Python worker library | FastStream is the leading async candidate | Conditional; validate before final selection |
| Kafka and Kvrocks | No identified requirement for either | Not planned |
| Identity provider and session model | Define an identity boundary; select login method before private multi-user launch | Open |

RabbitMQ can provide routing, acknowledgements, and dead-lettering, but does
not make the database-to-broker handoff atomic or guarantee exactly-once
execution. FastStream provides async messaging and worker lifecycle, not the
complete application job lifecycle. Before committing to the worker library,
validate pinned versions and configuration for publisher confirms and
unroutable messages, durable delivery, acknowledgements, retry, shutdown,
cancellation, and recovery. See the [broker comparison](research/14-queue-platform-comparison.md)
and [worker comparison](research/13-worker-broker-comparison.md).

## Phases

### 1. Ownership foundation

**Outcome:** All data paths have an explicit owner, initially the demo owner.

- Add ownership to Source and Thread roots; scope descendant access and
  uniqueness constraints appropriately.
- Propagate trusted ownership through jobs, all retrieval routes, ERM,
  Evidence hydration, assets, ratings, and SSE.
- Apply owner filters in Qdrant's dense and sparse retrieval paths before
  candidate selection, and independently validate ownership in PostgreSQL
  before Evidence reaches providers, Answers, or clients.
- Make missing ownership fail closed. Scope or clear frontend caches and
  close streams when identity changes.
- Preserve existing test data via an explicit demo-owner backfill; plan
  Qdrant payload backfill or reindexing and coordinate running jobs.
- Define the authentication interface now; implement and secure real
  sign-in before exposing private accounts. Protect assets and SSE as well as
  normal API requests; account for native EventSource authentication.

**Acceptance:** Cross-owner access is denied across every route, retrieval
path, asset, stream, and background job. Existing test documents remain
usable. A shared demo identity is restricted to a trusted environment.

**Likely areas:** `server/app/infrastructure/db/models.py`, migrations,
`server/app/api/routes/`, `server/app/application/query_pipeline/`,
`server/app/application/ingestion/`, Qdrant client, and client identity and
cache handling.

### 2. Durable dispatch and job lifecycle

**Outcome:** Accepted work is recoverable across API, broker, and worker
failure.

- Write job intent and its transactional outbox entry in the same PostgreSQL
  transaction. Dispatch with retry and stable identifiers.
- Define atomic claims, attempt IDs, lease expiration, fencing, and recovery.
  Treat delivery as at least once and make effects idempotent.
- Define retryable versus terminal errors, cancellation, and terminal event
  ordering. Recover stale queued and running work.
- Automatically retry recoverable Query failures up to twice (three total
  attempts), subject to safe retry rules. If an
  attempt streamed a partial Answer, notify the user and clear it before the
  new attempt streams a fresh Answer.
- Automatically retry temporary ingestion failures with a bounded policy;
  report permanent failures without repeated retries.
- Back off with jitter between retries of temporary provider failures to
  reduce retry storms.
- When retries are exhausted, expose a failed state, retain operator
  diagnostics, alert operators, and permit deliberate retry when appropriate.
- A user's Stop action requests server-side cancellation and exposes a
  cancelled state. Stop further work where possible; an already-running
  provider request may not be immediately cancellable.
- Reject new Questions with a busy response while the message broker is
  unavailable; recover previously accepted work when it returns.
- Preserve trace propagation and make duplicate submission behavior explicit.

**Acceptance:** Faults before and after dispatch, duplicate delivery, worker
death, and stale leases cannot silently lose work or permit stale attempts to
overwrite newer results.

**Likely areas:** thread and document routes, `server/app/worker.py`, models
and migrations, broker adapter and dispatcher.

**Admission operations — unattributed active Query jobs:** Admission fails
closed while any queued/running Query has a NULL `job_records.owner_id`. The
owner-attribution migration backfills jobs whose payload `message_id` still
links to a Message and Thread. To identify remaining rows, use a read-only
query (substitute the deployment's PostgreSQL schema/search path):

```sql
SELECT job.id,
       job.status,
       job.created_at,
       job.attempts,
       job.max_attempts,
       job.payload ->> 'message_id' AS message_id,
       message.thread_id,
       thread.owner_id AS linked_thread_owner
FROM job_records AS job
LEFT JOIN messages AS message
  ON message.id::text = job.payload ->> 'message_id'
LEFT JOIN threads AS thread
  ON thread.id = message.thread_id
WHERE job.job_type = 'query'
  AND job.status IN ('queued', 'running')
  AND job.owner_id IS NULL
ORDER BY job.created_at, job.id;
```

Treat `linked_thread_owner` as diagnostic only; do not infer or write an owner
from it. If the migration is incomplete, resolve that through the reviewed
migration/deployment procedure. If the linkage is missing or cannot be
independently verified from authoritative records, keep admission fail-closed
and escalate with the listed job/message IDs for a reviewed recovery decision.
There is currently no safe application-level repair operation, and operators
must not issue ad hoc `UPDATE job_records` statements or terminalize jobs merely
to clear the admission block.

For per-conversation admission, an active owner-attributed Query also fails
closed for existing-thread submissions when its `thread_id` is missing or
malformed and its Message linkage is gone, or when a surviving Message points
to a different Thread than the persisted `thread_id`. A canonical persisted
`thread_id` remains authoritative if its Message or Thread has since been
deleted, so that job is scoped to its recorded conversation instead of blocking
unrelated conversations. If the Message is gone, a corrupted-but-canonical
`thread_id` cannot be distinguished from a legitimate deleted association;
inspect such jobs read-only and use a reviewed recovery decision. Do not infer
or overwrite conversation ownership from neighboring rows.

### 3. Safe document publication and targeted repair

**Outcome:** A Document Version becomes current only when its Evidence is
searchable, including after interrupted ingestion.

- Replace status-based assumptions with a resumable protocol that confirms
  expected Qdrant points exist or rebuilds them before promotion.
- Use fenced attempts and serialize competing promotions and deletion at the
  Source boundary. Unify retry and cleanup behavior.
- Preserve [ADR 0005](adr/0005-versioned-document-publication.md): the
  previous current version remains available until the replacement is ready;
  PostgreSQL remains authoritative.
- Replace broad sequential reconciliation with bounded, targeted repair.
  Handle missing points separately from eligibility payload drift, and avoid
  blind deletion of potentially live data.
- Publish the newest successfully processed upload: an older Version cannot
  replace a newer successfully published Version, but a failed newer upload
  does not prevent an older successful Version from becoming current.

**Acceptance:** Partial vector writes, retries, concurrent versions, and
deletion during ingestion converge safely; the previous version is not
prematurely lost.

**Likely areas:** `server/app/application/ingestion/pipeline.py`, Qdrant
client, worker maintenance jobs, and document lifecycle models.

### 4. Workload isolation and admission

**Outcome:** Ingestion cannot occupy Query worker slots; overload is bounded.

- Configure separate queues and worker pools, including explicit concurrency,
  execution limits, and ownership of scheduled maintenance.
- Bound ingestion backlog separately, with global and per-user limits and a
  busy response when ingestion capacity is full.
- Reserve shared provider capacity for Queries; worker separation alone does
  not protect against provider quota contention.
- Make admission atomic across API replicas. Bound outstanding accepted work,
  including per-user limits, return a retryable busy response, and define
  release on every terminal and recovery path.
- Give users the same Query priority; per-user limits prevent one user from
  filling all outstanding capacity. Count both waiting and running Queries
  against each user's limit. An accepted Query keeps its global and per-user
  slots while waiting for an automatic retry.
- Schedule waiting Queries roughly oldest first; retries and recovery may
  change exact ordering.
- Permit only one outstanding Query per conversation. Reject another
  submission rather than queue it, and keep the active state and answer
  visible across the user's tabs. A newly opened tab shows the answer so far
  and then receives live updates.
- Deduplicate submission retries using a client-provided request identifier;
  return the existing job rather than starting duplicate work.
- Do not impose an overall Query deadline; one minute remains a performance
  target. Detect stalled workers or calls, retry recoverable failures within
  the retry limit, and alert operators if recovery fails.
- Expose settings and measure queue age and rejected work; choose initial
  limits conservatively and tune after measurement.

**Acceptance:** Overload does not create an unbounded accepted backlog;
ingestion cannot consume Query slots; stalled jobs are visible to operators.

### 5. Provider capacity and database resource use

**Outcome:** Worker scaling does not accidentally exhaust provider or
database capacity.

- Budget request and token quotas for the router, embeddings, reranking,
  answer generation, retries, ingestion, and API-side calls. Multi-hop and
  other routes may issue multiple calls per Query.
- Configure per-process and distributed concurrency deliberately; define
  individual provider timeouts and obtain sufficient provider quota.
- When Redis provider reservations are enabled, every replica that makes
  provider calls must use the same per-bucket total and Query-reserved values.
  The reservation script stores that pair beside live permits and fails closed
  for a different pair while any permit remains. A changed pair can take over
  as soon as the old permits are released; after an unclean shutdown, the
  marker expires no later than the latest permit expiry plus one second. For a
  rolling change, first stop/drain old provider callers, allow at most the
  configured reservation TTL plus one second for abandoned permits to expire,
  then start replicas with the new values. Do not mix reservation-disabled
  replicas with enabled ones during provider traffic: disabled replicas bypass
  Redis admission, so that transition requires a drained rollout. During a
  mixed enabled-settings rollout, mismatched replicas fail closed and may
  time out until old permits drain. Expiring reservations still cannot fence
  provider calls that outlive local cancellation.
- Shorten database units of work and avoid holding transactions across
  external calls; do not share async sessions between parallel tasks.
- Configure database pools and budget total connections across all processes.

**Acceptance:** Limits are explicit and observable across replicas; slow
providers do not indefinitely hold database transactions.

### 6. Streaming and future cache

**Outcome:** Efficient streaming with reliable terminal-state recovery, and a
safe extension point for caching.

- Send incremental or coalesced updates instead of repeatedly publishing the
  full accumulated Answer. Align both client stream-handling paths.
- Authenticate before streaming, add heartbeats and bounded terminal-state
  checks, and recover the final Answer from PostgreSQL after disconnection.
- Keep Pub/Sub initially; a durable event log is a separate decision if
  intermediate-event replay becomes necessary.
- Define a Redis cache boundary, but implement answer caching only after
  ownership and version invalidation are sound. Keys must include owner,
  relevant conversation context, knowledge-base version, and model/retrieval
  configuration as appropriate. Never treat question text alone as a safe key.
- Decide separately whether to cache embeddings, retrieval results, or full
  Answers; each has different sensitivity and invalidation requirements.

**Acceptance:** A missed terminal event cannot leave the client waiting
indefinitely; updates avoid repeated full-answer payloads; a future cache
cannot bypass ownership or lifecycle checks.

### 7. Deployment and operations

**Outcome:** Independently configurable API and workers with manual recovery.

- Harden credentials and network access; keep internal services private.
- Run migrations as a coordinated deployment step, not concurrently from
  multiple API replicas.
- Provide shared document storage if processes span hosts. Define persistence
  and recovery for the selected broker and Redis.
- Back up PostgreSQL, Qdrant, and document storage; document restoration and
  validate that restored state is mutually consistent.
- Instrument queue depth and age, rejections, job attempts, provider waits and
  throttling, database pool waits, streaming health, and end-to-end latency.

**Acceptance:** Operators can restore from a short outage and identify stuck
work. Automatic failover is not required for this phase.

### 8. Final realistic load test

From a separate machine, simulate the actual endpoint mix and conversation
patterns, including concurrent ingestion. Run the stated peak for 10 minutes
and measure completed Answers, end-to-end latency distribution, failures,
rejections, queue age, provider usage, and infrastructure saturation.
Measure the 95% one-minute target and agree on an acceptable rejection/error
rate before declaring the target met. Investigate bottlenecks based on observations; no component
replacement or capacity claim is justified by request acceptance alone.

## Dependencies and implementation gates

1. Establish ownership and the demo-data migration before private-account
   rollout; real authentication remains a separate required launch gate.
2. Validate FastStream against the RabbitMQ delivery and recovery requirements
   before final worker-library selection. The durable dispatch and idempotency
   design applies regardless of choice.
3. Coordinate job recovery with publication fencing before enabling retries
   or scaling ingestion workers.
4. Admission, worker limits, and provider reservations must be designed
   together; an outbox must not bypass admission or accumulate without bound.
5. Add phase-specific unit and integration coverage as work lands. Security,
   failure-injection, and restore checks are not postponed to the final load
   test. Observe the repository's pre-commit checks for implementation changes.

## Open decisions

- Login method, session security, account lifecycle, and final assignment of
  the current demo owner's data.
- Validate FastStream with RabbitMQ and finalize the worker library.
- Error/rejection budget and initial queue bound. The
  one-minute performance target and short queue are not a guarantee that all
  offered peak traffic can be accepted.
- Scope of the pending development reset when data belongs to users.
- Provider quotas, model choices, hardware, and deployment topology.
- Cache types, retention, invalidation, and external-provider privacy policy.

## Investigation basis

This plan follows a static review of the current code, not a load test or
security audit. Key starting points are `server/app/worker.py`,
`server/app/api/routes/threads.py`, `server/app/api/routes/documents.py`,
`server/app/application/ingestion/pipeline.py`,
`server/app/application/query_pipeline/`, `server/app/infrastructure/ai/`,
`server/app/infrastructure/qdrant/client.py`, and `docker-compose.yml`.
