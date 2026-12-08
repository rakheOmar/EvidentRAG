# Durable dispatch cutover and ARQ retirement runbook

**Status: procedure for planning, not authorization to cut over.** The
production queue and database state have not been inspected or verified. Do
not remove ARQ or delete queue data until the gates below are met and the
operator explicitly approves each destructive or irreversible action.

## What is running today

- Compose now defaults API producers to durable Query and ingestion dispatch
  and runs the standalone RabbitMQ consumer/scheduler (`python -m app.worker`).
  The legacy ARQ code/dependency remains available for explicitly configured
  rollback and queue inventory. This Compose change is not a production cutover
  or evidence about deployed configuration.
- `docker-compose.dev.yml` and the production Compose definition include
  RabbitMQ with a persistent data volume. These files do not establish the
  deployed topology or production backup/restore policy.
- Development Compose uses an explicitly provisioned non-guest RabbitMQ
  account (`evidentrag_dev`) with the same local-only development credential in
  the broker and API URL. RabbitMQ's `RABBITMQ_DEFAULT_*` variables initialize
  new data volumes only: for an existing dev volume, create/update that account
  with `rabbitmqctl` and grant permissions before starting the API/worker; do
  not delete the volume to apply credentials.
- Production Compose deliberately fails interpolation unless `POSTGRES_USER`,
  `POSTGRES_PASSWORD`, `RABBITMQ_USER`, `RABBITMQ_PASSWORD`, and `RABBITMQ_URL`
  are supplied by the deployment environment (for example, its protected
  Compose `.env` or exported environment; do not commit them). `RABBITMQ_URL`
  must point to the deployed broker and use percent-encoded username/password
  components that match the separate RabbitMQ container credentials. Compose
  interpolation does not URL-encode credentials. Choose credentials that avoid
  URL-reserved characters or percent-encode them before constructing the URL.
  Never use the development credentials in production.
- `DURABLE_QUERY_DISPATCH` and `DURABLE_INGESTION_DISPATCH` default to false.
  The API starts the outbox dispatcher if either is true. Query and document
  routes otherwise enqueue through the ARQ Redis handle. The ARQ worker also
  owns `cleanup_deleted_documents` (03:00 UTC) and
  `reconcile_document_eligibility` (hourly); durable job-lease reconciliation
  is enabled when either durable flag is enabled. Removing the worker before
  moving/verifying those scheduled duties loses their execution owner.
- PostgreSQL `job_records` and `outbox_events` are authoritative for durable
  work. RabbitMQ delivery is at-least-once. ARQ job/results are separate and
  cannot be assumed represented in those tables.
- Migration history in `server/migrations/versions/` includes the transactional
  outbox (`20261206_06`), job records (`20261206_07`), retry lifecycle
  (`20261206_08`), and later lifecycle changes. Verify the deployed Alembic
  revision; this list is not a migration instruction.

## Preconditions / stop gate

Do not begin until all of these are evidenced in the target environment:

1. Both durable flags, their consumer configuration, deployment replicas,
   secrets, broker topology and rollback image/configuration are known. Check
   the effective settings on every API and worker instance; do not infer them
   from a local `.env` or Compose file.
2. Durable ingestion and Query, lease/retry/exhaustion recovery, outbox retry,
   duplicate delivery and worker crash/recovery have passed the agreed
   production-equivalent checks. Required cron duties have a named owner and
   monitored schedule independent of ARQ.
3. Backups and restore have been tested. There is an agreed outage window,
   operator, acceptance criteria, monitoring, and explicit decision-maker for
   handling any unclassifiable or stuck work.
4. Confirm the application version contains compatibility for the entire
   cutover and rollback window. No process may dispatch the same workload to
   ARQ and the durable broker simultaneously.

If any condition is unknown, stop and resolve it. Do not treat this runbook or
an empty local queue as evidence about production.

## Required RabbitMQ application-connectivity gate

The Compose RabbitMQ `rabbitmq-diagnostics ping` healthcheck only confirms that
the broker node responds. The API `/health` endpoint checks PostgreSQL, Qdrant,
and Redis; it does **not** check RabbitMQ. Neither check proves that an
application can authenticate to the configured virtual host or use the
application exchanges and queues. API lifespan also logs
`outbox_dispatch_unavailable` and continues if its initial publisher connection
fails, so an API container being up is not proof of broker readiness.

Before enabling submissions, verify using each deployed API and worker
replica's actual runtime/network and its resolved application configuration
(including the effective `RABBITMQ_URL` without printing or recording that
secret):

1. Confirm the API replica's durable flags and `RABBITMQ_JOB_EXCHANGE` match
   the intended deployment. Its startup must report the outbox dispatcher
   started and show no `outbox_dispatch_unavailable` event. This proves initial
   connection/authentication, not publish permission.
