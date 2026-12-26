import { describe, expect, it } from "vitest";

import {
	hasRichMarkdown,
	isSegmentHighlighted,
	requiresFullWidthHighlight,
} from "@/lib/markdown";

describe("hasRichMarkdown", () => {
	it.each([
		["heading", "## Input representation\n\nE_i = E_t + E_s"],
		["list", "- token embeddings"],
		["table", "| Type | Purpose |\n|---|---|"],
		["inline math", "For token \\(i\\), use \\(E_i\\)."],
	])("detects %s", (_label, markdown) => {
		expect(hasRichMarkdown(markdown)).toBe(true);
	});

	it("keeps ordinary cited prose on the inline citation path", () => {
		expect(
			hasRichMarkdown("BERT sums token, segment, and position embeddings."),
		).toBe(false);
	});
});

describe("isSegmentHighlighted", () => {
	it.each([
		[["ev-1", "ev-2"], "ev-2", [], true],
		[["ev-1"], "ev-2", ["ev-1"], false],
		[["ev-1"], null, ["ev-1"], true],
		[["ev-1"], null, [], false],
	] as const)("returns %s for evidence=%j hovered=%s selected=%j", (evidenceIds, hoveredEvidenceId, selectedEvidenceIds, expected) => {
		expect(
			isSegmentHighlighted(evidenceIds, hoveredEvidenceId, selectedEvidenceIds),
		).toBe(expected);
	});
});

describe("requiresFullWidthHighlight", () => {
	it.each([
		"| Type | Purpose |",
		"$$\nE_i = E_t + E_s\n$$",
		"1. Tokenize",
		"```python",
	])("keeps structural Markdown full width: %s", (markdown) => {
		expect(requiresFullWidthHighlight(markdown)).toBe(true);
	});

	it.each([
		"For token \\(i\\), use \\(E_i\\).",
		"## Figure 2",
		"plain prose",
	])("keeps %s tight to its content", (markdown) => {
		expect(requiresFullWidthHighlight(markdown)).toBe(false);
	});
});

describe("image syntax", () => {
	it.each([
		["![alt](url)", true],
		["![](url)", true],
		["![nested ![alt](url)", true],
		["![alt]x ![other](url)", true],
		["![alt](unfinished", false],
		["![alt]x", false],
		["![".repeat(16000), false],
		[`${"![".repeat(16000)}]x`, false],
		["![x](".repeat(8000), false],
	])("recognizes image syntax", (text, expected) => {
		expect(hasRichMarkdown(text)).toBe(expected);
	});
});
