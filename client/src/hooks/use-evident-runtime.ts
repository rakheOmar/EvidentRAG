import type {
	AppendMessage,
	ExternalStoreAdapter,
	ThreadAssistantMessagePart,
} from "@assistant-ui/react";
import { useExternalStoreRuntime } from "@assistant-ui/react";
import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router";
import { useErrorFeedback } from "@/components/error-feedback";
import {
	appendThreadMessage,
	createThread,
	fetchThread,
	queryKeys,
	stopMessage,
	useThreadHistory,
} from "@/lib/api";
import { toDisplayContentParts } from "@/lib/content-parts";
import { asAppError } from "@/lib/errors";
import { setMessageEvidence } from "@/lib/evidence-store";
import { convertEvidentMessage } from "@/lib/message-utils";
import {
	createRuntimeStreamSession,
	type RuntimeStreamSession,
} from "@/lib/runtime-stream-session";
import { setMessageSegments } from "@/lib/segments-store";
import type {
	ContextUsage,
	DoneEvent,
	Evidence,
	EvidentChatMessage,
	HopProgressEvent,
	ReasoningTraceEntry,
	RouteSelectedEvent,
	Segment,
	ThreadMessage,
	ThreadTurnResponse,
} from "@/lib/types";

function getMessageText(message: AppendMessage): string {
	return message.content
		.filter((part) => part.type === "text")
		.map((part) => part.text)
		.join(" ")
		.trim();
}

function toAssistantStatus(
	message: ThreadMessage,
): EvidentChatMessage["status"] {
	if (message.role !== "assistant") {
		return "complete";
	}
	if (message.status === "failed") {
		return "error";
	}
	if (message.status === "cancelled") {
		return "cancelled";
	}
	if (message.status === "completed") {
		return "complete";
	}
	return "running";
}

function extractHopProgress(
	reasoningTrace: readonly ReasoningTraceEntry[],
): HopProgressEvent[] {
	return reasoningTrace
		.filter(
			(t): t is Extract<ReasoningTraceEntry, { type: "hop" }> =>
				t.type === "hop",
		)
		.map((t) => ({
			hop: t.hop,
			intermediate_answer: t.intermediate_answer,
			sub_query: t.sub_query,
		}));
}

interface HydratedAnswer {
	contentParts: ThreadAssistantMessagePart[];
	contextUsage: ContextUsage | undefined;
	evidence: Evidence[] | undefined;
	hopProgress: HopProgressEvent[];
	reasoningTrace: ReasoningTraceEntry[] | undefined;
	segments: Segment[] | undefined;
}

interface HydratableAnswer {
	content_parts?: ThreadAssistantMessagePart[];
	context_usage?: ContextUsage | null;
	evidence?: Evidence[];
	full_text?: string;
	reasoning_trace?: ReasoningTraceEntry[];
	segments?: Segment[];
}

async function hydrateAnswerDetail(
	answer: HydratableAnswer,
): Promise<HydratedAnswer> {
	const rawParts =
		answer.content_parts && answer.content_parts.length > 0
			? answer.content_parts
			: answer.full_text
				? [{ text: answer.full_text, type: "text" as const }]
				: [];
	const contentParts = await toDisplayContentParts(rawParts);
	const reasoningTrace = answer.reasoning_trace;
	return {
		contentParts,
		contextUsage: answer.context_usage ?? undefined,
		evidence: answer.evidence,
		hopProgress: extractHopProgress(reasoningTrace ?? []),
		reasoningTrace,
		segments: answer.segments,
	};
}

function applyAnswerStores(
	messageId: string,
	hydrated: Pick<HydratedAnswer, "evidence" | "segments">,
) {
	if (hydrated.segments) {
		setMessageSegments(messageId, hydrated.segments);
	}
	if (hydrated.evidence) {
		setMessageEvidence(messageId, hydrated.evidence);
	}
}

function mergeHydratedAnswer(
	entry: EvidentChatMessage,
	hydrated: HydratedAnswer,
	status?: EvidentChatMessage["status"],
): EvidentChatMessage {
	return {
		...entry,
		contentParts: hydrated.contentParts,
		contextUsage: hydrated.contextUsage,
		hopProgress: hydrated.hopProgress,
		reasoningTrace: hydrated.reasoningTrace,
		...(status !== undefined && { status }),
	};
}

