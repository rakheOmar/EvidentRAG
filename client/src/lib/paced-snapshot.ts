export interface PacingClock {
	now(): number;
	setTimeout(
		callback: () => void,
		delay: number,
	): ReturnType<typeof setTimeout>;
	clearTimeout(timer: ReturnType<typeof setTimeout>): void;
}

export interface PacedSnapshot {
	receive(snapshot: string): void;
	finish(): void;
	cancel(): void;
}

const defaultClock: PacingClock = {
	now: () => performance.now(),
	setTimeout: (callback, delay) => setTimeout(callback, delay),
	clearTimeout: (timer) => clearTimeout(timer),
};

export function createPacedSnapshot(
	update: (displayed: string) => void,
	clock: PacingClock = defaultClock,
): PacedSnapshot {
	const interval = 24;
	const immediateBacklog = 512;
	let received = "";
	let displayed = "";
	let lastReceivedAt = clock.now();
	let incomingRate = 0;
	let hasReceived = false;
	let timer: ReturnType<typeof setTimeout> | undefined;
	let active = true;

	const cancelTimer = () => {
		if (timer !== undefined) clock.clearTimeout(timer);
		timer = undefined;
	};

	const tick = () => {
		timer = undefined;
		if (!active) return;
		const allowance = Math.max(
			32,
			Math.ceil(incomingRate * (interval / 1000) * 1.25),
		);
		displayed = received.slice(
			0,
			Math.min(received.length, displayed.length + allowance),
		);
		update(displayed);
		if (displayed !== received) timer = clock.setTimeout(tick, interval);
	};

	const schedule = () => {
		if (!active) return;
		const backlog = received.length - displayed.length;
		if (backlog <= immediateBacklog) {
			cancelTimer();
			displayed = received;
			update(displayed);
			return;
		}
		if (timer !== undefined) return;
		timer = clock.setTimeout(tick, interval);
	};

	return {
		receive(snapshot) {
			if (!active) return;
			const now = clock.now();
			const elapsed = Math.max(1, now - lastReceivedAt);
			const sample =
				(Math.abs(snapshot.length - received.length) * 1000) / elapsed;
			incomingRate =
				incomingRate === 0 ? sample : incomingRate * 0.7 + sample * 0.3;
			lastReceivedAt = now;
			// Most snapshots append text. Only scan for a divergence on revisions.
			if (snapshot.slice(0, displayed.length) !== displayed) {
				const common = Math.min(displayed.length, snapshot.length);
				let prefix = 0;
				while (prefix < common && displayed[prefix] === snapshot[prefix])
					prefix += 1;
				displayed = snapshot.slice(0, prefix);
				cancelTimer();
			}
			received = snapshot;
			hasReceived = true;
			schedule();
		},
		finish() {
			if (!active) return;
			cancelTimer();
			displayed = received;
			if (hasReceived) update(displayed);
		},
		cancel() {
			active = false;
			cancelTimer();
		},
	};
}
