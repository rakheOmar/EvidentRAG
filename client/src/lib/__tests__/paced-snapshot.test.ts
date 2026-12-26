import { describe, expect, it } from "vitest";
import { createPacedSnapshot, type PacingClock } from "../paced-snapshot";

function createClock(): PacingClock & { advance(ms: number): void } {
	let currentTime = 0;
	const tasks = new Map<
		ReturnType<typeof setTimeout>,
		{ callback: () => void; due: number }
	>();
	return {
		now: () => currentTime,
		setTimeout(callback, delay) {
			const id = setTimeout(() => {}, 0);
			clearTimeout(id);
			tasks.set(id, { callback, due: currentTime + delay });
			return id;
		},
		clearTimeout(timer) {
			tasks.delete(timer);
		},
		advance(ms) {
			const end = currentTime + ms;
			while (true) {
				const next = [...tasks.entries()]
					.filter(([, task]) => task.due <= end)
					.sort((a, b) => a[1].due - b[1].due)[0];
				if (!next) break;
				const [id, task] = next;
				tasks.delete(id);
				currentTime = task.due;
				task.callback();
			}
			currentTime = end;
		},
	};
}

describe("createPacedSnapshot", () => {
	it("does not replace existing UI text when no snapshot was received", () => {
		const updates: string[] = [];
		const pacer = createPacedSnapshot(
			(text) => updates.push(text),
			createClock(),
		);
		pacer.finish();

		expect(updates).toEqual([]);
	});

	it("displays small snapshots immediately and replaces prior full snapshots", () => {
		const updates: string[] = [];
		const pacer = createPacedSnapshot(
			(text) => updates.push(text),
			createClock(),
		);
		pacer.receive("small");
		pacer.receive("new snapshot");

		expect(updates).toEqual(["small", "new snapshot"]);
	});

	it("adapts display progress to the incoming rate and flushes exactly on finish", () => {
		const slowClock = createClock();
		const slowUpdates: string[] = [];
		const slow = createPacedSnapshot(
			(text) => slowUpdates.push(text),
			slowClock,
		);
		slowClock.advance(1000);
		slow.receive("x".repeat(600));
		expect(slowUpdates).toEqual([]);
		slowClock.advance(24);
		expect(slowUpdates.at(-1)?.length).toBe(32);
		slow.finish();
		expect(slowUpdates.at(-1)).toBe("x".repeat(600));
		slowClock.advance(100);
		expect(slowUpdates.at(-1)).toBe("x".repeat(600));

		const fastClock = createClock();
		const fastUpdates: string[] = [];
		const fast = createPacedSnapshot(
			(text) => fastUpdates.push(text),
			fastClock,
		);
		fastClock.advance(24);
		fast.receive("x".repeat(600));
		fastClock.advance(24);
		expect(fastUpdates.at(-1)?.length).toBeGreaterThan(32);
	});

	it("cancels pending display work", () => {
		const clock = createClock();
		const updates: string[] = [];
		const pacer = createPacedSnapshot((text) => updates.push(text), clock);
		clock.advance(1000);
		pacer.receive("x".repeat(600));
		pacer.cancel();
		clock.advance(100);

		expect(updates).toEqual([]);
	});

	it("reconciles an incoming replacement against already displayed text", () => {
		const clock = createClock();
		const updates: string[] = [];
		const pacer = createPacedSnapshot((text) => updates.push(text), clock);
		pacer.receive("original");
		pacer.receive("replaced");

		expect(updates.at(-1)).toBe("replaced");
	});

	it("drops the paced suffix on a shorter snapshot and resumes appending", () => {
		const clock = createClock();
		const updates: string[] = [];
		const pacer = createPacedSnapshot((text) => updates.push(text), clock);
		clock.advance(1000);
		pacer.receive("a".repeat(600));
		clock.advance(24);
		pacer.receive("aaa");
		pacer.receive("aaa revised");
		clock.advance(100);

		expect(updates).toEqual(["a".repeat(32), "aaa", "aaa revised"]);
	});

	it("keeps paced retries based on the newest full snapshot", () => {
		const clock = createClock();
		const updates: string[] = [];
		const pacer = createPacedSnapshot((text) => updates.push(text), clock);
		clock.advance(1000);
		pacer.receive("a".repeat(600));
		clock.advance(24);
		const replacement = "a".repeat(32) + "b".repeat(568);
		pacer.receive(replacement);
		pacer.finish();

		expect(updates.at(-1)).toBe(replacement);
		clock.advance(100);
		expect(updates.at(-1)).toBe(replacement);
	});
});
