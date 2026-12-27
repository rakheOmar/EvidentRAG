import { describe, expect, it } from "vitest";

import {
	groupMarkdownSegments,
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
		[
			"single-dollar inline math",
			"The dimensionality of the model $d_{model}$ is 512.",
		],
		["single-dollar command math", "Scaled by $\\frac{1}{\\sqrt{d_k}}$."],
		["single-dollar variable math", "For token $i$, compute attention."],
	])("detects %s", (_label, markdown) => {
		expect(hasRichMarkdown(markdown)).toBe(true);
	});

	it("keeps ordinary cited prose on the inline citation path", () => {
		expect(
			hasRichMarkdown("BERT sums token, segment, and position embeddings."),
		).toBe(false);
	});

	it("does not treat currency values as inline math", () => {
		expect(hasRichMarkdown("It costs $5 and $10 to run.")).toBe(false);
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

describe("groupMarkdownSegments", () => {
	it("merges consecutive table-row segments with single newlines and deduplicates evidence", () => {
		const result = groupMarkdownSegments([
			{ evidence_ids: [], segment_index: 0, text: "## Comparison" },
			{ evidence_ids: [], segment_index: 1, text: "| Feature | A | B |" },
			{ evidence_ids: [], segment_index: 2, text: "| --- | --- | --- |" },
			{
				evidence_ids: ["e1", "e2"],
				segment_index: 3,
				text: "| Masking | Causal | Bidirectional |",
			},
			{
				evidence_ids: ["e2", "e3"],
				segment_index: 4,
				text: "| Tasks | Translation | QA |",
			},
			{ evidence_ids: ["e4"], segment_index: 5, text: "After table." },
		]);

		expect(result).toEqual([
			{ evidence_ids: [], segment_index: 0, text: "## Comparison" },
			{
				evidence_ids: ["e1", "e2", "e3"],
				segment_index: 1,
				text: [
					"| Feature | A | B |",
					"| --- | --- | --- |",
					"| Masking | Causal | Bidirectional |",
					"| Tasks | Translation | QA |",
				].join("\n"),
			},
			{ evidence_ids: ["e4"], segment_index: 5, text: "After table." },
		]);
	});

	it("preserves boundaries between adjacent complete tables", () => {
		const firstTable = "| A | B |\n| --- | --- |\n| 1 | 2 |";
		const secondTable = "| C | D | E |\n| --- | --- | --- |\n| 3 | 4 | 5 |";

		const result = groupMarkdownSegments([
			{ evidence_ids: ["e1"], segment_index: 0, text: firstTable },
			{ evidence_ids: ["e2"], segment_index: 1, text: `\n${secondTable}\n` },
		]);

		expect(result).toEqual([
			{ evidence_ids: ["e1"], segment_index: 0, text: firstTable },
			{ evidence_ids: ["e2"], segment_index: 1, text: `\n${secondTable}\n` },
		]);
	});

	it("keeps a split second table separate from a preceding complete table", () => {
		const result = groupMarkdownSegments([
			{
				evidence_ids: ["e1"],
				segment_index: 0,
				text: "| A | B |\n| --- | --- |\n| 1 | 2 |",
			},
			{ evidence_ids: ["e2"], segment_index: 1, text: "| C | D | E |" },
			{ evidence_ids: [], segment_index: 2, text: "| --- | --- | --- |" },
			{ evidence_ids: ["e3"], segment_index: 3, text: "| 3 | 4 | 5 |" },
		]);

		expect(result).toEqual([
			{
				evidence_ids: ["e1"],
				segment_index: 0,
				text: "| A | B |\n| --- | --- |\n| 1 | 2 |",
			},
			{
				evidence_ids: ["e2", "e3"],
				segment_index: 1,
				text: "| C | D | E |\n| --- | --- | --- |\n| 3 | 4 | 5 |",
			},
		]);
	});

	it("does not merge a table row after a segment ending with prose", () => {
		const result = groupMarkdownSegments([
			{
				evidence_ids: ["e1"],
				segment_index: 0,
				text: "| A | B |\n| --- | --- |\n| 1 | 2 |\n\nNote.",
			},
			{ evidence_ids: ["e2"], segment_index: 1, text: "| 3 | 4 |" },
		]);

		expect(result).toHaveLength(2);
	});
});