function displayTextParts(
	parts: ThreadAssistantMessagePart[],
	displayedText: string,
): ThreadAssistantMessagePart[] {
	let offset = 0;
	return parts.map((part) => {
		if (part.type !== "text") return part;
		const text = (part as { text: string }).text;
		const displayed = displayedText.slice(offset, offset + text.length);
		offset += text.length;
		return { ...part, text: displayed };
	});
}

interface HydratedRuntimeMessage {
	hydrated: HydratedAnswer | null;
	message: EvidentChatMessage;
}

async function toHydratedRuntimeMessage(
	message: ThreadMessage,
): Promise<HydratedRuntimeMessage> {
	if (message.role !== "assistant") {
		return {
			hydrated: null,
			message: {
				contentParts: [{ text: message.content_text, type: "text" }],
				createdAt: new Date(message.created_at),
				hopProgress: [],
				id: message.id,
				messageId: message.id,
				reasoningTrace: [],
				role: message.role,
				route: undefined,
				status: toAssistantStatus(message),
				subQueries: message.sub_queries,
				threadId: message.thread_id,
			},
		};
	}

	const baseMessage: EvidentChatMessage = {
		contentParts: [],
		createdAt: new Date(message.created_at),
		hopProgress: [],
		id: message.id,
		messageId: message.id,
		reasoningTrace: [],
		role: message.role,
		route: message.selected_route ?? undefined,
		status: toAssistantStatus(message),
		subQueries: message.sub_queries,
		threadId: message.thread_id,
	};

	const answer = message.answer ?? null;
	if (!answer) {
		return { hydrated: null, message: baseMessage };
	}

	const hydrated = await hydrateAnswerDetail(answer);
	return {
		hydrated,
		message: mergeHydratedAnswer(baseMessage, hydrated),
	};
}

function replacePendingMessages(
	current: EvidentChatMessage[],
	response: ThreadTurnResponse,
	queryText: string,
) {
	const next = [...current];
	if (next.length >= 2) {
		next.splice(next.length - 2, 2);
	}
	next.push(
		{
			contentParts: [{ text: queryText, type: "text" }],
			createdAt: new Date(response.user_message.created_at),
			id: response.user_message.id,
			messageId: response.user_message.id,
			role: "user",
			status: "complete",
			threadId: response.thread.id,
		},
		{
			contentParts: [{ text: "Starting...", type: "reasoning" }],
			createdAt: new Date(response.assistant_message.created_at),
			id: response.assistant_message.id,
			messageId: response.assistant_message.id,
			role: "assistant",
			status: "running",
			subQueries: response.assistant_message.sub_queries,
			threadId: response.thread.id,
		},
	);
	return next;
}

type RunPhase =
	| "idle"
	| "submitting"
	| "streaming"
	| "hydrating"
	| "reconciling"
	| "disconnected";

interface RuntimeLifecycle {
	activeMessageId: string | undefined;
	activeThreadId: string | undefined;
	streamSession: RuntimeStreamSession | null;
	loadToken: number;
	mounted: boolean;
	runPhase: RunPhase;
	runToken: number;
	cancelledSubmissionTokens: Set<number>;
}

