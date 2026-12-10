import type { ThreadAssistantMessagePart } from "@assistant-ui/react";
import { createPacedSnapshot } from "@/lib/paced-snapshot";
import { createStreamBatcher } from "@/lib/stream-batcher";
import type { ContentPartsEvent, EvidentChatMessage } from "@/lib/types";

type MessageUpdate = (messages: EvidentChatMessage[]) => EvidentChatMessage[];
type AssistantUpdate = (message: EvidentChatMessage) => EvidentChatMessage;

export interface RuntimeStreamSession {
	readonly eventSource: EventSource;
	pushAssistant(update: AssistantUpdate, coalesceKey?: string): void;
	applyAssistant(update: AssistantUpdate): void;
	close(): void;
}

interface RuntimeStreamSessionOptions {
	url: string;
	messageId: string;
	isCurrent(): boolean;
	isStreaming(): boolean;
	setMessages(
		update: (messages: EvidentChatMessage[]) => EvidentChatMessage[],
	): void;
	onContentParts?(
		parts: ThreadAssistantMessagePart[],
		pushAssistant: RuntimeStreamSession["pushAssistant"],
	): void;
	onDisplayedText(
		parts: ThreadAssistantMessagePart[],
		text: string,
		pushAssistant: RuntimeStreamSession["pushAssistant"],
	): void;
	events?: Record<
		string,
		(data: string, pushAssistant: RuntimeStreamSession["pushAssistant"]) => void
	>;
	onTerminal(
		data: string,
		applyAssistant: RuntimeStreamSession["applyAssistant"],
	): void;
	onError?(event: Event): void;
}

export function createRuntimeStreamSession(
	options: RuntimeStreamSessionOptions,
): RuntimeStreamSession {
	const eventSource = new EventSource(options.url);
	const streamBatcher = createStreamBatcher(
		(updates: readonly MessageUpdate[]) => {
			if (options.isCurrent() && options.isStreaming()) {
				options.setMessages((messages) =>
					updates.reduce((current, update) => update(current), messages),
				);
			}
		},
	);
	const pushAssistant: RuntimeStreamSession["pushAssistant"] = (
		update,
		coalesceKey,
	) => {
		streamBatcher.push(
			(messages) =>
				messages.map((message) =>
					message.id === options.messageId ? update(message) : message,
				),
			coalesceKey,
		);
	};
	const applyAssistant: RuntimeStreamSession["applyAssistant"] = (update) =>
		options.setMessages((messages) =>
			messages.map((message) =>
				message.id === options.messageId ? update(message) : message,
			),
		);
	let latestContentParts: ThreadAssistantMessagePart[] = [];
	let closed = false;
	const pacedSnapshot = createPacedSnapshot((text) =>
		options.onDisplayedText(latestContentParts, text, pushAssistant),
	);
	const close = () => {
		if (closed) return;
		closed = true;
		eventSource.close();
		streamBatcher.cancel();
		pacedSnapshot.cancel();
	};
	const contentPartsListener = (event: Event) => {
		if (!options.isCurrent() || !options.isStreaming()) return;
		const payload = JSON.parse(
			(event as MessageEvent<string>).data,
		) as ContentPartsEvent;
		latestContentParts = payload.parts;
		pacedSnapshot.receive(
			payload.parts
				.filter((part) => part.type === "text")
				.map((part) => (part as { text: string }).text)
				.join(""),
		);
		options.onContentParts?.(payload.parts, pushAssistant);
	};
	eventSource.addEventListener("content_parts", contentPartsListener);
	for (const [type, listener] of Object.entries(options.events ?? {})) {
		eventSource.addEventListener(type, (event: Event) => {
			if (options.isCurrent() && options.isStreaming()) {
				listener((event as MessageEvent<string>).data, pushAssistant);
			}
		});
	}
	eventSource.addEventListener("done", (event: Event) => {
		if (!options.isCurrent() || !options.isStreaming()) return;
		pacedSnapshot.finish();
		streamBatcher.flush();
		close();
		options.onTerminal((event as MessageEvent<string>).data, applyAssistant);
	});
	if (options.onError) {
		eventSource.addEventListener("error", (event: Event) => {
			if (
				eventSource.readyState !== EventSource.CLOSED ||
				!options.isCurrent() ||
				!options.isStreaming()
			) {
				return;
			}
			pacedSnapshot.finish();
			streamBatcher.flush();
			close();
			options.onError?.(event);
		});
	}
	return { eventSource, pushAssistant, applyAssistant, close };
}
