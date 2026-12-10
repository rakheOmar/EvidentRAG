import type { AppendMessage, ExternalStoreAdapter } from "@assistant-ui/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import { createElement, type PropsWithChildren } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/errors";
import { getMessageEvidence } from "@/lib/evidence-store";
import { getMessageSegments } from "@/lib/segments-store";
import type {
	EvidentChatMessage,
	ThreadDetail,
	ThreadSummary,
	ThreadTurnResponse,
} from "@/lib/types";
import { useEvidentRuntime } from "../use-evident-runtime";

const appendThreadMessageMock = vi.fn();
const createThreadMock = vi.fn();
const fetchThreadMock = vi.fn();
const stopMessageMock = vi.fn();
const navigateMock = vi.fn();
let routeThreadId: string | undefined;
const useExternalStoreRuntimeMock = vi.fn(
	(adapter: ExternalStoreAdapter<EvidentChatMessage>) => adapter,
);
const useThreadHistoryMock = vi.fn<
	() => { data: ThreadSummary[]; isLoading: boolean }
>(() => ({
	data: [],
	isLoading: false,
}));

vi.mock("@assistant-ui/react", () => ({
	useExternalStoreRuntime: (
		adapter: ExternalStoreAdapter<EvidentChatMessage>,
	) => useExternalStoreRuntimeMock(adapter),
}));

vi.mock("react-router", async () => {
	const actual =
		await vi.importActual<typeof import("react-router")>("react-router");

	return {
		...actual,
		useNavigate: () => navigateMock,
		useParams: () => ({ threadId: routeThreadId }),
	};
});

vi.mock("@/lib/api", () => ({
	appendThreadMessage: (...args: unknown[]) => appendThreadMessageMock(...args),
	createThread: (...args: unknown[]) => createThreadMock(...args),
	fetchThread: (...args: unknown[]) => fetchThreadMock(...args),
	queryKeys: {
		thread: (threadId: string) => ["thread", threadId],
		threads: ["threads"],
	},
	stopMessage: (...args: unknown[]) => stopMessageMock(...args),
	useThreadHistory: () => useThreadHistoryMock(),
}));

class FakeEventSource {
	static instances: FakeEventSource[] = [];
	static readonly CLOSED = 2;
	readyState = 1;

	readonly close = vi.fn();
	readonly listeners = new Map<
		string,
		Set<(event: MessageEvent<string>) => void>
	>();
	readonly url: string;

	constructor(url: string) {
		this.url = url;
		FakeEventSource.instances.push(this);
	}

	addEventListener(
		type: string,
		listener: (event: MessageEvent<string>) => void,
	) {
		const listeners =
			this.listeners.get(type) ??
			new Set<(event: MessageEvent<string>) => void>();
		listeners.add(listener);
		this.listeners.set(type, listeners);
	}

	emit(type: string, payload: unknown) {
		const event = new MessageEvent<string>(type, {
			data: JSON.stringify(payload),
		});

		for (const listener of this.listeners.get(type) ?? []) {
			listener(event);
		}
	}

	emitTransportError() {
		const event = new Event("error") as MessageEvent<string>;

		for (const listener of this.listeners.get("error") ?? []) {
			listener(event);
		}
	}
}

function getFirstEventSource() {
	const [eventSource] = FakeEventSource.instances;

	if (eventSource === undefined) {
		throw new Error("Expected an EventSource instance to exist.");
	}

	return eventSource;
}

function makeAppendMessage(text: string): AppendMessage {
	return {
		attachments: [],
		content: [{ text, type: "text" }],
		createdAt: new Date("2026-07-04T10:00:00Z"),
		metadata: { custom: {} },
		parentId: null,
		role: "user",
		runConfig: undefined,
		sourceId: null,
	};
}

function createWrapper() {
	const queryClient = new QueryClient();

	return function Wrapper({ children }: PropsWithChildren) {
		return createElement(
			QueryClientProvider,
			{ client: queryClient },
			children,
		);
	};
}

function makeThreadSummary(
	overrides: Partial<ThreadSummary> = {},
): ThreadSummary {
	return {
		created_at: "2026-07-04T10:00:00Z",
		id: "thread-1",
		summary: "",
		title: "What is BERT",
		updated_at: "2026-07-04T10:00:00Z",
		...overrides,
	};
}

function makeTurnResponse(
	overrides: Partial<ThreadTurnResponse> = {},
): ThreadTurnResponse {
	return {
		assistant_message: {
			completed_at: null,
			content_text: "",
			created_at: "2026-07-04T10:00:01Z",
			error_message: null,
			id: "assistant-1",
			position: 1,
			reply_to_message_id: "user-1",
			role: "assistant",
			selected_route: null,
			status: "pending",
			sub_queries: [],
			thread_id: "thread-1",
			updated_at: "2026-07-04T10:00:01Z",
		},
		thread: makeThreadSummary(),
		user_message: {
			completed_at: "2026-07-04T10:00:00Z",
			content_text: "What is BERT?",
			created_at: "2026-07-04T10:00:00Z",
			error_message: null,
			id: "user-1",
			position: 0,
			reply_to_message_id: null,
			role: "user",
			selected_route: null,
			status: "completed",
			sub_queries: [],
			thread_id: "thread-1",
			updated_at: "2026-07-04T10:00:00Z",
		},
		...overrides,
	};
}

