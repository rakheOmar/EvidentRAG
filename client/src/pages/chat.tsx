import { AssistantRuntimeProvider, useAuiState } from "@assistant-ui/react";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Thread } from "@/components/assistant-ui/thread";
import { Header } from "@/components/chat/chat-header";
import { AppShell, useSidebarState } from "@/components/chat/chat-sidebar";
import {
	EvidencePanelProvider,
	useEvidencePanel,
} from "@/components/chat/evidence-context";
import { EvidenceSidepanel } from "@/components/chat/evidence-sidepanel";
import { useEvidentRuntime } from "@/hooks/use-evident-runtime";
import { getMessageEvidence } from "@/lib/evidence-store";
import { cn } from "@/lib/utils";

const ChatLayout = () => {
	const { collapsed: sidebarCollapsed, setCollapsed: setSidebarCollapsed } =
		useSidebarState();
	const [panelDismissed, setPanelDismissed] = useState(true);
	const { clearEvidence, selectedEvidenceIds, selectedMessageId } =
		useEvidencePanel();
	const threadId = useAuiState((s) => s.threads.mainThreadId ?? null);

	const evidence = useMemo(() => {
		if (!(threadId && selectedMessageId)) {
			return null;
		}
		return getMessageEvidence(selectedMessageId);
	}, [selectedMessageId, threadId]);

	const showPanel = evidence !== null && evidence.length > 0 && !panelDismissed;

	useEffect(() => {
		if (selectedEvidenceIds.length > 0) {
			setPanelDismissed(false);
		}
	}, [selectedEvidenceIds]);

	const handleClosePanel = useCallback(() => {
		setPanelDismissed(true);
		clearEvidence();
	}, [clearEvidence]);

	const handleToggleSidebar = useCallback(() => {
		setSidebarCollapsed((prev) => !prev);
	}, [setSidebarCollapsed]);

	return (
		<AppShell collapsed={sidebarCollapsed}>
			<div className="chat-surface flex flex-1 flex-col overflow-hidden rounded-lg">
				<Header
					onToggleSidebar={handleToggleSidebar}
					sidebarCollapsed={sidebarCollapsed}
				/>
				<div className="flex flex-1 overflow-hidden">
					<main className="min-w-0 flex-1 overflow-hidden">
						<Thread key={threadId ?? "no-thread"} />
					</main>
					<aside
						className={cn(
							"hidden min-w-0 shrink-0 items-stretch overflow-hidden py-2 transition-[width] duration-300 ease-[cubic-bezier(0.32,0.72,0,1)] motion-reduce:transition-none md:flex",
							showPanel ? "w-96" : "w-0",
						)}
					>
						<EvidenceSidepanel
							activeEvidenceId={selectedEvidenceIds[0] ?? null}
							evidence={evidence}
							onClose={handleClosePanel}
							open={showPanel}
						/>
					</aside>
				</div>
			</div>
		</AppShell>
	);
};

const ChatLayoutWrapper = () => {
	const { runtime } = useEvidentRuntime();

	return (
		<AssistantRuntimeProvider runtime={runtime}>
			<EvidencePanelProvider>
				<ChatLayout />
			</EvidencePanelProvider>
		</AssistantRuntimeProvider>
	);
};

export const ChatPage = () => <ChatLayoutWrapper />;
