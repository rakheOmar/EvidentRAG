# Streaming render measurement

This opt-in browser harness compares direct rendering with the client’s current
stream batching and text pacing. It feeds deterministic, growing full Markdown
snapshots into the same `MarkdownText` component used by the chat UI. It does
not send network requests or report production telemetry.

## Run

From `client/`:

```powershell
bun run dev -- --host 127.0.0.1
```

Open `http://127.0.0.1:5173/perf/streaming.html`. Keep the tab foregrounded,
choose the same document size, chunk size, and event interval, then run both
“Direct control” and “Batch + pace”. Download each JSON result. Use the same
browser version, viewport, machine power profile, and idle conditions for
repeated comparisons; run one warm-up per mode, alternate modes, perform at
least five measured runs per mode, and compare medians.

For a code revision comparison, run the same harness against each revision in
separate worktrees with the same browser and parameters. Save the JSON results
outside the worktree before switching revisions. The direct mode is a control
within a revision, not a reconstruction of any historical implementation.

## Measures and limits

- First visible token is the first animation frame where rendered Markdown has
  non-empty DOM text; this is a frame-observed upper bound, not a paint-timing
  API measurement.
- Event-to-commit latency is measured from the latest synthetic snapshot
  received before a React Profiler commit to that commit. React may merge
  updates, so it is not per-network-event latency. Profiler's `commitTime` is
  compared with `performance.now()` at synthetic event delivery.
- Render duration is Profiler `actualDuration` for the Markdown subtree, which
  measures React render work, not the commit phase. The harness records at most
  one sample per distinct latest-received timestamp; its commit count is not a
  count of every React commit or every input event. These measures exclude
  browser layout, paint, and GPU time. Run both modes in the same Vite dev
  environment because development instrumentation affects absolute timings.
- Frame intervals are sampled with `requestAnimationFrame`; gaps over 32 ms are
  counted. Background throttling, browser scheduling, extensions, and machine
  load affect these measurements.
- Heap readings use the non-standard `performance.memory` API when exposed by
  the browser. Unsupported browsers return null values. Supported readings are
  whole-tab heap snapshots, are not forced-GC measurements, and cannot attribute
  memory to Markdown rendering.
- This harness uses a synthetic event schedule and Markdown workload. It does
  not measure server generation, network/SSE latency, reconnects, end-to-end
  application load, or actual user-perceived paint. Keep
  `finalCommittedSourceExact` true in every result; it compares the last text
  committed as the renderer's input with the fixture, not serialized DOM
  equivalence.
