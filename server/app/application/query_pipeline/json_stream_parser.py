from __future__ import annotations

import json
import re
from typing import ClassVar

_LIST_ITEM_PATTERN = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)")
_TABLE_ROW_PATTERN = re.compile(r"^\s*\|")
_TABLE_SEPARATOR_PATTERN = re.compile(
    r"^\s*\|\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)+\|?\s*$|^\s*\|\s*:?-{1,}:?\s*\|\s*$"
)
_BLANK_LINE_SPLIT_PATTERN = re.compile(r"\r?\n\s*\r?\n")
_STRUCTURAL_MARKDOWN_PATTERN = re.compile(
    r"^\s*(?:#{1,6}\s|```|\$\$|\||[-*+]\s+|\d+[.)]\s+)"
)


def _is_complete_table(text: str) -> bool:
    lines = text.strip().splitlines()
    return any(
        _TABLE_ROW_PATTERN.match(lines[i])
        and _TABLE_SEPARATOR_PATTERN.match(lines[i + 1])
        for i in range(len(lines) - 1)
    )


def _can_merge_table_segments(
    joined: str,
    current_content: str,
    next_part: str = "",
) -> bool:
    joined_lines = joined.rstrip().splitlines()
    current_lines = current_content.splitlines()
    if not joined_lines or not current_lines:
        return False
    if not (
        _TABLE_ROW_PATTERN.match(joined_lines[-1])
        and _TABLE_ROW_PATTERN.match(current_lines[0])
    ):
        return False
    if _is_complete_table(current_content):
        return False
    trailing_block = _BLANK_LINE_SPLIT_PATTERN.split(joined.rstrip())[-1]
    if _is_complete_table(trailing_block):
        if _TABLE_SEPARATOR_PATTERN.match(current_lines[0]):
            return False
        next_lines = next_part.lstrip().splitlines()
        if next_lines and _TABLE_SEPARATOR_PATTERN.match(next_lines[0]):
            return False
    return True


def join_segment_texts(parts: list[str]) -> str:
    """Join citation segments without invalidating Markdown block syntax."""
    non_empty = [part for part in parts if part]
    joined = ""
    for index, part in enumerate(non_empty):
        previous_part = non_empty[index - 1] if index > 0 else ""
        next_part = non_empty[index + 1] if index + 1 < len(non_empty) else ""
        joined = _append_segment(joined, previous_part, part, next_part)
    return joined


def _append_segment(
    joined: str,
    previous_part: str,
    part: str,
    next_part: str = "",
) -> str:
    if not joined or not part:
        return joined or part
    previous_content = previous_part.rstrip()
    current_content = part.lstrip()
    if (
        _LIST_ITEM_PATTERN.match(previous_content)
        and _LIST_ITEM_PATTERN.match(current_content)
    ) or _can_merge_table_segments(joined, current_content, next_part):
        return f"{joined.rstrip()}\n{current_content}"
    if _STRUCTURAL_MARKDOWN_PATTERN.match(
        previous_content
    ) or _STRUCTURAL_MARKDOWN_PATTERN.match(current_content):
        return f"{joined.rstrip()}\n\n{current_content}"
    if previous_part != previous_content or part != current_content:
        return f"{joined}{part}"
    return f"{joined} {part}"


