"use client";

import { type FC, useCallback, useEffect, useMemo, useRef } from "react";
import { useEvidencePanel } from "@/components/chat/evidence-context";
import {
	Accordion,
	AccordionContent,
	AccordionItem,
	AccordionTrigger,
} from "@/components/ui/accordion";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
	Drawer,
	DrawerContent,
	DrawerHeader,
	DrawerTitle,
} from "@/components/ui/drawer";
import { XIcon } from "@/components/ui/icons";
import { ScrollArea } from "@/components/ui/scroll-area";
import { useIsMobile } from "@/hooks/use-mobile";
import { cn } from "@/lib/utils";

export interface EvidencePanelData {
	content: string;
	context_header: string | null;
	document_slug: string | null;
	document_title: string | null;
	erm_multiplier: number | null;
	erm_state: "boost" | "penalty" | null;
	id: string;
	page: number | null;
}

interface EvidenceSidepanelProps {
	activeEvidenceId: string | null;
	evidence: EvidencePanelData[] | null;
	onClose: () => void;
	open: boolean;
}

const EvidenceAccordionItem: FC<{ item: EvidencePanelData; index: number }> = ({
	item,
	index,
}) => (
	<AccordionItem className="min-w-0" value={item.id}>
		<AccordionTrigger className="min-w-0 gap-3 px-4 py-3 hover:no-underline">
			<div className="flex min-w-0 flex-1 items-center gap-3 text-left">
				<span className="flex size-7 shrink-0 items-center justify-center rounded-md bg-muted font-medium text-muted-foreground text-xs tabular-nums">
					{index + 1}
				</span>
				<span
					className="min-w-0 flex-1 truncate font-medium text-sm"
					title={item.document_title ?? "Untitled source"}
				>
					{item.document_title ?? "Untitled source"}
				</span>
				{typeof item.page === "number" && Number.isFinite(item.page) ? (
					<span className="shrink-0 text-muted-foreground text-xs tabular-nums">
						p. {item.page}
					</span>
				) : null}
			</div>
		</AccordionTrigger>
		<AccordionContent>
			<div className="min-w-0 space-y-3 px-4 pb-4">
				{item.erm_state ? (
					<div className="flex items-center gap-2">
						<Badge
							className={cn(
								item.erm_state === "boost"
									? "bg-emerald-500/15 text-emerald-700"
									: "bg-rose-500/15 text-rose-700",
							)}
							variant="secondary"
						>
							{item.erm_state === "boost" ? "ERM boost" : "ERM penalty"}
						</Badge>
						{item.erm_multiplier === null ? null : (
							<span className="text-sidebar-foreground/50 text-xs tabular-nums">
								x{item.erm_multiplier.toFixed(2)}
							</span>
						)}
					</div>
				) : null}
				<p className="wrap-break-word text-foreground/90 text-pretty text-sm leading-relaxed">
					{item.content}
				</p>
				{item.context_header ? (
					<details className="text-muted-foreground text-xs">
						<summary className="cursor-pointer">Passage context</summary>
						<p className="mt-2 wrap-break-word leading-relaxed">
							{item.context_header}
						</p>
					</details>
				) : null}
			</div>
		</AccordionContent>
	</AccordionItem>
);

const EvidenceSidepanel: FC<EvidenceSidepanelProps> = ({
	evidence,
	activeEvidenceId,
	open,
	onClose,
}) => {
	const isMobile = useIsMobile();
	const lastEvidence = useRef(evidence);
	useEffect(() => {
		if (evidence) lastEvidence.current = evidence;
	}, [evidence]);
	const visibleEvidence = evidence ?? lastEvidence.current;
	const { clearEvidence, selectedMessageId, selectEvidence } =
		useEvidencePanel();

	const handleClose = useCallback(() => {
		clearEvidence();
		onClose();
	}, [clearEvidence, onClose]);

	const handleKeyDown = useCallback(
		(e: React.KeyboardEvent) => {
			if (e.key === "Escape") {
				onClose();
			}
		},
		[onClose],
	);

	const handleOpenChange = useCallback<
		NonNullable<React.ComponentProps<typeof Drawer>["onOpenChange"]>
	>(
		(nextOpen) => {
			if (!nextOpen) {
				handleClose();
			}
		},
		[handleClose],
	);

	const handleValueChange = useCallback<
		NonNullable<React.ComponentProps<typeof Accordion>["onValueChange"]>
	>(
		(value) => {
			const id = Array.isArray(value) ? value[0] : undefined;
			if (!id || id === activeEvidenceId) {
				clearEvidence();
				return;
			}
			if (selectedMessageId) {
				selectEvidence(selectedMessageId, [id]);
			} else {
				clearEvidence();
			}
		},
		[activeEvidenceId, clearEvidence, selectedMessageId, selectEvidence],
	);

	const accordionValue = useMemo(
		() => (activeEvidenceId ? [activeEvidenceId] : []),
		[activeEvidenceId],
	);

	const accordionContent = useMemo(
		() => (
			<Accordion
				className="overflow-hidden"
				onValueChange={handleValueChange}
				value={accordionValue}
			>
				{visibleEvidence?.map((item, index) => (
					<EvidenceAccordionItem index={index} item={item} key={item.id} />
				))}
			</Accordion>
		),
		[accordionValue, visibleEvidence, handleValueChange],
	);

	if (isMobile) {
		return (
			<Drawer onOpenChange={handleOpenChange} open={open}>
				<DrawerContent className="bg-sidebar text-sidebar-foreground">
					<DrawerHeader className="border-sidebar-border border-b pb-2">
						<DrawerTitle className="text-sidebar-foreground">
							Evidence
						</DrawerTitle>
					</DrawerHeader>
					<ScrollArea className="min-h-0 flex-1">{accordionContent}</ScrollArea>
				</DrawerContent>
			</Drawer>
		);
	}

	return (
		<section
			aria-hidden={!open}
			aria-label="Evidence details"
			inert={!open}
			className={cn(
				"mr-2 flex w-[23.5rem] shrink-0 flex-col overflow-hidden rounded-sm border border-sidebar-border bg-sidebar text-sidebar-foreground transition-[transform,opacity] duration-300 ease-[cubic-bezier(0.32,0.72,0,1)] motion-reduce:transform-none motion-reduce:duration-100",
				open
					? "translate-x-0 opacity-100"
					: "pointer-events-none translate-x-4 opacity-0",
			)}
			onKeyDown={handleKeyDown}
		>
			<div className="flex shrink-0 items-center justify-between border-sidebar-border border-b px-4 py-3">
				<div>
					<h2 className="font-semibold text-sm">Evidence</h2>
					<p className="mt-0.5 text-muted-foreground text-xs">
						{visibleEvidence?.length ?? 0} cited passages
					</p>
				</div>
				<Button
					aria-label="Close evidence panel"
					className="relative size-6 before:absolute before:-inset-2 before:content-[''] active:scale-96"
					onClick={handleClose}
					size="icon"
					variant="ghost"
				>
					<XIcon className="size-3.5" />
				</Button>
			</div>
			<ScrollArea className="min-h-0 flex-1">{accordionContent}</ScrollArea>
		</section>
	);
};

export { EvidenceSidepanel };
