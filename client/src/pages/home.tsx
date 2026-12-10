import {
	RiArrowRightLine,
	RiFileTextLine,
	RiSparklingLine,
} from "@remixicon/react";
import { Link } from "react-router";

export function HomePage() {
	return (
		<main className="relative flex min-h-screen flex-col overflow-hidden bg-background text-foreground">
			<div
				aria-hidden="true"
				className="pointer-events-none absolute inset-0 bg-[radial-gradient(ellipse_at_50%_0%,color-mix(in_oklch,var(--primary)_9%,transparent),transparent_58%)]"
			/>
			<header className="relative mx-auto flex w-full max-w-6xl items-center justify-between px-6 py-6 sm:px-10">
				<Link
					className="flex items-center gap-2.5 font-semibold tracking-tight"
					to="/"
				>
					<span className="flex size-8 items-center justify-center rounded-lg bg-primary text-primary-foreground">
						<RiSparklingLine className="size-4" />
					</span>
					EvidentRAG
				</Link>
				<nav className="flex items-center gap-5 text-sm">
					<Link
						className="text-muted-foreground transition-colors hover:text-foreground"
						to="/documents"
					>
						Documents
					</Link>
					<Link
						className="font-medium text-foreground transition-colors hover:text-primary"
						to="/chat"
					>
						Open chat <span aria-hidden="true">↗</span>
					</Link>
				</nav>
			</header>

			<section className="relative mx-auto flex w-full max-w-6xl flex-1 flex-col items-center justify-center px-6 pb-20 pt-10 text-center sm:px-10 sm:pt-0">
				<div className="mb-7 inline-flex items-center gap-2 rounded-full border border-border/70 bg-card/70 px-3.5 py-1.5 text-xs font-medium text-muted-foreground shadow-sm">
					<span className="size-1.5 rounded-full bg-primary" />
					Answers grounded in your knowledge
				</div>
				<h1 className="max-w-3xl text-balance font-semibold text-4xl leading-[1.08] tracking-[-0.045em] sm:text-6xl lg:text-7xl">
					Your documents, <span className="text-primary">made clear.</span>
				</h1>
				<p className="mt-6 max-w-xl text-pretty text-base leading-7 text-muted-foreground sm:text-lg">
					Ask questions across your files and get thoughtful answers you can
					trace back to the source.
				</p>
				<div className="mt-9 flex flex-col items-center gap-3 sm:flex-row">
					<Link
						className="inline-flex h-11 items-center gap-2 rounded-lg bg-primary px-5 font-medium text-primary-foreground shadow-sm transition hover:bg-primary/85"
						to="/chat"
					>
						Start a conversation <RiArrowRightLine className="size-4" />
					</Link>
					<Link
						className="inline-flex h-11 items-center gap-2 rounded-lg border border-border bg-card/70 px-5 font-medium transition hover:bg-muted"
						to="/documents"
					>
						<RiFileTextLine className="size-4 text-muted-foreground" /> Browse
						documents
					</Link>
				</div>

				<div className="mt-16 w-full max-w-2xl rounded-2xl border border-border/70 bg-card/70 p-3 text-left shadow-[0_24px_80px_-40px_color-mix(in_oklch,var(--foreground)_25%,transparent)] backdrop-blur sm:mt-20 sm:p-5">
					<div className="flex items-center gap-2 border-b border-border/70 px-2 pb-3 text-xs text-muted-foreground">
						<span className="size-2 rounded-full bg-primary/70" />
						<span>Evidence-backed answers</span>
					</div>
					<div className="px-2 pt-4 sm:px-3">
						<p className="text-sm font-medium">Ask anything about your files</p>
						<div className="mt-3 flex items-center justify-between gap-4 rounded-xl border border-border bg-background/80 px-4 py-3.5 text-sm text-muted-foreground">
							<span>What are the key findings in my research?</span>
							<RiArrowRightLine className="size-4 shrink-0" />
						</div>
						<p className="mt-3 text-xs text-muted-foreground">
							Responses include citations, so you can verify every detail.
						</p>
					</div>
				</div>
			</section>
			<footer className="relative mx-auto w-full max-w-6xl px-6 py-5 text-center text-xs text-muted-foreground sm:px-10">
				A clearer way to work with what you know.
			</footer>
		</main>
	);
}
