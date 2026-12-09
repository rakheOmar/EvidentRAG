import { TextMessagePartProvider } from "@assistant-ui/react";
import { Profiler, useEffect, useLayoutEffect, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { MarkdownText } from "@/components/assistant-ui/markdown-text";
import { createPacedSnapshot, type PacedSnapshot } from "@/lib/paced-snapshot";
import { createStreamBatcher, type StreamBatcher } from "@/lib/stream-batcher";

type Mode = "direct" | "paced";

type HeapSnapshot = {
	usedJSHeapSize: number;
};

type MemoryPerformance = Performance & { memory?: HeapSnapshot };

type Measurement = {
	mode: Mode;
	startedAt: string;
	userAgent: string;
	parameters: {
		documentChars: number;
		chunkChars: number;
		eventIntervalMs: number;
	};
	timeToFirstVisibleDomFrameMs: number | null;
	commitCount: number;
	renderDurationMs: { total: number; p95: number; max: number };
	eventToCommitLatencyMs: {
		p50: number | null;
		p95: number | null;
		max: number | null;
	};
	frames: {
		count: number;
		over32ms: number;
		p95IntervalMs: number | null;
		maxIntervalMs: number | null;
	};
	jsHeap: {
		supported: boolean;
		beforeBytes: number | null;
		afterBytes: number | null;
		deltaBytes: number | null;
	};
	finalCommittedSourceExact: boolean;
};

const markdownBlock =
	"## Streaming benchmark section\n\n" +
	"This synthetic paragraph exercises **emphasis**, inline `code`, and [links](https://example.com). It is deliberately repeated to produce a stable Markdown workload.\n\n" +
	"- A list item with enough text to wrap at common viewport widths.\n" +
	"- Another item with *italic* and **bold** formatting.\n\n" +
	"```typescript\n" +
	"export function answer(value: number): string {\n" +
	"  return `result-${value}`;\n" +
	"}\n" +
	"```\n\n";

const percentile = (values: number[], fraction: number) => {
	if (values.length === 0) return null;
	const ordered = [...values].sort((a, b) => a - b);
	return ordered[
		Math.min(ordered.length - 1, Math.ceil(ordered.length * fraction) - 1)
	];
};

const heapSnapshot = () => {
	const memory = (performance as MemoryPerformance).memory;
	return memory
		? {
				usedJSHeapSize: memory.usedJSHeapSize,
			}
		: null;
};

export function StreamingHarness() {
	const [mode, setMode] = useState<Mode>("direct");
	const [documentChars, setDocumentChars] = useState(12_000);
	const [chunkChars, setChunkChars] = useState(48);
	const [eventIntervalMs, setEventIntervalMs] = useState(8);
	const [content, setContent] = useState("");
	const [running, setRunning] = useState(false);
	const [measurement, setMeasurement] = useState<Measurement | null>(null);
	const outputRef = useRef<HTMLDivElement>(null);
	const renderedSourceRef = useRef("");
	const latestReceiveRef = useRef<number | null>(null);
	const measuredReceiveRef = useRef<number | null>(null);
	const firstVisibleRef = useRef<number | null>(null);
	const commitDurationsRef = useRef<number[]>([]);
	const latenciesRef = useRef<number[]>([]);
	const frameIntervalsRef = useRef<number[]>([]);
	const frameTimeRef = useRef<number | null>(null);
	const runCompleteRef = useRef(false);
	const intervalRef = useRef<number | null>(null);
	const frameRef = useRef<number | null>(null);
	const batcherRef = useRef<StreamBatcher<string> | null>(null);
	const pacerRef = useRef<PacedSnapshot | null>(null);

	useLayoutEffect(() => {
		renderedSourceRef.current = content;
	}, [content]);

	useEffect(
		() => () => {
			if (intervalRef.current !== null)
				window.clearInterval(intervalRef.current);
			if (frameRef.current !== null)
				window.cancelAnimationFrame(frameRef.current);
			batcherRef.current?.cancel();
			pacerRef.current?.cancel();
			intervalRef.current = null;
			frameRef.current = null;
			batcherRef.current = null;
			pacerRef.current = null;
		},
		[],
	);

	const onRender = (
		_id: string,
		_phase: "mount" | "update" | "nested-update",
		actualDuration: number,
		_baseDuration: number,
		_startTime: number,
		commitTime: number,
	) => {
		const receivedAt = latestReceiveRef.current;
		if (receivedAt === null || receivedAt === measuredReceiveRef.current)
			return;
		measuredReceiveRef.current = receivedAt;
		commitDurationsRef.current.push(actualDuration);
		latenciesRef.current.push(Math.max(0, commitTime - receivedAt));
	};

	const start = () => {
		if (running) return;
		const measuredDocumentChars = Math.min(
			100_000,
			Math.max(2_000, Math.trunc(documentChars || 12_000)),
		);
		const measuredChunkChars = Math.min(
			512,
			Math.max(8, Math.trunc(chunkChars || 48)),
		);
		const measuredEventIntervalMs = Math.min(
			100,
			Math.max(1, Math.trunc(eventIntervalMs || 8)),
		);
		const fullText = markdownBlock
			.repeat(Math.ceil(measuredDocumentChars / markdownBlock.length))
			.slice(0, measuredDocumentChars);
		let offset = 0;
		let pacer: ReturnType<typeof createPacedSnapshot> | undefined;
		const batcher =
			mode === "paced"
				? createStreamBatcher<string>((snapshots) => {
						for (const snapshot of snapshots) pacer?.receive(snapshot);
					})
				: undefined;
		batcherRef.current = batcher ?? null;

		latestReceiveRef.current = null;
		measuredReceiveRef.current = null;
		firstVisibleRef.current = null;
		commitDurationsRef.current = [];
		latenciesRef.current = [];
		frameIntervalsRef.current = [];
		frameTimeRef.current = null;
		runCompleteRef.current = false;
		flushSync(() => {
			setContent("");
			setMeasurement(null);
			setRunning(true);
		});
		const startedAt = performance.now();
		const startedAtWallClock = new Date().toISOString();
		const beforeHeap = heapSnapshot();

		if (mode === "paced") {
			pacer = createPacedSnapshot((text) => setContent(text));
			pacerRef.current = pacer;
		}

		const complete = () => {
			if (intervalRef.current !== null)
				window.clearInterval(intervalRef.current);
			intervalRef.current = null;
			batcher?.flush();
			batcherRef.current = null;
			pacer?.finish();
			pacerRef.current = null;
			runCompleteRef.current = true;
		};

		const finishMeasurement = () => {
			const afterHeap = heapSnapshot();
			const durations = commitDurationsRef.current;
			const latencies = latenciesRef.current;
			const frames = frameIntervalsRef.current;
			setMeasurement({
				mode,
				startedAt: startedAtWallClock,
				userAgent: navigator.userAgent,
				parameters: {
					documentChars: measuredDocumentChars,
					chunkChars: measuredChunkChars,
					eventIntervalMs: measuredEventIntervalMs,
				},
				timeToFirstVisibleDomFrameMs: firstVisibleRef.current,
				commitCount: durations.length,
				renderDurationMs: {
					total: Number(
						durations.reduce((sum, value) => sum + value, 0).toFixed(2),
					),
					p95: Number((percentile(durations, 0.95) ?? 0).toFixed(2)),
					max: Number(Math.max(0, ...durations).toFixed(2)),
				},
				eventToCommitLatencyMs: {
					p50: percentile(latencies, 0.5),
					p95: percentile(latencies, 0.95),
					max: latencies.length ? Math.max(...latencies) : null,
				},
				frames: {
					count: frames.length,
					over32ms: frames.filter((interval) => interval > 32).length,
					p95IntervalMs: percentile(frames, 0.95),
					maxIntervalMs: frames.length ? Math.max(...frames) : null,
				},
				jsHeap: {
					supported: beforeHeap !== null && afterHeap !== null,
					beforeBytes: beforeHeap?.usedJSHeapSize ?? null,
					afterBytes: afterHeap?.usedJSHeapSize ?? null,
					deltaBytes:
						beforeHeap && afterHeap
							? afterHeap.usedJSHeapSize - beforeHeap.usedJSHeapSize
							: null,
				},
				finalCommittedSourceExact: renderedSourceRef.current === fullText,
			});
			setRunning(false);
		};

		const sampleFrame = (now: number) => {
			frameRef.current = null;
			const previous = frameTimeRef.current;
			if (previous !== null) frameIntervalsRef.current.push(now - previous);
			frameTimeRef.current = now;
			if (
				firstVisibleRef.current === null &&
				outputRef.current?.textContent?.trim()
			) {
				firstVisibleRef.current = now - startedAt;
			}
			if (runCompleteRef.current) {
				finishMeasurement();
				return;
			}
			frameRef.current = window.requestAnimationFrame(sampleFrame);
		};

		frameRef.current = window.requestAnimationFrame(sampleFrame);
		intervalRef.current = window.setInterval(() => {
			offset = Math.min(fullText.length, offset + measuredChunkChars);
			const receivedAt = performance.now();
			latestReceiveRef.current = receivedAt;
			const snapshot = fullText.slice(0, offset);
			if (batcher) batcher.push(snapshot, "content_parts");
			else setContent(snapshot);
			if (offset === fullText.length) {
				complete();
				if (frameRef.current !== null)
					window.cancelAnimationFrame(frameRef.current);
				frameRef.current = window.requestAnimationFrame(sampleFrame);
			}
		}, measuredEventIntervalMs);
	};

	const download = () => {
		if (!measurement) return;
		const file = new Blob([JSON.stringify(measurement, null, 2)], {
			type: "application/json",
		});
		const url = URL.createObjectURL(file);
		const anchor = document.createElement("a");
		anchor.href = url;
		anchor.download = `streaming-${measurement.mode}-${Date.now()}.json`;
		anchor.click();
		URL.revokeObjectURL(url);
	};

	return (
		<main
			style={{
				fontFamily: "system-ui, sans-serif",
				margin: "2rem auto",
				maxWidth: 960,
				padding: "0 1rem",
			}}
		>
			<h1>Streaming render measurement</h1>
			<p>
				Synthetic full Markdown snapshots are rendered with the application’s
				Markdown component. Compare direct updates with the current paced
				pipeline.
			</p>
			<div
				style={{
					display: "flex",
					flexWrap: "wrap",
					gap: "1rem",
					alignItems: "end",
				}}
			>
				<label>
					Mode
					<select
						disabled={running}
						onChange={(event) => setMode(event.target.value as Mode)}
						value={mode}
					>
						<option value="direct">Direct control</option>
						<option value="paced">Batch + pace</option>
					</select>
				</label>
				<label>
					Document characters
					<input
						disabled={running}
						max={100_000}
						min={2_000}
						onChange={(event) => setDocumentChars(Number(event.target.value))}
						step={2_000}
						type="number"
						value={documentChars}
					/>
				</label>
				<label>
					Snapshot chunk characters
					<input
						disabled={running}
						max={512}
						min={8}
						onChange={(event) => setChunkChars(Number(event.target.value))}
						step={8}
						type="number"
						value={chunkChars}
					/>
				</label>
				<label>
					Event interval ms
					<input
						disabled={running}
						max={100}
						min={1}
						onChange={(event) => setEventIntervalMs(Number(event.target.value))}
						type="number"
						value={eventIntervalMs}
					/>
				</label>
				<button disabled={running} onClick={start} type="button">
					{running ? "Measuring…" : `Run ${mode}`}
				</button>
				{measurement && (
					<button onClick={download} type="button">
						Download JSON
					</button>
				)}
			</div>
			<p>
				Use the same browser, viewport, parameters, and tab state for both
				modes. Keep the tab foregrounded.
			</p>
			{measurement && (
				<pre
					style={{ overflow: "auto", padding: "1rem", background: "#f3f4f6" }}
				>
					{JSON.stringify(measurement, null, 2)}
				</pre>
			)}
			<section
				style={{
					border: "1px solid #d1d5db",
					marginTop: "2rem",
					padding: "1rem",
				}}
			>
				<h2>Rendered stream</h2>
				<div ref={outputRef}>
					<Profiler id="streaming-harness" onRender={onRender}>
						<TextMessagePartProvider isRunning text={content}>
							<MarkdownText />
						</TextMessagePartProvider>
					</Profiler>
				</div>
			</section>
		</main>
	);
}