class JsonStreamParser:
    _TEXT_KEY = '"text":'
    _TEXT_BODY_PATTERN = re.compile(r'(?:[^"\\]|\\.)*"')
    _FATAL_ESCAPE_PATTERN = re.compile(r"(?:^|[^\\])(?:\\\\)*\\\n")
    _WHITESPACE_PATTERN = re.compile(r"\s*")
    _PARTIAL_SPECIAL_PATTERN = re.compile(r'[\\"\x00-\x1f]')
    _LEADING_CODE_FENCE_PATTERN = re.compile(r"^```[a-zA-Z0-9_-]*\s*")
    _TRAILING_CODE_FENCE_PATTERN = re.compile(r"\s*```\s*$")
    _SIMPLE_ESCAPES: ClassVar[dict[str, str]] = {
        '"': '"',
        "\\": "\\",
        "/": "/",
        "b": "\b",
        "f": "\f",
        "n": "\n",
        "r": "\r",
        "t": "\t",
    }

    def __init__(self) -> None:
        self._buffer = ""
        self._emitted_texts: list[str] = []
        self._completed_matches: list[tuple[int, int]] = []
        self._last_match_end = 0
        self._scan_pos = 0
        self._state = "search"
        self._key_start = 0
        self._wait_pos = 0
        self._content_start = 0
        self._body_pos = 0
        self._trailing_backslashes = 0
        self._malformed_tail = False
        self._partial_raw_pos = 0
        self._partial_parts: list[str] = []
        self._partial_hold = ""
        self._partial_mode = "normal"

    @staticmethod
    def _decode_text(raw: str) -> str:
        try:
            return json.loads(f'"{raw}"')
        except json.JSONDecodeError:
            # Models sometimes emit Markdown/LaTeX commands such as \\mathbf
            # inside a JSON string without escaping the backslash. Preserve
            # those literal commands instead of failing the whole answer.
            safe_raw = re.sub(r'\\(?!["\\/bfnrtu])', r"\\\\", raw)
            try:
                return json.loads(f'"{safe_raw}"')
            except json.JSONDecodeError:
                return raw

    def _reset_partial_state(self) -> None:
        self._partial_raw_pos = self._content_start
        self._partial_parts = []
        self._partial_hold = ""
        self._partial_mode = "normal"

    def _scan(self) -> None:
        buf = self._buffer
        while True:
            if self._state == "search":
                key_start = buf.find(self._TEXT_KEY, self._scan_pos)
                if key_start == -1:
                    self._scan_pos = max(
                        self._scan_pos, len(buf) - (len(self._TEXT_KEY) - 1)
                    )
                    return
                self._key_start = key_start
                self._wait_pos = key_start + len(self._TEXT_KEY)
                self._state = "wait_open"
            elif self._state == "wait_open":
                whitespace = self._WHITESPACE_PATTERN.match(buf, self._wait_pos)
                wait_pos = (
                    whitespace.end() if whitespace is not None else self._wait_pos
                )
                if wait_pos >= len(buf):
                    self._wait_pos = wait_pos
                    return
                if buf[wait_pos] == '"':
                    self._content_start = wait_pos + 1
                    self._body_pos = self._content_start
                    self._reset_partial_state()
                    self._state = "in_string"
                    continue
                self._state = "search"
                self._scan_pos = wait_pos + 1
            else:
                body = self._TEXT_BODY_PATTERN.match(buf, self._body_pos)
                if body is not None:
                    end = body.end()
                    raw = buf[self._content_start : end - 1]
                    self._emitted_texts.append(self._decode_text(raw))
                    self._completed_matches.append((self._key_start, end))
                    self._last_match_end = end
                    self._malformed_tail = False
                    self._state = "search"
                    self._scan_pos = end
                    continue
                segment = buf[self._body_pos :]
                if self._FATAL_ESCAPE_PATTERN.search(segment):
                    self._malformed_tail = True
                    self._state = "search"
                    self._scan_pos = self._key_start + 1
                    continue
                next_body_pos = len(buf) - (self._trailing_backslashes & 1)
                self._body_pos = max(self._body_pos, next_body_pos)
                return

    def feed(self, chunk: str) -> list[str]:
        if not chunk:
            return []
        self._buffer += chunk
        trailing = len(chunk) - len(chunk.rstrip("\\"))
        if trailing == len(chunk):
            self._trailing_backslashes += trailing
        else:
            self._trailing_backslashes = trailing
        emitted_start = len(self._emitted_texts)
        self._scan()
        return self._emitted_texts[emitted_start:]

    def _extract_evidence_ids(self, text_end: int) -> list[object]:
        after_text = self._buffer[text_end:]
        ids_idx = after_text.find('"evidence_ids":')
        if ids_idx == -1:
            return []
        after_ids_key = after_text[ids_idx + len('"evidence_ids":') :]
        stripped = after_ids_key.lstrip()
        if not stripped.startswith("["):
            return []
        try:
            decoded = json.JSONDecoder()
            arr, _ = decoded.raw_decode(stripped)
            return list(arr)
        except (json.JSONDecodeError, ValueError, TypeError):
            return []

    def _legacy_partial_text(self) -> str:
        remaining = self._buffer[self._last_match_end :]
        idx = remaining.rfind(self._TEXT_KEY)
        if idx == -1:
            return ""
        after_colon = remaining[idx + len(self._TEXT_KEY) :]
        content_start = after_colon.lstrip()
        if not content_start.startswith('"'):
            return ""
        start_in_remaining = (
            len(remaining)
            - len(after_colon)
            + (len(after_colon) - len(content_start))
            + 1
        )
        raw_chars: list[str] = []
        i = start_in_remaining
        while i < len(remaining):
            if remaining[i] == "\\":
                if i + 1 < len(remaining):
                    raw_chars.append(remaining[i])
                    raw_chars.append(remaining[i + 1])
                i += 2
            elif remaining[i] == '"':
                break
            else:
                raw_chars.append(remaining[i])
                i += 1
        raw = "".join(raw_chars)
        return self._decode_text(raw) if raw else ""

    def _mark_partial_raw(self, raw_end: int) -> str:
        self._partial_mode = "raw"
        self._partial_parts = []
        self._partial_hold = ""
        self._partial_raw_pos = raw_end
        return self._buffer[self._content_start : raw_end]

    def _partial_text(self) -> str:
        buf = self._buffer
        raw_end = len(buf) - (self._trailing_backslashes & 1)
        raw_end = max(raw_end, self._content_start)
        if self._partial_mode == "raw":
            return buf[self._content_start : raw_end]

        parts = self._partial_parts
        hold = self._partial_hold
        i = max(self._partial_raw_pos, self._content_start)
        incomplete_u = False
        while i < raw_end:
            special = self._PARTIAL_SPECIAL_PATTERN.search(buf, i, raw_end)
            if special is None:
                if hold:
                    parts.append(hold)
                    hold = ""
                parts.append(buf[i:raw_end])
                i = raw_end
                break
            if special.start() > i:
                if hold:
                    parts.append(hold)
                    hold = ""
                parts.append(buf[i : special.start()])
                i = special.start()
            ch = buf[i]
            if ch == "\\":
                if i + 1 >= raw_end:
                    break
                nxt = buf[i + 1]
                if nxt == "u":
                    if i + 6 > raw_end:
                        incomplete_u = True
                        break
                    hex_part = buf[i + 2 : i + 6]
                    if any(c not in "0123456789abcdefABCDEF" for c in hex_part):
                        return self._mark_partial_raw(raw_end)
                    code = int(hex_part, 16)
                    if 0xD800 <= code <= 0xDBFF:
                        if hold:
                            parts.append(hold)
                        hold = chr(code)
                    elif 0xDC00 <= code <= 0xDFFF:
                        if hold:
                            combined = (
                                0x10000 + ((ord(hold) - 0xD800) << 10) + (code - 0xDC00)
                            )
                            parts.append(chr(combined))
                            hold = ""
                        else:
                            parts.append(chr(code))
                    else:
                        if hold:
                            parts.append(hold)
                            hold = ""
                        parts.append(chr(code))
                    i += 6
                    continue
                escape = self._SIMPLE_ESCAPES.get(nxt)
                if escape is not None:
                    if hold:
                        parts.append(hold)
                        hold = ""
                    parts.append(escape)
                    i += 2
                    continue
                if ord(nxt) < 0x20:
                    return self._mark_partial_raw(raw_end)
                if hold:
                    parts.append(hold)
                    hold = ""
                parts.append("\\")
                parts.append(nxt)
                i += 2
                continue
            if ch == '"':
                break
            return self._mark_partial_raw(raw_end)
        self._partial_raw_pos = i
        self._partial_hold = hold
        if incomplete_u:
            return buf[self._content_start : raw_end]
        return "".join(parts) + hold

    def get_accumulated_text(self) -> str:
        parts = list(self._emitted_texts)
        if self._malformed_tail:
            partial = self._legacy_partial_text()
        elif self._state == "in_string":
            partial = self._partial_text()
        else:
            partial = ""
        if partial:
            parts.append(partial)
        return join_segment_texts(parts)

    def get_segments(self) -> list[dict[str, object]]:
        segments: list[dict[str, object]] = []
        for index, text in enumerate(self._emitted_texts):
            text_end = self._completed_matches[index][1]
            evidence_ids = self._extract_evidence_ids(text_end)
            segments.append({"text": text, "evidence_ids": evidence_ids})
        return segments

    def _extract_first_json_value(self, raw: str) -> object | None:
        text = raw.strip()
        if not text:
            return []

        text = self._LEADING_CODE_FENCE_PATTERN.sub("", text, count=1)
        text = self._TRAILING_CODE_FENCE_PATTERN.sub("", text)

        decoder = json.JSONDecoder()
        for start_char in ("[", "{"):
            start_index = text.find(start_char)
            if start_index == -1:
                continue
            try:
                value, _ = decoder.raw_decode(text, start_index)
                return value
            except json.JSONDecodeError:
                continue

        return None

    def parse_final(self) -> list[dict[str, object]]:
        if not self._buffer.strip():
            return []
        result = self._extract_first_json_value(self._buffer)
        if result is None:
            segments = self.get_segments()
            if segments:
                return segments

            raw = self._buffer.strip()
            if not raw.startswith(("[", "{")):
                raw = self._LEADING_CODE_FENCE_PATTERN.sub("", raw, count=1)
                raw = self._TRAILING_CODE_FENCE_PATTERN.sub("", raw).strip()
                if raw:
                    return [{"text": raw, "evidence_ids": []}]
            return []
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            segments = result.get("segments")
            if isinstance(segments, list):
                return segments
            answer = result.get("answer") or result.get("content")
            if isinstance(answer, str) and answer.strip():
                return [{"text": answer, "evidence_ids": []}]
            if isinstance(result.get("text"), str):
                return [
                    {
                        "text": result["text"],
                        "evidence_ids": result.get("evidence_ids", []),
                    }
                ]
            return [result]
        return []