describe("useEvidentRuntime", () => {
	beforeEach(() => {
		FakeEventSource.instances = [];
		appendThreadMessageMock.mockReset();
		createThreadMock.mockReset();
		fetchThreadMock.mockReset();
		navigateMock.mockReset();
		stopMessageMock.mockReset();
		routeThreadId = undefined;
		useExternalStoreRuntimeMock.mockClear();
		useThreadHistoryMock.mockReset();
		useThreadHistoryMock.mockReturnValue({ data: [], isLoading: false });
		vi.stubGlobal("EventSource", FakeEventSource);
	});

	afterEach(() => {
		vi.unstubAllGlobals();
	});

	it("closes an active stream when the runtime unmounts", async () => {
		createThreadMock.mockResolvedValue(makeTurnResponse());
		const { result, unmount } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});
		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("Explain BERT"));
		});
		const eventSource = getFirstEventSource();
		unmount();
		expect(eventSource.close).toHaveBeenCalled();
	});

	it("does not open a stream if the query resolves after unmount", async () => {
		let resolveQuery: (response: ThreadTurnResponse) => void = () => {};
		createThreadMock.mockReturnValue(
			new Promise<ThreadTurnResponse>((resolve) => {
				resolveQuery = resolve;
			}),
		);
		const { result, unmount } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});
		let pending: Promise<void> | undefined;
		act(() => {
			pending = result.current.adapter.onNew(makeAppendMessage("Explain BERT"));
		});
		unmount();
		await act(async () => {
			resolveQuery(makeTurnResponse());
			await pending;
		});
		expect(FakeEventSource.instances).toHaveLength(0);
		expect(navigateMock).not.toHaveBeenCalled();
	});

	it("stops a submission accepted after cancellation without reconnecting", async () => {
		stopMessageMock.mockResolvedValue({
			id: "assistant-1",
			status: "cancelled",
		});
		let resolveQuery: (response: ThreadTurnResponse) => void = () => {};
		createThreadMock.mockReturnValue(
			new Promise<ThreadTurnResponse>((resolve) => {
				resolveQuery = resolve;
			}),
		);
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});
		let pending: Promise<void> | undefined;
		act(() => {
			pending = result.current.adapter.onNew(makeAppendMessage("Explain BERT"));
		});
		await act(async () => {
			await result.current.adapter.onCancel?.();
		});
		await act(async () => {
			resolveQuery(makeTurnResponse());
			await pending;
		});

		await waitFor(() => {
			expect(stopMessageMock).toHaveBeenCalledWith("thread-1", "assistant-1");
			expect(result.current.messages.at(-1)).toMatchObject({
				role: "assistant",
				status: "cancelled",
			});
		});
		expect(result.current.isRunning).toBe(false);
		expect(FakeEventSource.instances).toHaveLength(0);
		expect(navigateMock).not.toHaveBeenCalled();
	});

	it("shows an unconfirmed cancellation when stopping a late accepted message fails", async () => {
		stopMessageMock.mockRejectedValue(
			new Error("409: message already running"),
		);
		let resolveQuery: (response: ThreadTurnResponse) => void = () => {};
		createThreadMock.mockReturnValue(
			new Promise<ThreadTurnResponse>((resolve) => {
				resolveQuery = resolve;
			}),
		);
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});
		let pending: Promise<void> | undefined;
		act(() => {
			pending = result.current.adapter.onNew(makeAppendMessage("Explain BERT"));
		});
		await act(async () => {
			await result.current.adapter.onCancel?.();
		});
		await act(async () => {
			resolveQuery(makeTurnResponse());
			await pending;
		});

		await waitFor(() =>
			expect(result.current.messages.at(-1)).toMatchObject({
				contentParts: [
					{
						text: "409: message already running",
						type: "text",
					},
				],
				role: "assistant",
				status: "error",
			}),
		);
		expect(result.current.isRunning).toBe(false);
		expect(FakeEventSource.instances).toHaveLength(0);
	});

	it("reconciles only the cancelled submission when a newer run is active", async () => {
		stopMessageMock.mockResolvedValue({
			id: "assistant-1",
			status: "cancelled",
		});
		let resolveFirstQuery: (response: ThreadTurnResponse) => void = () => {};
		const firstQuery = new Promise<ThreadTurnResponse>((resolve) => {
			resolveFirstQuery = resolve;
		});
		const secondResponse = makeTurnResponse({
			assistant_message: {
				...makeTurnResponse().assistant_message,
				id: "assistant-2",
			},
			user_message: {
				...makeTurnResponse().user_message,
				id: "user-2",
			},
		});
		createThreadMock
			.mockReturnValueOnce(firstQuery)
			.mockResolvedValueOnce(secondResponse);
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});
		let firstPending: Promise<void> | undefined;
		act(() => {
			firstPending = result.current.adapter.onNew(makeAppendMessage("First"));
		});
		const firstOptimisticAssistantId = result.current.messages.find(
			(message) => message.role === "assistant",
		)?.id;
		await act(async () => {
			await result.current.adapter.onCancel?.();
		});
		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("Second"));
		});
		await act(async () => {
			resolveFirstQuery(makeTurnResponse());
			await firstPending;
		});

		await waitFor(() =>
			expect(result.current.messages).toEqual(
				expect.arrayContaining([
					expect.objectContaining({
						id: firstOptimisticAssistantId,
						status: "cancelled",
					}),
					expect.objectContaining({ id: "assistant-2", status: "running" }),
				]),
			),
		);
		expect(result.current.isRunning).toBe(true);
		expect(FakeEventSource.instances).toHaveLength(1);
	});

	it("stops the running message through the API and marks it cancelled", async () => {
		createThreadMock.mockResolvedValue(makeTurnResponse());
		stopMessageMock.mockResolvedValue({
			id: "assistant-1",
			status: "cancelled",
		});

		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("What is BERT?"));
		});
		const eventSource = getFirstEventSource();

		await act(async () => {
			await result.current.adapter.onCancel?.();
		});

		expect(stopMessageMock).toHaveBeenCalledWith("thread-1", "assistant-1");
		expect(eventSource.close).toHaveBeenCalled();
		expect(result.current.isRunning).toBe(false);
		expect(result.current.messages.at(-1)).toMatchObject({
			id: "assistant-1",
			status: "cancelled",
		});
	});

	it("keeps the running message when stopping fails", async () => {
		createThreadMock.mockResolvedValue(makeTurnResponse());
		stopMessageMock.mockRejectedValue(
			new ApiError("Message has no outstanding work", 409),
		);

		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("What is BERT?"));
		});
		const eventSource = getFirstEventSource();

		await act(async () => {
			await result.current.adapter.onCancel?.();
		});

		expect(stopMessageMock).toHaveBeenCalledWith("thread-1", "assistant-1");
		expect(eventSource.close).toHaveBeenCalled();
		expect(result.current.messages.at(-1)).toMatchObject({
			id: "assistant-1",
			status: "running",
		});
		expect(result.current.isRunning).toBe(true);
	});

	it("creates a thread and streams assistant completion", async () => {
		createThreadMock.mockResolvedValue(makeTurnResponse());

		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("What is BERT?"));
		});

		expect(createThreadMock).toHaveBeenCalledWith("What is BERT?");
		expect(navigateMock).toHaveBeenCalledWith("/chat/thread-1");

		const eventSource = getFirstEventSource();
		expect(eventSource.url).toBe(
			"/api/v1/threads/thread-1/messages/assistant-1/events",
		);

		act(() => {
			eventSource.emit("hop_progress", {
				hop: 1,
				intermediate_answer: "First result",
				sub_query: "First question",
			});
			eventSource.emit("route_selected", {
				route: "simple",
				sub_queries: [],
			});
		});

		act(() => {
			eventSource.emit("content_parts", {
				parts: [{ text: "Routing Query...", type: "reasoning" }],
			});
		});
		await waitFor(() => {
			expect(result.current.messages[1]?.hopProgress).toEqual([
				{
					hop: 1,
					intermediate_answer: "First result",
					sub_query: "First question",
				},
			]);
		});

		act(() => {
			eventSource.emit("done", {
				content_parts: [
					{
						text: "BERT is a bidirectional transformer encoder.",
						type: "text",
					},
				],
				error: false,
				evidence: [],
				full_text: "BERT is a bidirectional transformer encoder.",
				id: "answer-1",
				message_id: "assistant-1",
				reasoning_trace: [],
				segments: [],
				thread_id: "thread-1",
			});
		});

		await waitFor(() => {
			expect(result.current.isRunning).toBe(false);
			expect(result.current.messages).toHaveLength(2);
			expect(result.current.messages[0]).toMatchObject({
				contentParts: [{ text: "What is BERT?", type: "text" }],
				role: "user",
				threadId: "thread-1",
			});
			expect(result.current.messages[1]).toMatchObject({
				contentParts: [
					{
						text: "BERT is a bidirectional transformer encoder.",
						type: "text",
					},
				],
				messageId: "assistant-1",
				role: "assistant",
				route: "simple",
				status: "complete",
				subQueries: [],
				threadId: "thread-1",
			});
		});
	});

	it("trims the submitted prompt before displaying or sending it", async () => {
		createThreadMock.mockResolvedValue(makeTurnResponse());

		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await act(async () => {
			await result.current.adapter.onNew(
				makeAppendMessage("  What is BERT?  \n"),
			);
		});

		expect(createThreadMock).toHaveBeenCalledWith("What is BERT?");
		expect(result.current.messages[0]?.contentParts).toEqual([
			{ text: "What is BERT?", type: "text" },
		]);
	});

	it("does not create an optimistic message for an empty prompt", async () => {
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("  \n  "));
		});

		expect(createThreadMock).not.toHaveBeenCalled();
		expect(appendThreadMessageMock).not.toHaveBeenCalled();
		expect(result.current.messages).toEqual([]);
		expect(result.current.isRunning).toBe(false);
	});

	it("shows inline API validation failures on the assistant message", async () => {
		createThreadMock.mockRejectedValue(
			new ApiError("Content is required", 422, { code: "validation_error" }),
		);

		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("Explain failures"));
		});

		await waitFor(() => {
			expect(result.current.isRunning).toBe(false);
			expect(result.current.messages).toHaveLength(2);
			expect(result.current.messages[1]).toMatchObject({
				contentParts: [{ text: "Content is required", type: "text" }],
				role: "assistant",
				status: "error",
			});
		});
		expect(FakeEventSource.instances).toHaveLength(0);
	});

	it("appends a follow-up to the active thread", async () => {
		createThreadMock.mockResolvedValue(makeTurnResponse());
		const followUpResponse = makeTurnResponse();
		appendThreadMessageMock.mockResolvedValue(
			makeTurnResponse({
				assistant_message: {
					...followUpResponse.assistant_message,
					id: "assistant-2",
					position: 3,
					reply_to_message_id: "user-2",
				},
				user_message: {
					...followUpResponse.user_message,
					content_text: "What is HNSW?",
					id: "user-2",
					position: 2,
				},
			}),
		);

		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("What is BERT?"));
		});

		getFirstEventSource().close.mockClear();
		FakeEventSource.instances = [];

		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("What is HNSW?"));
		});

		expect(appendThreadMessageMock).toHaveBeenCalledWith(
			"thread-1",
			"What is HNSW?",
		);
		expect(getFirstEventSource().url).toBe(
			"/api/v1/threads/thread-1/messages/assistant-2/events",
		);
	});

	it("loads a persisted thread from the route parameter", async () => {
		routeThreadId = "thread-1";
		useThreadHistoryMock.mockReturnValue({
			data: [makeThreadSummary()],
			isLoading: false,
		});
		const persistedResponse = makeTurnResponse();
		fetchThreadMock.mockResolvedValue({
			...makeThreadSummary(),
			messages: [
				persistedResponse.user_message,
				{
					...persistedResponse.assistant_message,
					answer: {
						content_parts: [
							{
								text: "BERT is a bidirectional transformer encoder.",
								type: "text",
							},
						],
						evidence: [],
						full_text: "BERT is a bidirectional transformer encoder.",
						id: "answer-1",
						message_id: "assistant-1",
						reasoning_trace: [],
						segments: [],
					},
					selected_route: "simple",
					status: "completed",
				},
			],
			summary: "",
			title: "What is BERT",
			updated_at: "2026-07-04T10:00:00Z",
		} satisfies ThreadDetail);

		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await waitFor(() => {
			expect(fetchThreadMock).toHaveBeenCalledWith("thread-1");
		});

		expect(result.current.adapter.adapters?.threadList?.threads).toEqual([
			{
				id: "thread-1",
				lastMessageAt: new Date("2026-07-04T10:00:00Z"),
				remoteId: "thread-1",
				status: "regular",
				title: "What is BERT",
			},
		]);
		await waitFor(() => {
			expect(result.current.messages).toMatchObject([
				{
					contentParts: [{ text: "What is BERT?", type: "text" }],
					role: "user",
				},
				{
					contentParts: [
						{
							text: "BERT is a bidirectional transformer encoder.",
							type: "text",
						},
					],
					role: "assistant",
					route: "simple",
					status: "complete",
				},
			]);
		});
	});

	it("navigates to a selected thread from the thread list", async () => {
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await act(async () => {
			await result.current.adapter.adapters?.threadList?.onSwitchToThread?.(
				"thread-42",
			);
		});

		expect(navigateMock).toHaveBeenCalledWith("/chat/thread-42");
	});

	it("returns to the base chat route for a new thread", () => {
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		act(() => {
			result.current.adapter.adapters?.threadList?.onSwitchToNewThread?.();
		});

		expect(navigateMock).toHaveBeenCalledWith("/chat");
	});

	it("keeps a running answer recoverable while EventSource reconnects", async () => {
		createThreadMock.mockResolvedValue(makeTurnResponse());

		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("Explain failures"));
		});

		const eventSource = getFirstEventSource();
		act(() => {
			eventSource.emit("content_parts", {
				parts: [{ text: "Before reconnect", type: "text" }],
			});
		});

		act(() => {
			eventSource.emitTransportError();
		});
		act(() => {
			eventSource.emit("content_parts", {
				parts: [{ text: "After reconnect", type: "text" }],
			});
		});

		await waitFor(() => {
			expect(result.current.isRunning).toBe(true);
			expect(result.current.messages[1]).toMatchObject({
				contentParts: [{ text: "After reconnect", type: "text" }],
				messageId: "assistant-1",
				role: "assistant",
				status: "running",
			});
		});
		expect(eventSource.close).not.toHaveBeenCalled();
	});

	it("keeps a persisted running job and partial answer after resumed stream closure", async () => {
		const turn = makeTurnResponse();
		const threadId = "thread-resumed";
		fetchThreadMock.mockResolvedValue({
			...makeThreadSummary({ id: threadId }),
			messages: [
				{ ...turn.user_message, thread_id: threadId },
				{
					...turn.assistant_message,
					id: "assistant-resumed",
					status: "running",
					thread_id: threadId,
				},
			],
		} satisfies ThreadDetail);
		routeThreadId = threadId;
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});
		await waitFor(() => expect(FakeEventSource.instances).toHaveLength(1));
		const eventSource = getFirstEventSource();
		act(() => {
			eventSource.emit("content_parts", {
				parts: [{ text: "Persisted partial answer", type: "text" }],
			});
			eventSource.readyState = FakeEventSource.CLOSED;
			eventSource.emitTransportError();
		});

		await waitFor(() => {
			expect(result.current.isRunning).toBe(true);
			expect(result.current.messages[1]).toMatchObject({
				contentParts: [{ text: "Persisted partial answer", type: "text" }],
				status: "running",
			});
		});
		expect(fetchThreadMock).toHaveBeenCalledTimes(2);
		expect(FakeEventSource.instances).toHaveLength(1);
	});

	it("hydrates a completed answer after a resumed stream permanently closes", async () => {
		const turn = makeTurnResponse();
		const threadId = "thread-resumed";
		const runningThread = {
			...makeThreadSummary({ id: threadId }),
			messages: [
				{ ...turn.user_message, thread_id: threadId },
				{
					...turn.assistant_message,
					id: "assistant-resumed",
					status: "running",
					thread_id: threadId,
				},
			],
		} satisfies ThreadDetail;
		const finalText = "Persisted completed answer";
		const completedThread = {
			...makeThreadSummary({ id: threadId }),
			messages: [
				{ ...turn.user_message, thread_id: threadId },
				{
					...turn.assistant_message,
					answer: {
						content_parts: [{ text: finalText, type: "text" }],
						evidence: [],
						full_text: finalText,
						id: "answer-resumed",
						message_id: "assistant-resumed",
						reasoning_trace: [],
						segments: [],
					},
					id: "assistant-resumed",
					status: "completed",
					thread_id: threadId,
				},
			],
		} satisfies ThreadDetail;
		fetchThreadMock
			.mockResolvedValueOnce(runningThread)
			.mockResolvedValueOnce(completedThread);
		routeThreadId = threadId;
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});
		await waitFor(() => expect(FakeEventSource.instances).toHaveLength(1));
		const eventSource = getFirstEventSource();
		act(() => {
			eventSource.emit("content_parts", {
				parts: [{ text: "Partial answer", type: "text" }],
			});
			eventSource.readyState = FakeEventSource.CLOSED;
			eventSource.emitTransportError();
		});

		await waitFor(() => {
			expect(result.current.isRunning).toBe(false);
			expect(result.current.messages[1]).toMatchObject({
				contentParts: [{ text: finalText, type: "text" }],
				status: "complete",
			});
		});
		expect(FakeEventSource.instances).toHaveLength(1);
	});

	it("hydrates a completed answer after an active stream permanently closes", async () => {
		const turn = makeTurnResponse();
		const finalText = "Persisted completed answer";
		fetchThreadMock.mockResolvedValue({
			...makeThreadSummary(),
			messages: [
				turn.user_message,
				{
					...turn.assistant_message,
					answer: {
						content_parts: [{ text: finalText, type: "text" }],
						evidence: [],
						full_text: finalText,
						id: "answer-1",
						message_id: turn.assistant_message.id,
						reasoning_trace: [],
						segments: [],
					},
					content_text: finalText,
					status: "completed",
				},
			],
		} satisfies ThreadDetail);
		createThreadMock.mockResolvedValue(turn);
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});
		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("Question"));
		});
		const eventSource = getFirstEventSource();
		act(() => {
			eventSource.emit("content_parts", {
				parts: [{ text: "Partial answer", type: "text" }],
			});
			eventSource.readyState = FakeEventSource.CLOSED;
			eventSource.emitTransportError();
		});

		await waitFor(() => {
			expect(result.current.isRunning).toBe(false);
			expect(result.current.messages[1]).toMatchObject({
				contentParts: [{ text: finalText, type: "text" }],
				status: "complete",
			});
		});
		expect(FakeEventSource.instances).toHaveLength(1);
	});

	it("keeps a persisted running job and partial answer after active stream closure", async () => {
		const turn = makeTurnResponse();
		fetchThreadMock.mockResolvedValue({
			...makeThreadSummary(),
			messages: [
				turn.user_message,
				{ ...turn.assistant_message, status: "running" },
			],
		} satisfies ThreadDetail);
		createThreadMock.mockResolvedValue(turn);
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});
		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("Question"));
		});
		const eventSource = getFirstEventSource();
		act(() => {
			eventSource.emit("content_parts", {
				parts: [{ text: "Partial answer", type: "text" }],
			});
			eventSource.readyState = FakeEventSource.CLOSED;
			eventSource.emitTransportError();
		});

		await waitFor(() => {
			expect(result.current.isRunning).toBe(true);
			expect(result.current.messages[1]).toMatchObject({
				contentParts: [{ text: "Partial answer", type: "text" }],
				status: "running",
			});
		});
		expect(FakeEventSource.instances).toHaveLength(1);
		expect(eventSource.close).toHaveBeenCalled();
	});

	it("retains an active partial answer when closed-stream reconciliation fails", async () => {
		createThreadMock.mockResolvedValue(makeTurnResponse());
		fetchThreadMock.mockRejectedValue(new Error("unavailable"));
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});
		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("Question"));
		});
		const eventSource = getFirstEventSource();
		act(() => {
			eventSource.emit("content_parts", {
				parts: [{ text: "Partial answer", type: "text" }],
			});
			eventSource.readyState = FakeEventSource.CLOSED;
			eventSource.emitTransportError();
		});

		await waitFor(() => {
			expect(result.current.messages[1]).toMatchObject({
				contentParts: [{ text: "Partial answer", type: "text" }],
				status: "running",
			});
		});
		expect(result.current.isRunning).toBe(true);
		expect(FakeEventSource.instances).toHaveLength(1);
	});

	it("stops a running job while closed-stream reconciliation is pending", async () => {
		let resolveReconciliation: (detail: ThreadDetail) => void = () => {};
		fetchThreadMock.mockReturnValue(
			new Promise<ThreadDetail>((resolve) => {
				resolveReconciliation = resolve;
			}),
		);
		stopMessageMock.mockResolvedValue({
			id: "assistant-1",
			status: "cancelled",
		});
		createThreadMock.mockResolvedValue(makeTurnResponse());
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});
		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("Question"));
		});
		const eventSource = getFirstEventSource();
		act(() => {
			eventSource.emit("content_parts", {
				parts: [{ text: "Partial answer", type: "text" }],
			});
			eventSource.readyState = FakeEventSource.CLOSED;
			eventSource.emitTransportError();
		});
		await waitFor(() => expect(fetchThreadMock).toHaveBeenCalledTimes(1));

		await act(async () => {
			await result.current.adapter.onCancel?.();
		});
		expect(stopMessageMock).toHaveBeenCalledWith("thread-1", "assistant-1");
		expect(result.current.isRunning).toBe(false);
		expect(result.current.messages[1]).toMatchObject({ status: "cancelled" });

		const turn = makeTurnResponse();
		await act(async () => {
			resolveReconciliation({
				...makeThreadSummary(),
				messages: [
					turn.user_message,
					{ ...turn.assistant_message, status: "running" },
				],
			});
			await Promise.resolve();
		});

		expect(result.current.isRunning).toBe(false);
		expect(result.current.messages[1]).toMatchObject({
			contentParts: [{ text: "Partial answer", type: "text" }],
			status: "cancelled",
		});
		expect(FakeEventSource.instances).toHaveLength(1);
	});

	it("paces a large received snapshot but commits the exact terminal answer", async () => {
		createThreadMock.mockResolvedValue(makeTurnResponse());
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});
		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("Explain failures"));
		});
		const eventSource = getFirstEventSource();
		act(() => {
			eventSource.emit("content_parts", {
				parts: [{ text: "r".repeat(700), type: "text" }],
			});
		});
		expect(result.current.messages[1]?.contentParts).toEqual([
			{ text: "Starting...", type: "reasoning" },
		]);

		act(() => {
			eventSource.emit("done", {
				content_parts: [{ text: "final exact answer", type: "text" }],
				error: false,
				evidence: [],
				full_text: "final exact answer",
				id: "answer-final",
				message_id: "assistant-1",
				reasoning_trace: [],
				segments: [],
				thread_id: "thread-1",
			});
		});

		await waitFor(() => {
			expect(result.current.messages[1]?.contentParts).toEqual([
				{ text: "final exact answer", type: "text" },
			]);
			expect(result.current.messages[1]?.status).toBe("complete");
		});
	});

	it("ignores stale thread load results after rapid thread switches", async () => {
		let resolveFirstThread: (detail: ThreadDetail) => void = () => {};
		fetchThreadMock.mockImplementation((threadId: string) => {
			if (threadId === "thread-1") {
				return new Promise<ThreadDetail>((resolve) => {
					resolveFirstThread = resolve;
				});
			}
			const secondTurn = makeTurnResponse({
				thread: makeThreadSummary({ id: "thread-2", title: "Thread 2" }),
			});
			return Promise.resolve({
				...makeThreadSummary({ id: "thread-2", title: "Thread 2" }),
				messages: [
					{ ...secondTurn.user_message, thread_id: "thread-2" },
					{
						...secondTurn.assistant_message,
						answer: {
							content_parts: [{ text: "Second thread answer", type: "text" }],
							evidence: [],
							full_text: "Second thread answer",
							id: "answer-2",
							message_id: "assistant-2",
							reasoning_trace: [],
							segments: [],
						},
						id: "assistant-2",
						status: "completed",
						thread_id: "thread-2",
					},
				],
			} satisfies ThreadDetail);
		});

		routeThreadId = "thread-1";
		const { rerender, result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await waitFor(() => {
			expect(fetchThreadMock).toHaveBeenCalledWith("thread-1");
		});

		routeThreadId = "thread-2";
		rerender();

		await waitFor(() => {
			expect(result.current.adapter.adapters?.threadList?.threadId).toBe(
				"thread-2",
			);
			expect(result.current.messages[1]?.contentParts).toEqual([
				{ text: "Second thread answer", type: "text" },
			]);
		});

		const firstTurn = makeTurnResponse();
		await act(async () => {
			resolveFirstThread({
				...makeThreadSummary({ id: "thread-1", title: "Thread 1" }),
				messages: [
					firstTurn.user_message,
					{
						...firstTurn.assistant_message,
						answer: {
							content_parts: [{ text: "First thread answer", type: "text" }],
							evidence: [],
							full_text: "First thread answer",
							id: "answer-1",
							message_id: "assistant-1",
							reasoning_trace: [],
							segments: [],
						},
						status: "completed",
					},
				],
			});
			await Promise.resolve();
		});

		expect(result.current.adapter.adapters?.threadList?.threadId).toBe(
			"thread-2",
		);
		expect(result.current.messages[1]?.contentParts).toEqual([
			{ text: "Second thread answer", type: "text" },
		]);
	});

	it("reloads thread-1 when switching thread-1 -> thread-2 -> thread-1 before thread-2 finishes", async () => {
		let resolveSecondThread: (detail: ThreadDetail) => void = () => {};
		const firstTurn = makeTurnResponse();
		const firstDetail: ThreadDetail = {
			...makeThreadSummary({ id: "thread-1", title: "Thread 1" }),
			messages: [
				firstTurn.user_message,
				{
					...firstTurn.assistant_message,
					answer: {
						content_parts: [{ text: "First thread answer", type: "text" }],
						evidence: [],
						full_text: "First thread answer",
						id: "answer-1",
						message_id: "assistant-1",
						reasoning_trace: [],
						segments: [],
					},
					status: "completed",
				},
			],
		};

		fetchThreadMock.mockImplementation((threadId: string) => {
			if (threadId === "thread-1") {
				return Promise.resolve(firstDetail);
			}
			return new Promise<ThreadDetail>((resolve) => {
				resolveSecondThread = resolve;
			});
		});

		routeThreadId = "thread-1";
		const { rerender, result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await waitFor(() => {
			expect(result.current.messages[1]?.contentParts).toEqual([
				{ text: "First thread answer", type: "text" },
			]);
		});

		routeThreadId = "thread-2";
		rerender();

		routeThreadId = "thread-1";
		rerender();

		await waitFor(() => {
			expect(fetchThreadMock).toHaveBeenCalledTimes(3);
			expect(result.current.adapter.adapters?.threadList?.threadId).toBe(
				"thread-1",
			);
			expect(result.current.messages[1]?.contentParts).toEqual([
				{ text: "First thread answer", type: "text" },
			]);
		});

		const secondTurn = makeTurnResponse({
			thread: makeThreadSummary({ id: "thread-2", title: "Thread 2" }),
		});
		await act(async () => {
			resolveSecondThread({
				...makeThreadSummary({ id: "thread-2", title: "Thread 2" }),
				messages: [
					{ ...secondTurn.user_message, thread_id: "thread-2" },
					{
						...secondTurn.assistant_message,
						answer: {
							content_parts: [{ text: "Second thread answer", type: "text" }],
							evidence: [],
							full_text: "Second thread answer",
							id: "answer-2",
							message_id: "assistant-2",
							reasoning_trace: [],
							segments: [],
						},
						id: "assistant-2",
						status: "completed",
						thread_id: "thread-2",
					},
				],
			});
			await Promise.resolve();
		});

		expect(result.current.adapter.adapters?.threadList?.threadId).toBe(
			"thread-1",
		);
		expect(result.current.messages[1]?.contentParts).toEqual([
			{ text: "First thread answer", type: "text" },
		]);
	});

	it("ignores stale POST completion and closes active stream when switching threads", async () => {
		let resolveCreate: (response: ThreadTurnResponse) => void = () => {};
		createThreadMock.mockReturnValue(
			new Promise<ThreadTurnResponse>((resolve) => {
				resolveCreate = resolve;
			}),
		);
		const secondTurn = makeTurnResponse({
			thread: makeThreadSummary({ id: "thread-2", title: "Thread 2" }),
		});
		fetchThreadMock.mockResolvedValue({
			...makeThreadSummary({ id: "thread-2", title: "Thread 2" }),
			messages: [
				{ ...secondTurn.user_message, thread_id: "thread-2" },
				{
					...secondTurn.assistant_message,
					answer: {
						content_parts: [{ text: "Thread 2 loaded", type: "text" }],
						evidence: [],
						full_text: "Thread 2 loaded",
						id: "answer-2",
						message_id: "assistant-2",
						reasoning_trace: [],
						segments: [],
					},
					id: "assistant-2",
					status: "completed",
					thread_id: "thread-2",
				},
			],
		} satisfies ThreadDetail);

		const { rerender, result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		let pendingPost: Promise<void> | undefined;
		act(() => {
			pendingPost = result.current.adapter.onNew(
				makeAppendMessage("Thread 1 query"),
			);
		});

		routeThreadId = "thread-2";
		rerender();

		await waitFor(() => {
			expect(result.current.adapter.adapters?.threadList?.threadId).toBe(
				"thread-2",
			);
			expect(result.current.messages[1]?.contentParts).toEqual([
				{ text: "Thread 2 loaded", type: "text" },
			]);
		});

		await act(async () => {
			resolveCreate(makeTurnResponse());
			await pendingPost;
		});

		expect(navigateMock).not.toHaveBeenCalledWith("/chat/thread-1");
		expect(FakeEventSource.instances).toHaveLength(0);
		expect(result.current.isRunning).toBe(false);
		expect(result.current.adapter.adapters?.threadList?.threadId).toBe(
			"thread-2",
		);
		expect(result.current.messages[1]?.contentParts).toEqual([
			{ text: "Thread 2 loaded", type: "text" },
		]);
	});

	it("closes active SSE stream when switching to another thread", async () => {
		createThreadMock.mockResolvedValue(makeTurnResponse());
		const secondTurn = makeTurnResponse({
			thread: makeThreadSummary({ id: "thread-2", title: "Thread 2" }),
		});
		fetchThreadMock.mockResolvedValue({
			...makeThreadSummary({ id: "thread-2", title: "Thread 2" }),
			messages: [
				{ ...secondTurn.user_message, thread_id: "thread-2" },
				{
					...secondTurn.assistant_message,
					answer: {
						content_parts: [{ text: "Thread 2 loaded", type: "text" }],
						evidence: [],
						full_text: "Thread 2 loaded",
						id: "answer-2",
						message_id: "assistant-2",
						reasoning_trace: [],
						segments: [],
					},
					id: "assistant-2",
					status: "completed",
					thread_id: "thread-2",
				},
			],
		} satisfies ThreadDetail);

		const { rerender, result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("What is BERT?"));
		});

		const firstStream = getFirstEventSource();
		routeThreadId = "thread-2";
		rerender();

		await waitFor(() => {
			expect(firstStream.close).toHaveBeenCalled();
			expect(result.current.isRunning).toBe(false);
			expect(result.current.messages[1]?.contentParts).toEqual([
				{ text: "Thread 2 loaded", type: "text" },
			]);
		});

		act(() => {
			firstStream.emit("content_parts", {
				parts: [{ text: "Late stale chunk", type: "text" }],
			});
		});

		expect(result.current.messages[1]?.contentParts).toEqual([
			{ text: "Thread 2 loaded", type: "text" },
		]);
	});

	it("preserves a terminal answer when stopped during image hydration", async () => {
		const originalCreateObjectUrl = URL.createObjectURL;
		Object.defineProperty(URL, "createObjectURL", {
			configurable: true,
			value: vi.fn(() => "blob:cancel-race"),
			writable: true,
		});
		let resolveImageFetch: (response: Response) => void = () => {};
		vi.stubGlobal(
			"fetch",
			vi.fn(
				() =>
					new Promise<Response>((resolve) => {
						resolveImageFetch = resolve;
					}),
			),
		);

		try {
			const turn = makeTurnResponse();
			createThreadMock.mockResolvedValue({
				...turn,
				assistant_message: {
					...turn.assistant_message,
					id: "assistant-cancel-race",
				},
			});

			const { result } = renderHook(() => useEvidentRuntime(), {
				wrapper: createWrapper(),
			});

			await act(async () => {
				await result.current.adapter.onNew(makeAppendMessage("Show chart"));
			});

			const eventSource = getFirstEventSource();
			act(() => {
				eventSource.emit("done", {
					content_parts: [
						{ image: "/api/v1/assets/cancel-race.png", type: "image" },
						{ text: "Completed answer", type: "text" },
					],
					error: false,
					evidence: [
						{
							content: "Evidence text",
							context_header: null,
							document_slug: "doc",
							document_title: "Doc",
							erm_multiplier: null,
							erm_state: null,
							id: "ev-cancel",
							page: 1,
						},
					],
					full_text: "Completed answer",
					id: "answer-cancel-race",
					message_id: "assistant-cancel-race",
					reasoning_trace: [],
					segments: [
						{
							evidence_ids: ["ev-cancel"],
							id: "seg-cancel",
							rating: null,
							segment_index: 0,
							text: "Completed answer",
						},
					],
					thread_id: "thread-1",
				});
			});

			await act(async () => {
				await result.current.adapter.onCancel?.();
			});
			expect(result.current.isRunning).toBe(true);
			expect(stopMessageMock).not.toHaveBeenCalled();

			await act(async () => {
				resolveImageFetch({
					blob: async () => new Blob(["png"]),
					ok: true,
				} as Response);
				await Promise.resolve();
				await Promise.resolve();
			});

			await waitFor(() => {
				expect(result.current.isRunning).toBe(false);
				expect(result.current.messages[1]).toMatchObject({
					contentParts: [
						{ image: "blob:cancel-race", type: "image" },
						{ text: "Completed answer", type: "text" },
					],
					status: "complete",
				});
			});
			expect(getMessageEvidence("assistant-cancel-race")).not.toBeNull();
			expect(getMessageSegments("assistant-cancel-race")).not.toBeNull();
		} finally {
			Object.defineProperty(URL, "createObjectURL", {
				configurable: true,
				value: originalCreateObjectUrl,
				writable: true,
			});
		}
	});

	it("ignores async SSE done failure after switching to a new thread", async () => {
		let rejectImageFetch: (reason?: unknown) => void = () => {};
		vi.stubGlobal(
			"fetch",
			vi.fn(
				() =>
					new Promise<Response>((_resolve, reject) => {
						rejectImageFetch = reject;
					}),
			),
		);

		const firstTurn = makeTurnResponse();
		createThreadMock.mockResolvedValueOnce({
			...firstTurn,
			assistant_message: {
				...firstTurn.assistant_message,
				id: "assistant-switch-race",
			},
		});

		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await act(async () => {
			await result.current.adapter.onNew(makeAppendMessage("Show chart"));
		});

		const firstStream = getFirstEventSource();
		act(() => {
			firstStream.emit("done", {
				content_parts: [
					{ image: "/api/v1/assets/switch-race.png", type: "image" },
					{ text: "Completed answer", type: "text" },
				],
				error: false,
				evidence: [],
				full_text: "Completed answer",
				id: "answer-switch-race",
				message_id: "assistant-switch-race",
				reasoning_trace: [],
				segments: [],
				thread_id: "thread-1",
			});
		});

		act(() => {
			result.current.adapter.adapters?.threadList?.onSwitchToNewThread?.();
		});

		let resolveSecondCreate: (response: ThreadTurnResponse) => void = () => {};
		createThreadMock.mockReturnValueOnce(
			new Promise<ThreadTurnResponse>((resolve) => {
				resolveSecondCreate = resolve;
			}),
		);
		let pendingSecond: Promise<void> | undefined;
		act(() => {
			pendingSecond = result.current.adapter.onNew(
				makeAppendMessage("New thread prompt"),
			);
		});
		expect(result.current.isRunning).toBe(true);

		await act(async () => {
			rejectImageFetch(new Error("Image load failed"));
			await Promise.resolve();
			await Promise.resolve();
		});

		expect(result.current.isRunning).toBe(true);
		expect(result.current.messages).toHaveLength(2);
		expect(result.current.messages[0]?.contentParts).toEqual([
			{ text: "New thread prompt", type: "text" },
		]);

		await act(async () => {
			resolveSecondCreate(
				makeTurnResponse({
					assistant_message: {
						...firstTurn.assistant_message,
						id: "assistant-new-thread",
						thread_id: "thread-2",
					},
					thread: makeThreadSummary({ id: "thread-2", title: "Thread 2" }),
					user_message: {
						...firstTurn.user_message,
						content_text: "New thread prompt",
						id: "user-new-thread",
						thread_id: "thread-2",
					},
				}),
			);
			await pendingSecond;
		});

		expect(result.current.adapter.adapters?.threadList?.threadId).toBe(
			"thread-2",
		);
		expect(FakeEventSource.instances).toHaveLength(2);
	});

	it("hydrates answer metadata consistently for both SSE done and loaded history", async () => {
		const turn = makeTurnResponse();
		const sharedEvidence = [
			{
				content: "Evidence snippet",
				context_header: "Section 1",
				document_slug: "bert-paper",
				document_title: "BERT Paper",
				erm_multiplier: null,
				erm_state: null,
				id: "ev-shared",
				page: 2,
			},
		];
		const sharedSegments = [
			{
				evidence_ids: ["ev-shared"],
				id: "seg-shared",
				rating: null,
				segment_index: 0,
				text: "Hydrated answer.",
			},
		];
		const sharedTrace = [
			{
				hop: 1,
				intermediate_answer: "Intermediate",
				sub_query: "Sub-query 1",
				type: "hop" as const,
			},
		];
		const sharedUsage = {
			completion_tokens: 12,
			estimated: false,
			prompt_tokens: 40,
			total_tokens: 52,
		};

		createThreadMock.mockResolvedValue({
			...turn,
			assistant_message: {
				...turn.assistant_message,
				id: "assistant-sse-hydrated",
			},
		});

		const sseHook = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await act(async () => {
			await sseHook.result.current.adapter.onNew(
				makeAppendMessage("What is BERT?"),
			);
		});

		act(() => {
			getFirstEventSource().emit("done", {
				content_parts: [{ text: "Hydrated answer.", type: "text" }],
				context_usage: sharedUsage,
				error: false,
				evidence: sharedEvidence,
				full_text: "Hydrated answer.",
				id: "answer-sse",
				message_id: "assistant-sse-hydrated",
				reasoning_trace: sharedTrace,
				segments: sharedSegments,
				thread_id: "thread-1",
			});
		});

		await waitFor(() => {
			expect(sseHook.result.current.isRunning).toBe(false);
			expect(sseHook.result.current.messages[1]?.status).toBe("complete");
		});

		routeThreadId = "thread-history";
		fetchThreadMock.mockResolvedValue({
			...makeThreadSummary({ id: "thread-history" }),
			messages: [
				{ ...turn.user_message, thread_id: "thread-history" },
				{
					...turn.assistant_message,
					answer: {
						content_parts: [{ text: "Hydrated answer.", type: "text" }],
						context_usage: sharedUsage,
						evidence: sharedEvidence,
						full_text: "Hydrated answer.",
						id: "answer-history",
						message_id: "assistant-history-hydrated",
						reasoning_trace: sharedTrace,
						segments: sharedSegments,
					},
					id: "assistant-history-hydrated",
					selected_route: "multi_hop",
					status: "completed",
					thread_id: "thread-history",
				},
			],
		} satisfies ThreadDetail);

		const historyHook = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await waitFor(() => {
			expect(historyHook.result.current.messages[1]?.status).toBe("complete");
		});

		const sseMessage = sseHook.result.current.messages[1];
		const historyMessage = historyHook.result.current.messages[1];

		expect(sseMessage?.contentParts).toEqual(historyMessage?.contentParts);
		expect(sseMessage?.contextUsage).toEqual(sharedUsage);
		expect(historyMessage?.contextUsage).toEqual(sharedUsage);
		expect(sseMessage?.hopProgress).toEqual(historyMessage?.hopProgress);
		expect(sseMessage?.reasoningTrace).toEqual(historyMessage?.reasoningTrace);
		expect(getMessageEvidence("assistant-sse-hydrated")).toEqual(
			sharedEvidence,
		);
		expect(getMessageEvidence("assistant-history-hydrated")).toEqual(
			sharedEvidence,
		);
		expect(getMessageSegments("assistant-sse-hydrated")).toEqual(
			sharedSegments,
		);
		expect(getMessageSegments("assistant-history-hydrated")).toEqual(
			sharedSegments,
		);
	});

	it("resumes a running persisted thread and stops cleanly when cancelled", async () => {
		const turn = makeTurnResponse();
		fetchThreadMock.mockResolvedValue({
			...makeThreadSummary({ id: "thread-running" }),
			messages: [
				{ ...turn.user_message, thread_id: "thread-running" },
				{
					...turn.assistant_message,
					id: "assistant-running",
					status: "running",
					thread_id: "thread-running",
				},
			],
		} satisfies ThreadDetail);

		routeThreadId = "thread-running";
		const { result } = renderHook(() => useEvidentRuntime(), {
			wrapper: createWrapper(),
		});

		await waitFor(() => {
			expect(result.current.isRunning).toBe(true);
			expect(FakeEventSource.instances).toHaveLength(1);
		});

		const resumedStream = getFirstEventSource();
		expect(resumedStream.url).toBe(
			"/api/v1/threads/thread-running/messages/assistant-running/events",
		);
		act(() => {
			resumedStream.emit("content_parts", {
				parts: [{ text: "Resumed snapshot", type: "text" }],
			});
		});
		await waitFor(() => {
			expect(result.current.messages[1]?.contentParts).toEqual([
				{ text: "Resumed snapshot", type: "text" },
			]);
		});

		await act(async () => {
			await result.current.adapter.onCancel?.();
		});

		expect(resumedStream.close).toHaveBeenCalled();
		expect(result.current.isRunning).toBe(false);
		expect(FakeEventSource.instances).toHaveLength(1);
	});
});
