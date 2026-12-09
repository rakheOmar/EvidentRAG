export interface StreamBatcher<T> {
	push(value: T, coalesceKey?: string): void;
	flush(): void;
	cancel(): void;
}

export function createStreamBatcher<T>(
	apply: (values: readonly T[]) => void,
	interval = 16,
): StreamBatcher<T> {
	let pending: { key?: string; value: T }[] = [];
	let timer: ReturnType<typeof setTimeout> | undefined;
	let scheduledDelay: number | undefined;
	let active = true;

	const flush = () => {
		if (timer !== undefined) {
			clearTimeout(timer);
			timer = undefined;
			scheduledDelay = undefined;
		}
		if (!active || pending.length === 0) return;
		const values = pending;
		pending = [];
		apply(values.map(({ value }) => value));
	};

	return {
		push(value, coalesceKey) {
			if (!active) return;
			const last = pending.at(-1);
			if (coalesceKey && last?.key === coalesceKey) {
				last.value = value;
				return;
			}
			pending.push({ key: coalesceKey, value });
			const delay = pending.length > 1 ? interval : 0;
			if (timer !== undefined && delay <= (scheduledDelay ?? 0)) return;
			if (timer !== undefined) clearTimeout(timer);
			scheduledDelay = delay;
			timer = setTimeout(flush, delay);
		},
		flush,
		cancel() {
			active = false;
			pending = [];
			if (timer !== undefined) clearTimeout(timer);
			timer = undefined;
			scheduledDelay = undefined;
		},
	};
}