2. Confirm each durable worker replica starts its RabbitMQ broker successfully
   and registers the expected durable Query/ingestion consumers without
   authentication, vhost, exchange/queue declaration, or binding errors. Worker
   startup failure is fatal; retain its startup logs as evidence. This verifies
   its configured network path and consumer-side permissions.
3. While submissions remain gated except for an explicitly approved canary,
   submit one controlled Query and one ingestion job through the actual API
   replicas. Verify each accepted job's outbox event is dispatched, the
   expected worker consumes it, and the job reaches its expected terminal
   state. This is the required proof of API publish permission and end-to-end
   worker consumption with the effective application credentials and vhost.
   Use observed job/event IDs to correlate records; do not send a synthetic
   message directly to a production exchange, since it could be consumed as
   ordinary work.

Run the canaries only in the approved pre-cutover window and account for their
effects as real accepted work. If the deployment cannot target/identify each
replica, cannot safely perform these canaries, or lacks the evidence above, stop
the cutover and resolve that gap. Redact URLs, passwords, and other secrets from
logs/change records. A successful broker-node ping, container health, or
`/health` response is not a substitute for this gate.

## Read-only inventory (before changing traffic)

Capture timestamp, environment, deployment/image identifiers, effective flag
values, replica counts, database migration revision, Redis endpoint/database,
RabbitMQ vhost, and command output in the change record. Use approved
credentials and the deployment's actual Compose/project names. The following
are examples using this repository's development Compose file, not production
deployment commands:

```powershell
docker compose -f docker-compose.dev.yml ps
docker compose -f docker-compose.dev.yml exec postgres psql -U evidentrag -d evidentrag -c "SELECT version_num FROM alembic_version"
docker compose -f docker-compose.dev.yml exec postgres psql -U evidentrag -d evidentrag -c "SELECT job_type,status,count(*) FROM job_records GROUP BY job_type,status ORDER BY job_type,status"
docker compose -f docker-compose.dev.yml exec postgres psql -U evidentrag -d evidentrag -c "SELECT count(*) FILTER (WHERE dispatched_at IS NULL AND failed_at IS NULL) AS pending, count(*) FILTER (WHERE failed_at IS NOT NULL) AS failed, count(*) FILTER (WHERE lease_until < now() AND dispatched_at IS NULL AND failed_at IS NULL) AS expired_pending_lease FROM outbox_events"
```

Use the repository's supported failed-outbox listing command (read-only):

```powershell
cd server
uv run python -m app.infrastructure.db.outbox_recovery list --limit 50
```

This CLI connects using the database settings resolved by the application's
normal configuration; it does not discover or attach to a Compose database.
Before running it, verify which environment/configuration source the shell will
use and that its resolved database endpoint is reachable. If using the local
development database, inspect `docker compose -f docker-compose.dev.yml ps`
and the repository's actual database configuration, then run the command from
the environment that has those settings and network access. Do not copy guessed
credentials, URLs, or hostnames into the shell. A connection error (including
`ConnectionRefusedError`) means the inventory is incomplete: stop and resolve
the environment/connectivity issue; do not treat it as an empty failed-event
list. Do not proceed to state-changing recovery.

If the database has more than one schema, set/verify the deployment's search
path before using these unqualified table names. The CLI listing is paginated;
record the total or continue inspection until the whole population is
accounted for. Its `recover` subcommand changes state and is not part of
inventory.

For Redis/ARQ inventory, first identify the exact Redis endpoint, DB index,
prefix, and ARQ version from the live worker configuration. Use Redis
read-only inspection only (for example `redis-cli -n <db> --scan` followed by
`TYPE`, `LLEN`, `ZCARD`, or `GET` on observed keys). ARQ commonly stores queue,
job, and result records in Redis, but formats and registries are version-
dependent; do not assume a key pattern or decode/modify serialized job data
without confirming it against the deployed ARQ version. `SCAN` is incremental,
not an atomic snapshot. Record queue length, queued job IDs, in-progress
workers/jobs, deferred/retry jobs, and retained results using the deployed
version's supported inspection facilities. Do not use `FLUSH*`, `DEL`, `UNLINK`,
`LPOP`, `XDEL`, or direct writes during inspection.

For RabbitMQ, record vhost, exchanges, queues, bindings, durable flags, ready
and unacknowledged message counts, consumers, and dead-letter queues using the
deployed management/CLI tooling. Do not purge queues. Reconcile observed
messages with database job/outbox IDs where supported; broker counts alone do
not establish completion.

## Controlled cutover ordering

1. **Freeze and inventory.** Announce the write freeze/window. Stop or gate new
   Query and ingestion submissions at the API/load balancer; confirm no
   alternate API replicas or producers remain. Continue serving reads if safe.
   Do not stop Redis, PostgreSQL, or RabbitMQ.