export function useEvidentRuntime() {
	const navigate = useNavigate();
	const { threadId: routeThreadId } = useParams<{ threadId?: string }>();
	const [currentThreadId, setCurrentThreadId] = useState<string | undefined>();
	const [isRunning, setIsRunning] = useState(false);
	const [messages, setMessages] = useState<EvidentChatMessage[]>([]);
	const messagesRef = useRef(messages);
	messagesRef.current = messages;
	const lifecycleRef = useRef<RuntimeLifecycle>({
		activeMessageId: undefined,
		activeThreadId: undefined,
		streamSession: null,
		loadToken: 0,
		mounted: false,
		runPhase: "idle",
		runToken: 0,
		cancelledSubmissionTokens: new Set(),
	});
	const queryClient = useQueryClient();
	const { notify } = useErrorFeedback();
	const historyQuery = useThreadHistory();
	const lastHistoryErrorRef = useRef<unknown>(null);

	const closeEventSource = useCallback((target?: EventSource) => {
		const session = lifecycleRef.current.streamSession;
		if (!session || (target && session.eventSource !== target)) {
			return;
		}
		session.close();
		lifecycleRef.current.streamSession = null;
	}, []);

	const cancelActiveRun = useCallback(() => {
		closeEventSource();
		lifecycleRef.current.runToken += 1;
		lifecycleRef.current.runPhase = "idle";
	}, [closeEventSource]);

	const isRunCurrent = useCallback((token: number) => {
		return (
			lifecycleRef.current.mounted && lifecycleRef.current.runToken === token
		);
	}, []);

	const isLoadCurrent = useCallback((token: number) => {
		return (
			lifecycleRef.current.mounted && lifecycleRef.current.loadToken === token
		);
	}, []);

	const resetThreadState = useCallback(() => {
		cancelActiveRun();
		lifecycleRef.current.loadToken += 1;
		lifecycleRef.current.activeMessageId = undefined;
		lifecycleRef.current.activeThreadId = undefined;
		setCurrentThreadId(undefined);
		setMessages([]);
		setIsRunning(false);
	}, [cancelActiveRun]);

	useEffect(() => {
		lifecycleRef.current.mounted = true;
		return () => {
			lifecycleRef.current.mounted = false;
			cancelActiveRun();
			lifecycleRef.current.loadToken += 1;
		};
	}, [cancelActiveRun]);

	useEffect(() => {
		if (
			historyQuery.error &&
			historyQuery.error !== lastHistoryErrorRef.current
		) {
			lastHistoryErrorRef.current = historyQuery.error;
			notify(historyQuery.error);
		}
	}, [historyQuery.error, notify]);

	const onCancel = useCallback(async () => {
		if (lifecycleRef.current.runPhase === "hydrating") {
			return;
		}
		const { activeMessageId, activeThreadId } = lifecycleRef.current;
		if (lifecycleRef.current.runPhase === "submitting") {
			lifecycleRef.current.cancelledSubmissionTokens.add(
				lifecycleRef.current.runToken,
			);
		}
		cancelActiveRun();
		lifecycleRef.current.loadToken += 1;
		const cancelToken = lifecycleRef.current.runToken;
		setIsRunning(false);
		if (!(activeThreadId && activeMessageId)) {
			return;
		}
		lifecycleRef.current.activeMessageId = undefined;
		try {
			await stopMessage(activeThreadId, activeMessageId);
			if (lifecycleRef.current.mounted) {
				setMessages((current) =>
					current.map((entry) =>
						entry.id === activeMessageId
							? { ...entry, status: "cancelled" as const }
							: entry,
					),
				);
			}
		} catch (error: unknown) {
			if (
				lifecycleRef.current.mounted &&
				lifecycleRef.current.runToken === cancelToken
			) {
				// The server may still be running the message: resume watching it.
				setIsRunning(true);
				notify(error);
			}
		}
	}, [cancelActiveRun, notify]);

	const setRuntimeMessages = useCallback(
		(nextMessages: readonly EvidentChatMessage[]) => {
			setMessages([...nextMessages]);
		},
		[],
	);

	const onSwitchToNewThread = useCallback(() => {
		resetThreadState();
		navigate("/chat");
	}, [navigate, resetThreadState]);

	const onSwitchToThread = useCallback(
		(threadId: string) => {
			navigate(`/chat/${threadId}`);
		},
		[navigate],
	);

	const onDeleteThread = useCallback(async (_threadId: string) => {
		// EvidentRAG does not expose thread deletion yet.
	}, []);

	const loadThread = useCallback(
		async (threadId: string, preserveRunningMessageId?: string) => {
			const loadToken = ++lifecycleRef.current.loadToken;
			try {
				const thread = await fetchThread(threadId);
				if (!isLoadCurrent(loadToken)) {
					return "stale" as const;
				}
				const hydratedMessages = await Promise.all(
					thread.messages.map(toHydratedRuntimeMessage),
				);
				if (!isLoadCurrent(loadToken)) {
					return "stale" as const;
				}
				for (const { hydrated, message } of hydratedMessages) {
					if (hydrated) {
						applyAnswerStores(message.id, hydrated);
					}
				}
				const partialMessage = preserveRunningMessageId
					? messagesRef.current.find(
							(message) => message.id === preserveRunningMessageId,
						)
					: undefined;
				const runtimeMessages = hydratedMessages.map(({ message }) => {
					if (
						message.id !== preserveRunningMessageId ||
						message.status !== "running" ||
						!partialMessage
					) {
						return message;
					}
					return {
						...message,
						contentParts: partialMessage.contentParts,
						generating: partialMessage.generating,
						hopProgress: partialMessage.hopProgress,
						reasoningTrace: partialMessage.reasoningTrace,
					};
				});
				lifecycleRef.current.activeThreadId = thread.id;
				setCurrentThreadId(thread.id);
				const stillRunning = runtimeMessages.some(
					(message) => message.status === "running",
				);
				setIsRunning(stillRunning);
				setMessages(runtimeMessages);
				return stillRunning ? ("running" as const) : ("complete" as const);
			} catch (error: unknown) {
				if (!isLoadCurrent(loadToken)) {
					return "stale" as const;
				}
				if (!preserveRunningMessageId) {
					lifecycleRef.current.activeThreadId = undefined;
				}
				notify(error);
				return "failed" as const;
			}
		},
		[isLoadCurrent, notify],
	);

	const reconcileClosedStream = useCallback(
		async (threadId: string, messageId: string, runToken: number) => {
			if (!isRunCurrent(runToken)) return;
			lifecycleRef.current.runPhase = "reconciling";
			const state = await loadThread(threadId, messageId);
			if (!isRunCurrent(runToken)) return;
			if (state === "complete") {
				lifecycleRef.current.activeMessageId = undefined;
			}
			lifecycleRef.current.runPhase = "disconnected";
			queryClient.invalidateQueries({ queryKey: queryKeys.threads });
			queryClient.invalidateQueries({ queryKey: queryKeys.thread(threadId) });
		},
		[isRunCurrent, loadThread, queryClient],
	);

	useEffect(() => {
		if (routeThreadId === undefined) {
			resetThreadState();
			return;
		}
		if (lifecycleRef.current.activeThreadId === routeThreadId) {
			return;
		}
		resetThreadState();
		void loadThread(routeThreadId);
		return () => {
			lifecycleRef.current.loadToken += 1;
		};
	}, [loadThread, resetThreadState, routeThreadId]);

	const onNew = useCallback(
		async (message: AppendMessage) => {
			const queryText = getMessageText(message);
			if (!queryText) {
				return;
			}
			const optimisticUserId = crypto.randomUUID();
			const optimisticAssistantId = crypto.randomUUID();

			setMessages((current) => [
				...current,
				{
					contentParts: [{ text: queryText, type: "text" }],
					createdAt: new Date(),
					id: optimisticUserId,
					role: "user",
					status: "complete",
				},
				{
					contentParts: [],
					createdAt: new Date(),
					generating: false,
					hopProgress: [],
					id: optimisticAssistantId,
					reasoningTrace: [],
					role: "assistant",
					status: "running",
					subQueries: [],
				},
			]);

			setIsRunning(true);
			closeEventSource();
			const runToken = ++lifecycleRef.current.runToken;
			lifecycleRef.current.runPhase = "submitting";
			lifecycleRef.current.loadToken += 1;

			let response: ThreadTurnResponse;
			try {
				response = currentThreadId
					? await appendThreadMessage(currentThreadId, queryText)
					: await createThread(queryText);
			} catch (error: unknown) {
				if (!isRunCurrent(runToken)) {
					lifecycleRef.current.cancelledSubmissionTokens.delete(runToken);
					return;
				}
				lifecycleRef.current.runPhase = "idle";
				const appError = notify(error);
				if (appError.presentation === "inline") {
					setMessages((current) =>
						current.map((entry) =>
							entry.id === optimisticAssistantId
								? {
										...entry,
										contentParts: [{ text: appError.message, type: "text" }],
										status: "error",
									}
								: entry,
						),
					);
				}
				setIsRunning(false);
				return;
			}
			if (!isRunCurrent(runToken)) {
				if (lifecycleRef.current.cancelledSubmissionTokens.delete(runToken)) {
					void stopMessage(response.thread.id, response.assistant_message.id)
						.then((stopResponse) => {
							if (!lifecycleRef.current.mounted) {
								return;
							}
							const confirmedCancelled = stopResponse.status === "cancelled";
							setMessages((current) =>
								current.map((entry) =>
									entry.id === optimisticAssistantId
										? {
												...entry,
												contentParts: !confirmedCancelled
													? [
															{
																text: `Cancellation was not confirmed (server status: ${stopResponse.status}).`,
																type: "text",
															},
														]
													: entry.contentParts,
												status: confirmedCancelled ? "cancelled" : "error",
											}
										: entry,
								),
							);
						})
						.catch((error: unknown) => {
							if (!lifecycleRef.current.mounted) {
								return;
							}
							setMessages((current) =>
								current.map((entry) =>
									entry.id === optimisticAssistantId
										? {
												...entry,
												contentParts: [
													{ text: asAppError(error).message, type: "text" },
												],
												status: "error",
											}
										: entry,
								),
							);
						});
				}
				return;
			}

			lifecycleRef.current.activeThreadId = response.thread.id;
			setCurrentThreadId(response.thread.id);
			setMessages((current) =>
				replacePendingMessages(current, response, queryText),
			);
			if (routeThreadId !== response.thread.id) {
				navigate(`/chat/${response.thread.id}`);
			}

			const assistantMessageId = response.assistant_message.id;
			const threadId = response.thread.id;
			lifecycleRef.current.activeMessageId = assistantMessageId;
			lifecycleRef.current.runPhase = "streaming";
			const session = createRuntimeStreamSession({
				url: `/api/v1/threads/${threadId}/messages/${assistantMessageId}/events`,
				messageId: assistantMessageId,
				isCurrent: () => isRunCurrent(runToken),
				isStreaming: () => lifecycleRef.current.runPhase === "streaming",
				setMessages,
				onDisplayedText: (parts, text, push) =>
					push(
						(entry) => ({
							...entry,
							contentParts: displayTextParts(parts, text),
							generating: entry.generating || text.length > 0,
							status: "running",
						}),
						"displayed_text",
					),
				onContentParts: (parts, push) => {
					const stepText = parts
						.filter((part) => part.type === "reasoning")
						.map((part) => (part as { text?: string }).text ?? "")
						.join(" ")
						.trim();
					push((entry) => {
						const trace = entry.reasoningTrace ?? [];
						const last = trace.at(-1);
						const exists = last?.type === "step" && last.text === stepText;
						return {
							...entry,
							contentParts: entry.contentParts,
							generating:
								entry.generating || parts.some((part) => part.type === "text"),
							reasoningTrace:
								stepText && !exists
									? [...trace, { text: stepText, type: "step" }]
									: trace,
							status: "running",
						};
					});
				},
				events: {
					route_selected: (data, push) => {
						const payload = JSON.parse(data) as RouteSelectedEvent;
						push((entry) => ({
							...entry,
							route: payload.route,
							subQueries: payload.sub_queries,
						}));
					},
					hop_progress: (data, push) => {
						const payload = JSON.parse(data) as HopProgressEvent;
						const hopEntry: ReasoningTraceEntry = {
							hop: payload.hop,
							intermediate_answer: payload.intermediate_answer,
							sub_query: payload.sub_query,
							type: "hop",
						};
						push((entry) => {
							const trace = entry.reasoningTrace ?? [];
							const last = trace.at(-1);
							return {
								...entry,
								hopProgress: [...(entry.hopProgress ?? []), payload],
								reasoningTrace:
									last?.type === "hop" && last.hop === payload.hop
										? trace
										: [...trace, hopEntry],
							};
						});
					},
				},
				onTerminal: (data, apply) => {
					lifecycleRef.current.streamSession = null;
					lifecycleRef.current.activeMessageId = undefined;
					lifecycleRef.current.runPhase = "hydrating";

					void (async () => {
						const payload = JSON.parse(data) as DoneEvent;

						if (payload.cancelled) {
							apply((entry) => ({ ...entry, status: "cancelled" }));
						} else if (payload.error) {
							apply((entry) => ({
								...entry,
								contentParts: payload.error_message
									? [{ text: payload.error_message, type: "text" }]
									: entry.contentParts,
								status: "error",
							}));
						} else {
							const hydrated = await hydrateAnswerDetail(payload);
							if (!isRunCurrent(runToken)) return;
							applyAnswerStores(assistantMessageId, hydrated);
							apply((entry) =>
								mergeHydratedAnswer(entry, hydrated, "complete"),
							);
						}

						lifecycleRef.current.runPhase = "idle";
						setIsRunning(false);
						queryClient.invalidateQueries({ queryKey: queryKeys.threads });
						queryClient.invalidateQueries({
							queryKey: queryKeys.thread(threadId),
						});
					})().catch((error: unknown) => {
						if (!isRunCurrent(runToken)) return;
						lifecycleRef.current.activeMessageId = undefined;
						lifecycleRef.current.runPhase = "idle";
						apply((entry) => ({
							...entry,
							contentParts: [{ text: asAppError(error).message, type: "text" }],
							status: "error",
						}));
						setIsRunning(false);
					});
				},
				onError: () => {
					lifecycleRef.current.streamSession = null;
					void reconcileClosedStream(threadId, assistantMessageId, runToken);
				},
			});
			lifecycleRef.current.streamSession = session;
		},
		[
			closeEventSource,
			currentThreadId,
			isRunCurrent,
			navigate,
			notify,
			queryClient,
			reconcileClosedStream,
			routeThreadId,
		],
	);

	useEffect(() => {
		if (
			!(
				currentThreadId &&
				isRunning &&
				!lifecycleRef.current.streamSession &&
				lifecycleRef.current.runPhase === "idle"
			)
		) {
			return;
		}
		const runningMessage = messagesRef.current.find(
			(message) =>
				message.role === "assistant" &&
				message.status === "running" &&
				message.messageId,
		);
		const messageId = runningMessage?.messageId;
		if (!runningMessage || !messageId) {
			return;
		}

		const runToken = ++lifecycleRef.current.runToken;
		lifecycleRef.current.runPhase = "streaming";
		lifecycleRef.current.activeMessageId = messageId;
		const session = createRuntimeStreamSession({
			url: `/api/v1/threads/${currentThreadId}/messages/${messageId}/events`,
			messageId: runningMessage.id,
			isCurrent: () => isRunCurrent(runToken),
			isStreaming: () => lifecycleRef.current.runPhase === "streaming",
			setMessages,
			onDisplayedText: (parts, text, push) =>
				push((message) => ({
					...message,
					contentParts: displayTextParts(parts, text),
				})),
			onTerminal: () => {
				lifecycleRef.current.streamSession = null;
				lifecycleRef.current.activeMessageId = undefined;
				lifecycleRef.current.runPhase = "idle";
				setIsRunning(false);
				void loadThread(currentThreadId);
				queryClient.invalidateQueries({ queryKey: queryKeys.threads });
			},
			onError: () => {
				lifecycleRef.current.streamSession = null;
				void reconcileClosedStream(currentThreadId, messageId, runToken);
			},
		});
		lifecycleRef.current.streamSession = session;

		return () => {
			closeEventSource(session.eventSource);
			if (
				lifecycleRef.current.runToken === runToken &&
				lifecycleRef.current.runPhase === "streaming"
			) {
				lifecycleRef.current.runToken += 1;
				lifecycleRef.current.runPhase = "idle";
			}
		};
	}, [
		closeEventSource,
		currentThreadId,
		isRunCurrent,
		isRunning,
		loadThread,
		queryClient,
		reconcileClosedStream,
	]);

	const adapter = useMemo<ExternalStoreAdapter<EvidentChatMessage>>(
		() => ({
			adapters: {
				threadList: {
					isLoading: historyQuery.isLoading,
					onDelete: onDeleteThread,
					onSwitchToNewThread,
					onSwitchToThread,
					threadId: currentThreadId,
					threads:
						historyQuery.data?.map((thread) => ({
							id: thread.id,
							lastMessageAt: new Date(thread.updated_at),
							remoteId: thread.id,
							status: "regular" as const,
							title: thread.title,
						})) ?? [],
				},
			},
			convertMessage: convertEvidentMessage,
			isRunning,
			messages,
			onCancel,
			onNew,
			setMessages: setRuntimeMessages,
		}),
		[
			currentThreadId,
			historyQuery.data,
			historyQuery.isLoading,
			isRunning,
			messages,
			onCancel,
			onDeleteThread,
			onNew,
			onSwitchToNewThread,
			onSwitchToThread,
			setRuntimeMessages,
		],
	);

	const runtime = useExternalStoreRuntime(adapter);

	return { adapter, isRunning, messages, runtime };
}
