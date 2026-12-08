# Query submission load harness

`uv run python scripts/load_query.py --target http://127.0.0.1:8000 --dry-run`
prints the planned endpoint and safe defaults without connecting. Live requests
require both an explicit target and `--confirm-live-load`; the default is only
1 submission/second for 10 seconds, with at most 10 requests in flight. Tune
`--rate`, `--duration`, and `--max-in-flight` only against a disposable,
approved environment. Never aim the planned 50/s for 10 minutes at an existing
deployment without explicit operator approval and capacity/provider quotas.

The harness posts unique new conversations to `POST /api/v1/threads` using the
Query submission API, then follows `GET /api/v1/threads/{thread_id}/messages/{assistant_message_id}/events`
and records time to a terminal SSE event separately from submission-response
latency. `--completion-timeout` bounds each SSE connection's read timeout. It
reports accepted 2xx submissions, HTTP rejections, transport/completion errors,
submission latency, and terminal-event completion latency. This is completion
of a `done` event, not an independent verification of Answer quality or provider
usage: a successful terminal payload must be valid JSON with explicit
`"error": false`, must not be cancelled, and must echo the submitted
`thread_id` and `message_id`. The harness is an open-loop
schedule with no catch-up bursts. If `--max-in-flight` is saturated, it drops
that scheduled tick rather than delaying/replaying it. Output reports scheduled
ticks, attempted request count, actual submissions/second, cap-saturated ticks,
and missed scheduling ticks; offered `--rate` is not actual throughput. Queue
age is not returned by the public API and is not measurable here.
A future authenticated deployment can provide `EVIDENTRAG_BEARER_TOKEN`; no
credential is accepted on the command line or printed. The current development
identity seam may not require authentication.

The final realistic test remains an operator-run acceptance exercise from a
separate machine after production-like topology, authentication, dashboards and
provider quota are ready. Include the actual query/conversation mix and
concurrent ingestion; collect completed Answers, end-to-end latency, rejection
and error rates, queue age, provider usage, and infrastructure saturation from
server/worker/provider and infrastructure telemetry. Queue age, provider usage,
and infrastructure saturation are still missing from this client harness and
must be instrumented/collected elsewhere. Agree on error/rejection budgets
first. Do not treat submission acceptance or SSE timing alone as throughput or
capacity evidence.
