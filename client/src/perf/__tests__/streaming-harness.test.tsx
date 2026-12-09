import {
	act,
	cleanup,
	fireEvent,
	render,
	screen,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { StreamingHarness } from "../streaming-harness";

const mocks = vi.hoisted(() => ({
	batcherCancel: vi.fn(),
	pacerCancel: vi.fn(),
	pacerFinishOverride: null as string | null,
}));

vi.mock("@/components/assistant-ui/markdown-text", () => ({
	MarkdownText: () => null,
}));

vi.mock("@/lib/stream-batcher", () => ({
	createStreamBatcher: vi.fn((apply: (values: readonly string[]) => void) => {
		let pending: string[] = [];
		return {
			push: (value: string) => pending.push(value),
			flush: () => {
				apply(pending);
				pending = [];
			},
			cancel: mocks.batcherCancel,
		};
	}),
}));

vi.mock("@/lib/paced-snapshot", () => ({
	createPacedSnapshot: vi.fn((update: (text: string) => void) => {
		let received = "";
		return {
			receive: (snapshot: string) => {
				received = snapshot;
				update(snapshot);
			},
			finish: () => update(mocks.pacerFinishOverride ?? received),
			cancel: mocks.pacerCancel,
		};
	}),
}));

const frames = new Map<number, FrameRequestCallback>();
let nextFrame = 0;
let cancelFrameSpy: ReturnType<typeof vi.fn>;

function prepareInputs(mode: "direct" | "paced") {
	fireEvent.change(screen.getByRole("combobox", { name: "Mode" }), {
		target: { value: mode },
	});
	fireEvent.change(
		screen.getByRole("spinbutton", { name: "Document characters" }),
		{
			target: { value: "2000" },
		},
	);
	fireEvent.change(
		screen.getByRole("spinbutton", { name: "Snapshot chunk characters" }),
		{
			target: { value: "512" },
		},
	);
	fireEvent.change(
		screen.getByRole("spinbutton", { name: "Event interval ms" }),
		{
			target: { value: "1" },
		},
	);
}

async function completeRun() {
	await act(async () => {
		await vi.advanceTimersByTimeAsync(4);
	});
	const [id, callback] = [...frames.entries()].at(-1) ?? [];
	expect(callback).toBeDefined();
	if (id === undefined || callback === undefined) return;
	frames.delete(id);
	act(() => callback(performance.now()));
}

describe("StreamingHarness", () => {
	beforeEach(() => {
		vi.useFakeTimers();
		vi.clearAllMocks();
		mocks.pacerFinishOverride = null;
		frames.clear();
		nextFrame = 0;
		vi.stubGlobal(
			"requestAnimationFrame",
			vi.fn((callback: FrameRequestCallback) => {
				const id = ++nextFrame;
				frames.set(id, callback);
				return id;
			}),
		);
		cancelFrameSpy = vi.fn((id: number) => {
			frames.delete(id);
		});
		vi.stubGlobal("cancelAnimationFrame", cancelFrameSpy);
	});

	afterEach(() => {
		cleanup();
		vi.useRealTimers();
		vi.unstubAllGlobals();
		vi.restoreAllMocks();
	});

	it("measures the committed final source instead of assigning the expected fixture", async () => {
		render(<StreamingHarness />);
		prepareInputs("paced");
		fireEvent.click(screen.getByRole("button", { name: "Run paced" }));
		await completeRun();

		expect(
			screen.getByText(/"finalCommittedSourceExact": true/),
		).toBeInTheDocument();

		cleanup();
		render(<StreamingHarness />);
		prepareInputs("paced");
		mocks.pacerFinishOverride = "truncated";
		fireEvent.click(screen.getByRole("button", { name: "Run paced" }));
		await completeRun();

		expect(
			screen.getByText(/"finalCommittedSourceExact": false/),
		).toBeInTheDocument();
	});

	it("cancels the interval, frame, batcher, and pacer when unmounted", () => {
		const clearIntervalSpy = vi.spyOn(window, "clearInterval");
		const { unmount } = render(<StreamingHarness />);
		prepareInputs("paced");
		fireEvent.click(screen.getByRole("button", { name: "Run paced" }));
		unmount();

		expect(clearIntervalSpy).toHaveBeenCalledTimes(1);
		expect(cancelFrameSpy).toHaveBeenCalledTimes(1);
		expect(mocks.batcherCancel).toHaveBeenCalledTimes(1);
		expect(mocks.pacerCancel).toHaveBeenCalledTimes(1);
	});
});
