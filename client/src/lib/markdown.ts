const RICH_MARKDOWN_PATTERN =
	/(^|\n)\s{0,3}(?:#{1,6}\s|[-*+]\s|\d+\.\s|```|>|\|)|!\[[^\]]*\]\([^)]*\)|(?:\$\$|\\\(|\\\[|`)/m;
const FULL_WIDTH_HIGHLIGHT_PATTERN = /^\s*(?:```|\$\$|\||[-*+]\s+|\d+[.)]\s+)/;

export function hasRichMarkdown(text: string): boolean {
	return RICH_MARKDOWN_PATTERN.test(text);
}

export function requiresFullWidthHighlight(text: string): boolean {
	return FULL_WIDTH_HIGHLIGHT_PATTERN.test(text);
}

export function isSegmentHighlighted(
	evidenceIds: readonly string[],
	hoveredEvidenceId: string | null,
	selectedEvidenceIds: readonly string[],
): boolean {
	const activeEvidenceIds =
		hoveredEvidenceId === null ? selectedEvidenceIds : [hoveredEvidenceId];
	return evidenceIds.some((id) => activeEvidenceIds.includes(id));
}
