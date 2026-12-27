const RICH_MARKDOWN_PATTERN =
	/(^|\n)\s{0,3}(?:#{1,6}\s|[-*+]\s|\d+\.\s|```|>|\|)|(?:\$\$|\\\(|\\\[|`)|(?<!\\)\$(?!\s)(?:[A-Za-z][A-Za-z0-9_{}^\\]*|\\[A-Za-z]+[^$\n]*|[^$\n]*[\\^_{}=<>+][^$\n]*)(?<!\s)(?<!\\)\$(?!\d)/m;
const FULL_WIDTH_HIGHLIGHT_PATTERN = /^\s*(?:```|\$\$|\||[-*+]\s+|\d+[.)]\s+)/;

const TABLE_ROW_PATTERN = /^\s*\|/;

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

export function groupMarkdownSegments<
	T extends { segment_index: number; text: string; evidence_ids: string[] },
>(segments: readonly T[]): T[] {
	const grouped: T[] = [];
	for (const segment of segments) {
		const previous = grouped.at(-1);
		if (
			previous &&
			TABLE_ROW_PATTERN.test(previous.text) &&
			TABLE_ROW_PATTERN.test(segment.text)
		) {
			grouped[grouped.length - 1] = {
				...previous,
				evidence_ids: [
					...new Set([...previous.evidence_ids, ...segment.evidence_ids]),
				],
				text: `${previous.text.trimEnd()}\n${segment.text.trimStart()}`,
			};
			continue;
		}
		grouped.push(segment);
	}
	return grouped;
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
