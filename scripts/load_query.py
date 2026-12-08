"""Opt-in, bounded Query-submission load generator (not a completion benchmark)."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import time
import urllib.error
import urllib.request

API_PREFIX = "/api/v1/threads"


def submit(target: str, content: str, token: str | None, timeout: float, completion_timeout: float) -> tuple[int | None, float, str | None, float | None]:
    headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})}
    request = urllib.request.Request(
        target.rstrip("/") + API_PREFIX,
        data=json.dumps({"content": content}).encode(),
        headers=headers,
        method="POST",
    )
    started = time.monotonic()
    status = None
    submission_latency = None
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            body = json.loads(response.read())
            submission_latency = time.monotonic() - started
            thread_id = body["thread"]["id"]
            message_id = body["assistant_message"]["id"]
        events = urllib.request.Request(
            f"{target.rstrip('/')}{API_PREFIX}/{thread_id}/messages/{message_id}/events",
            headers=headers,
        )
        with urllib.request.urlopen(events, timeout=completion_timeout) as stream:
            event_name = None
            data_lines = []
            for line in stream:
                line = line.strip()
                if line.startswith(b"event:"):
                    event_name = line[6:].strip().decode()
                elif line.startswith(b"data:"):
                    data_lines.append(line[5:].strip().decode())
                elif not line and event_name in {"done", "error"}:
                    elapsed = time.monotonic() - started
                    if event_name == "error":
                        return status, submission_latency, "SSE error event", elapsed
                    try:
                        result = json.loads("\n".join(data_lines))
                    except json.JSONDecodeError:
                        result = {}
                    if (
                        not isinstance(result, dict)
                        or result.get("error") is not False
                        or result.get("cancelled") is True
                        or result.get("thread_id") != thread_id
                        or result.get("message_id") != message_id
                    ):
                        return status, submission_latency, "Terminal Query payload is invalid, failed, cancelled, or mismatched", elapsed
                    return status, submission_latency, None, elapsed
                elif not line:
                    event_name = None
                    data_lines = []
        return status, submission_latency, "SSE closed before terminal event", None
    except urllib.error.HTTPError as error:
        return status or error.code, submission_latency or (time.monotonic() - started), f"HTTP {error.code}", None
    except Exception as error:  # noqa: BLE001 - report transport failures in the summary
        return status, submission_latency or (time.monotonic() - started), type(error).__name__, None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True, help="Explicit API origin, e.g. http://localhost:8000")
    parser.add_argument("--rate", type=float, default=1.0, help="Offered submissions per second (default: 1)")
    parser.add_argument("--duration", type=float, default=10.0, help="Run duration in seconds (default: 10)")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument("--completion-timeout", type=float, default=120.0, help="Maximum time to await terminal SSE event")
    parser.add_argument("--max-in-flight", type=int, default=10)
    parser.add_argument("--confirm-live-load", action="store_true", help="Required before sending any request")
    parser.add_argument("--dry-run", action="store_true", help="Print configuration without making requests")
    args = parser.parse_args()
    if args.rate <= 0 or args.duration <= 0 or args.timeout <= 0 or args.completion_timeout <= 0 or args.max_in_flight <= 0:
        parser.error("rate, duration, timeout, completion-timeout, and max-in-flight must be positive")
    if not args.dry_run and not args.confirm_live_load:
        parser.error("live requests require --confirm-live-load")
    print(json.dumps({"target": args.target, "endpoint": API_PREFIX, "rate": args.rate,
                      "duration_seconds": args.duration, "max_in_flight": args.max_in_flight,
                      "completion_timeout_seconds": args.completion_timeout, "dry_run": args.dry_run}))
    if args.dry_run:
        return 0

    token = os.environ.get("EVIDENTRAG_BEARER_TOKEN")
    stop_at = time.monotonic() + args.duration
    start = time.monotonic()
    results: list[tuple[int | None, float, str | None, float | None]] = []
    def collect(future: concurrent.futures.Future) -> None:
        results.append(future.result())

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.max_in_flight) as pool:
        pending: set[concurrent.futures.Future] = set()
        scheduled_ticks = int(args.rate * args.duration + 0.999999999)
        attempted = 0
        cap_saturated_ticks = 0
        missed_schedule_ticks = 0
        tick = 0
        while tick < scheduled_ticks:
            due = start + tick / args.rate
            delay = due - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            now = time.monotonic()
            if now >= stop_at:
                missed_schedule_ticks += scheduled_ticks - tick
                break
            # Never catch up by bursting: any tick already a full interval late
            # is counted as missed, then generation resumes at the current slot.
            late_ticks = int((now - due) * args.rate)
            if late_ticks > 0:
                missed = min(late_ticks, scheduled_ticks - tick)
                missed_schedule_ticks += missed
                tick += missed
                if tick >= scheduled_ticks:
                    break
                due = start + tick / args.rate
                if time.monotonic() < due:
                    time.sleep(due - time.monotonic())
            finished = {future for future in pending if future.done()}
            pending -= finished
            for future in finished:
                collect(future)
            if len(pending) >= args.max_in_flight:
                cap_saturated_ticks += 1
            else:
                pending.add(pool.submit(submit, args.target, f"Load-test query {tick}", token, args.timeout, args.completion_timeout))
                attempted += 1
            tick += 1
        generation_ended = min(time.monotonic(), stop_at)
        for future in concurrent.futures.as_completed(pending):
            collect(future)
    accepted = sum(status is not None and 200 <= status < 300 for status, _, _, _ in results)
    rejected = sum(status is not None and status >= 400 for status, _, _, _ in results)
    errors = sum(status is None for status, _, _, _ in results)
    latencies = sorted(duration for _, duration, _, _ in results)
    completion_latencies = sorted(duration for _, _, _, duration in results if duration is not None)
    successful_completions = sum(
        status is not None and 200 <= status < 300 and error is None and completion is not None
        for status, _, error, completion in results
    )
    completion_failures = sum(
        status is not None and 200 <= status < 300 and error is not None
        for status, _, error, _ in results
    )
    percentile = lambda p: latencies[min(int((len(latencies) - 1) * p), len(latencies) - 1)] if latencies else None
    generation_duration = max(generation_ended - start, 0)
    print(json.dumps({"scheduled_ticks": scheduled_ticks, "attempted_requests": attempted,
                      "actual_submission_rate_per_second": attempted / generation_duration if generation_duration else 0,
                      "generation_duration_seconds": generation_duration,
                      "cap_saturated_ticks": cap_saturated_ticks,
                      "missed_schedule_ticks": missed_schedule_ticks,
                      "responses_observed": len(results), "accepted": accepted, "rejected": rejected,
                      "transport_errors": errors, "submission_latency_seconds": {
                          "p50": percentile(.50), "p95": percentile(.95), "max": max(latencies, default=None)},
                      "terminal_sse_events": len(completion_latencies),
                      "successful_completions": successful_completions,
                      "completion_errors_or_timeouts": accepted - successful_completions,
                      "terminal_query_failures": completion_failures,
                      "completion_latency_seconds": {
                          "p50": completion_latencies[len(completion_latencies) // 2] if completion_latencies else None,
                          "p95": completion_latencies[min(int((len(completion_latencies) - 1) * .95), len(completion_latencies) - 1)] if completion_latencies else None,
                          "max": max(completion_latencies, default=None)},
                      "queue_age": None,
                      "note": "Completion is time to terminal SSE event, including submission; queue age requires server-side telemetry."}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
