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
latency. `--completion-timeout` is a total monotonic deadline for opening and
reading the SSE stream; heartbeat traffic does not extend it. It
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
Live runs authenticate by posting `EVIDENTRAG_USERNAME` and
`EVIDENTRAG_PASSWORD` environment variables to `/api/v1/auth/login`; the server's
`evidentrag_session` cookie is retained in memory and reused for both Query POST
and SSE GET requests. Do not put credentials in command-line arguments. The
harness never prints credentials, cookie values, or login response bodies. Set
`--origin` to an HTTP(S) origin configured in the server's allowed-origin list
(for example `--origin https://app.example.test`); it defaults to `--target`.
Origin is sent on login, submission, and SSE requests. Dry runs do not inspect
credentials or make network requests; live runs still require
`--confirm-live-load`.
The login endpoint's redirects are rejected; credentials are never forwarded
to a redirect destination. SSE uses a direct HTTP(S) connection so it can enforce
the total completion deadline. If the configured HTTP(S) proxy would handle the
target, the harness fails before login rather than silently bypassing the proxy.
Run only against a target reachable directly, or configure a proxy bypass for
that target when direct access is explicitly allowed; this harness does not
support proxy-routed SSE.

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
