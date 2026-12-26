const RICH_MARKDOWN_PATTERN =
	/(^|\n)\s{0,3}(?:#{1,6}\s|[-*+]\s|\d+\.\s|```|>|\|)|(?:\$\$|\\\(|\\\[|`)/m;
const FULL_WIDTH_HIGHLIGHT_PATTERN = /^\s*(?:```|\$\$|\||[-*+]\s+|\d+[.)]\s+)/;

export function hasRichMarkdown(text: string): boolean {
	if (RICH_MARKDOWN_PATTERN.test(text)) {
		return true;
	}

	let start = text.indexOf("![");
	while (start !== -1) {
		const end = text.indexOf("]", start + 2);
		if (end === -1) {
			return false;
		}
		if (text[end + 1] === "(") {
			return text.indexOf(")", end + 2) !== -1;
		}
		// Any nested opener before this bracket has the same closing bracket.
		start = text.indexOf("![", end + 1);
	}
	return false;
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