2. **Drain ARQ.** Keep the old ARQ worker alive while queued, deferred, and
   running ARQ work drains. Observe until the deployed ARQ inspection shows no
   queued/running/deferred work and application-level jobs are terminal or
   otherwise explicitly accounted for. Track in-flight provider operations
   separately. If drain stalls or a job cannot be classified, stop the
   procedure and escalate; do not delete it or mark it complete.
3. **Start durable consumers before durable producers.** Deploy and health-check
   the durable Query/ingestion consumer(s) and RabbitMQ topology while
   submissions remain gated. Confirm consumer counts and queue bindings. The
   outbox dispatcher starts with the API when either durable flag is enabled;
   there is no independently configurable dispatcher role in the current
   settings. Therefore, enabling a durable flag on API replicas also changes
   producer routing, even while traffic is gated. Keep all submissions gated
   throughout this configuration transition, enable the approved durable mode
   on every relevant API replica, and verify effective settings, dispatcher
   connectivity/health, and consumer readiness before accepting traffic.
4. **Canary with submissions still controlled.** Once routing and dispatcher
   health are verified, issue only the explicitly approved controlled Query
   and ingestion canaries. Check PostgreSQL job state, outbox dispatch,
   RabbitMQ delivery/acknowledgment, worker result, and user-visible terminal
   state. If gating cannot reliably prevent all producers from submitting,
   stop; do not toggle the flags in a live mixed-producer window.
5. **Resume traffic gradually.** Monitor pending/failed outbox events, queued
   and running `job_records`, expired leases, RabbitMQ ready/unacked/DLQ counts,
   worker errors, latency, API rejections, and document publication/current
   version invariants. Keep ARQ worker installed but idle during the agreed
   observation period; it must not consume durable messages or receive new
   durable-mode submissions.
6. **Close the window only after reconciliation.** Account for every old ARQ
   job, every accepted durable job, retries, and scheduled duties. Record
   evidence and operator approval before removing any compatibility path.

Do not declare success solely because a queue length is zero: include running
work, deferred/retry jobs, unacknowledged broker deliveries, failed outbox
rows, and non-terminal database jobs.

## Rollback

Rollback is a traffic/configuration decision, not a queue purge. Gate all new
submissions first and keep the API replicas on durable settings while draining
and reconciling every accepted durable job, outbox event, broker delivery, and
in-flight operation. Do not disable either durable flag or stop the durable
consumers/dispatcher during this drain: the same flags select API producer
routing and start the API outbox dispatcher. Confirm durable work is terminal
or otherwise explicitly accounted for, with no pending dispatch or
unacknowledged delivery, before considering ARQ resumption. A durable job may
already have committed effects or be `queued`/`running`; sending it to ARQ as
well can execute it twice. Never blindly replay durable jobs into ARQ or reset
their database state.

Only after accepted durable work is safe (or an independently deployed,
role-specific durable dispatcher/consumer arrangement has been proven for this
exact release and topology) may an approved operator change producer routing
back to ARQ. Under the current shared-role settings, switching the API flags
back to false also stops the API-started outbox dispatcher; it is **not** a
way to keep draining durable jobs while routing new submissions to ARQ. Thus,
if any accepted durable work remains, keep submissions gated and repair/finish
the durable path. Do not resume ARQ submissions concurrently with durable
draining unless role separation has been independently proven and prevents a
submission from reaching both systems. The current implementation does not
migrate accepted durable jobs to ARQ.

Classify every non-terminal durable job and its related outbox event using the
application lifecycle and supported recovery tooling. The supported
`app.infrastructure.db.outbox_recovery recover` command can reset one observed
definitive failed outbox event after the broker problem is fixed; confirm its
event ID, `failed_at`, and `retry_count` from the listing, and follow its help
output. It is not a job replay, does not start a dispatcher, and must not be
used to clear failures indiscriminately. Do not issue ad hoc SQL updates,
terminalize accepted work, or delete broker messages as rollback shortcuts.

## ARQ dependency removal gates

Remove ARQ code, dependency, Redis queue access, Compose worker service, and
related configuration only when all are true:

- production-equivalent durable Query **and** ingestion cutover and rollback
  have been exercised and signed off;
- inventory and drain procedure is tested on representative ARQ queues,
  including queued, running, deferred/retry, and retained-result cases;
- scheduled cleanup and eligibility reconciliation have verified replacement
  ownership, monitoring, and failure recovery;
- no supported deployment or API route uses ARQ fallback; dependencies and
  Compose definitions are updated together;
- operators have retained the required ARQ version/tools for the agreed
  rollback/retention period, and have explicitly approved eventual removal.

Only after those gates and explicit approval may an operator separately decide
whether old ARQ Redis records are eligible for deletion. There is no queue
purge command in this procedure. Retention, production topology, ARQ inventory
mechanism, replacement cron owner/schedule, rollback traffic policy, and
operator approval authority remain unresolved policy decisions until recorded
for the target deployment.
