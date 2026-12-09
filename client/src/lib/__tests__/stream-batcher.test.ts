import { afterEach, describe, expect, it, vi } from "vitest";
import { createStreamBatcher } from "../stream-batcher";

describe("createStreamBatcher", () => {
	afterEach(() => {
		vi.useRealTimers();
	});

	it("applies snapshots in received order and flushes the authoritative latest value", () => {
		vi.useFakeTimers();
		const applied: string[] = [];
		const batcher = createStreamBatcher<string>((values) =>
			applied.push(...values),
		);
		batcher.push("first snapshot");
		batcher.push("second snapshot");

		expect(applied).toEqual([]);
		batcher.flush();
		expect(applied).toEqual(["first snapshot", "second snapshot"]);
		vi.runOnlyPendingTimers();
		expect(applied).toEqual(["first snapshot", "second snapshot"]);
	});

	it("coalesces adjacent full snapshots without crossing intervening updates", () => {
		vi.useFakeTimers();
		const applied: string[] = [];
		const batcher = createStreamBatcher<string>((values) =>
			applied.push(...values),
		);
		batcher.push("snapshot 1", "snapshot");
		batcher.push("snapshot 2", "snapshot");
		batcher.push("route update");
		batcher.push("snapshot 3", "snapshot");
		batcher.flush();

		expect(applied).toEqual(["snapshot 2", "route update", "snapshot 3"]);
	});

	it("cancels a replaced stream without applying its queued snapshots", () => {
		vi.useFakeTimers();
		const applied: string[] = [];
		const previous = createStreamBatcher<string>((values) =>
			applied.push(...values),
		);
		previous.push("stale snapshot");
		previous.cancel();
		const replacement = createStreamBatcher<string>((values) =>
			applied.push(...values),
		);
		replacement.push("replacement snapshot");
		vi.runAllTimers();

		expect(applied).toEqual(["replacement snapshot"]);
	});

	it("applies a single small backlog without waiting for the pacing interval", () => {
		vi.useFakeTimers();
		const apply = vi.fn();
		const batcher = createStreamBatcher<string>(apply, 1000);
		batcher.push("small snapshot");
		vi.advanceTimersByTime(0);

		expect(apply).toHaveBeenCalledWith(["small snapshot"]);
	});
});
