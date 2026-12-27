const RICH_MARKDOWN_PATTERN =
	/(^|\n)\s{0,3}(?:#{1,6}\s|[-*+]\s|\d+\.\s|```|>|\|)|(?:\$\$|\\\(|\\\[|`)|(?<!\\)\$(?!\s)(?:[A-Za-z][A-Za-z0-9_{}^\\]*|\\[A-Za-z]+[^$\n]*|[^$\n]*[\\^_{}=<>+][^$\n]*)(?<!\s)(?<!\\)\$(?!\d)/m;
const FULL_WIDTH_HIGHLIGHT_PATTERN = /^\s*(?:```|\$\$|\||[-*+]\s+|\d+[.)]\s+)/;

const TABLE_ROW_PATTERN = /^\s*\|/;
const TABLE_SEPARATOR_PATTERN =
	/^\s*\|\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)+\|?\s*$|^\s*\|\s*:?-{1,}:?\s*\|\s*$/;

function splitTrimmedLines(text: string): string[] {
	return text.trim().split(/\r?\n/);
}

function isCompleteTable(text: string): boolean {
	const lines = splitTrimmedLines(text);
	for (let i = 0; i < lines.length - 1; i += 1) {
		const current = lines[i];
		const next = lines[i + 1];
		if (
			current !== undefined &&
			next !== undefined &&
			TABLE_ROW_PATTERN.test(current) &&
			TABLE_SEPARATOR_PATTERN.test(next)
		) {
			return true;
		}
	}
	return false;
}

function canMergeTableSegments(
	previousText: string,
	currentText: string,
	nextText?: string,
): boolean {
	const previousLines = splitTrimmedLines(previousText);
	const currentLines = splitTrimmedLines(currentText);
	const previousLastLine = previousLines.at(-1);
	const currentFirstLine = currentLines[0];
	if (
		previousLastLine === undefined ||
		currentFirstLine === undefined ||
		!TABLE_ROW_PATTERN.test(previousLastLine) ||
		!TABLE_ROW_PATTERN.test(currentFirstLine)
	) {
		return false;
	}
	if (isCompleteTable(currentText)) {
		return false;
	}
	const trailingBlock =
		previousText
			.trim()
			.split(/\r?\n\s*\r?\n/)
			.at(-1) ?? "";
	if (isCompleteTable(trailingBlock)) {
		if (TABLE_SEPARATOR_PATTERN.test(currentFirstLine)) {
			return false;
		}
		const nextFirstLine =
			nextText === undefined ? undefined : splitTrimmedLines(nextText)[0];
		if (
			nextFirstLine !== undefined &&
			TABLE_SEPARATOR_PATTERN.test(nextFirstLine)
		) {
			return false;
		}
	}
	return true;
}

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
	for (let index = 0; index < segments.length; index += 1) {
		const segment = segments[index];
		if (segment === undefined) {
			continue;
		}
		const previous = grouped.at(-1);
		if (
			previous &&
			canMergeTableSegments(
				previous.text,
				segment.text,
				segments[index + 1]?.text,
			)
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
