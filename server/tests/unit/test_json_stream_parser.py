from __future__ import annotations

import json

import pytest


def test_emits_completed_segment_texts_and_parses_final() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    chunks = [
        '[{"text":"First.","evidence_ids":["e1"]},',
        '{"text":"Second.","evidence_ids":["e2","e3"]}]',
    ]

    emitted: list[str] = []
    for chunk in chunks:
        emitted.extend(parser.feed(chunk))

    assert emitted == ["First.", "Second."]
    assert parser.parse_final() == [
        {"text": "First.", "evidence_ids": ["e1"]},
        {"text": "Second.", "evidence_ids": ["e2", "e3"]},
    ]


@pytest.mark.parametrize(
    "model_output",
    [
        'Here is your summary:\n[{"text":"First.","evidence_ids":["e1"]}]',
        '```json\n[{"text":"First.","evidence_ids":["e1"]}]\n```',
        '[{"text":"First.","evidence_ids":["e1"]}] I hope this helps',
    ],
    ids=["leading-preamble", "markdown-code-fence", "trailing-explanation"],
)
def test_parse_final_extracts_json_from_surrounding_model_text(
    model_output: str,
) -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    parser.feed(model_output)

    assert parser.parse_final() == [{"text": "First.", "evidence_ids": ["e1"]}]


def test_parse_final_wraps_plain_text_output() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    parser.feed("BERT and attention are closely related concepts.")

    assert parser.parse_final() == [
        {
            "text": "BERT and attention are closely related concepts.",
            "evidence_ids": [],
        }
    ]


def test_parse_final_accepts_answer_object_envelope() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    parser.feed('{"answer":"A concise answer."}')

    assert parser.parse_final() == [{"text": "A concise answer.", "evidence_ids": []}]


def test_ignores_incomplete_segment_until_it_closes() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()

    assert parser.feed('[{"text":"Incomplete') == []
    assert parser.feed(' complete.","evidence_ids":["e1"]}]') == [
        "Incomplete complete."
    ]


def test_get_accumulated_text_joins_all_segment_texts() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    parser.feed(
        '[{"text":"First.","evidence_ids":[]},{"text":"Second.","evidence_ids":[]}]'
    )

    assert parser.get_accumulated_text() == "First. Second."


def test_get_accumulated_text_includes_partial_tokens() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()

    parser.feed('[{"text":"Hel')
    assert parser.get_accumulated_text() == "Hel"

    parser.feed('lo world.","evidence_ids":["e1"]}]')
    assert parser.get_accumulated_text() == "Hello world."


def test_get_accumulated_text_combines_completed_with_partial() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()

    parser.feed(
        '[{"text":"RAG stands for Retrieval Augmented Generation.","evidence_ids":["e1"]},'
    )
    assert (
        parser.get_accumulated_text()
        == "RAG stands for Retrieval Augmented Generation."
    )

    parser.feed('{"text":"It combines retriev')
    assert (
        parser.get_accumulated_text()
        == "RAG stands for Retrieval Augmented Generation. It combines retriev"
    )

    parser.feed('al with generation.","evidence_ids":["e2"]}]')
    assert (
        parser.get_accumulated_text()
        == "RAG stands for Retrieval Augmented Generation. It combines retrieval with generation."
    )


def test_partial_list_item_after_empty_segment_keeps_markdown_boundary() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    assert parser.feed('[{"text":"Intro"},{"text":"- One"},{"text":""},{"te') == [
        "Intro",
        "- One",
        "",
    ]
    assert parser.feed('xt":"- Tw') == []
    assert parser.get_accumulated_text() == "Intro\n\n- One\n- Tw"
    assert parser.feed('o"}]') == ["- Two"]
    assert parser.get_accumulated_text() == "Intro\n\n- One\n- Two"


def test_get_accumulated_text_handles_json_escaped_chars() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    parser.feed('[{"text":"Line1\\nLine2.","evidence_ids":[]}]')

    assert parser.get_accumulated_text() == "Line1\nLine2."


def test_get_accumulated_text_preserves_markdown_block_boundaries() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    parser.feed(
        '[{"text":"## Figure 2","evidence_ids":[]},'
        '{"text":"| Type | Purpose |\\n|---|---|","evidence_ids":["e1"]},'
        '{"text":"1. Explain the input.","evidence_ids":["e1"]}]'
    )

    assert parser.get_accumulated_text() == (
        "## Figure 2\n\n| Type | Purpose |\n|---|---|\n\n1. Explain the input."
    )


def test_get_accumulated_text_joins_consecutive_table_row_segments() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    parser.feed(
        '[{"text":"## Comparison","evidence_ids":[]},'
        '{"text":"| Feature | A | B |","evidence_ids":[]},'
        '{"text":"| --- | --- | --- |","evidence_ids":[]},'
        '{"text":"| Masking | Causal | Bidirectional |","evidence_ids":["e1"]},'
        '{"text":"| Tasks | Translation | QA |","evidence_ids":["e2"]},'
        '{"text":"Summary follows.","evidence_ids":[]}]'
    )

    assert parser.get_accumulated_text() == (
        "## Comparison\n\n"
        "| Feature | A | B |\n"
        "| --- | --- | --- |\n"
        "| Masking | Causal | Bidirectional |\n"
        "| Tasks | Translation | QA |\n\n"
        "Summary follows."
    )


def test_get_accumulated_text_preserves_boundaries_between_complete_tables() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    parser.feed(
        '[{"text":"| A | B |\\n| --- | --- |\\n| 1 | 2 |","evidence_ids":["e1"]},'
        '{"text":"\\n| C | D | E |\\n| --- | --- | --- |\\n| 3 | 4 | 5 |\\n","evidence_ids":["e2"]}]'
    )

    assert parser.get_accumulated_text() == (
        "| A | B |\n| --- | --- |\n| 1 | 2 |\n\n"
        "| C | D | E |\n| --- | --- | --- |\n| 3 | 4 | 5 |\n"
    )


def test_get_accumulated_text_separates_split_table_after_complete_table() -> None:
    from app.application.query_pipeline.json_stream_parser import join_segment_texts

    assert join_segment_texts(
        [
            "| A | B |\n| --- | --- |\n| 1 | 2 |",
            "| C | D | E |",
            "| --- | --- | --- |",
            "| 3 | 4 | 5 |",
        ]
    ) == (
        "| A | B |\n| --- | --- |\n| 1 | 2 |\n\n"
        "| C | D | E |\n| --- | --- | --- |\n| 3 | 4 | 5 |"
    )


def test_join_segment_texts_does_not_merge_table_row_after_prose() -> None:
    from app.application.query_pipeline.json_stream_parser import join_segment_texts

    assert (
        join_segment_texts(
            [
                "| A | B |\n| --- | --- |\n| 1 | 2 |\n\nNote.",
                "| 3 | 4 |",
            ]
        )
        == "| A | B |\n| --- | --- |\n| 1 | 2 |\n\nNote.\n\n| 3 | 4 |"
    )


def test_get_accumulated_text_preserves_unescaped_latex_backslashes() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    parser.feed('[{"text":"The formula is \\mathbf{x}","evidence_ids":[]}]')

    assert parser.get_accumulated_text() == r"The formula is \mathbf{x}"


def test_get_accumulated_text_handles_space_after_colon() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()

    parser.feed('[{"text": "Hel')
    assert parser.get_accumulated_text() == "Hel"

    parser.feed('lo world.","evidence_ids":["e1"]}]')
    assert parser.get_accumulated_text() == "Hello world."


# --- get_segments() ---


def test_get_segments_returns_empty_before_any_feeds() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    assert parser.get_segments() == []


def test_get_segments_returns_completed_segments() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    parser.feed(
        '[{"text":"One.","evidence_ids":["e1"]},'
        '{"text":"Two.","evidence_ids":["e2","e3"]}]'
    )

    assert parser.get_segments() == [
        {"text": "One.", "evidence_ids": ["e1"]},
        {"text": "Two.", "evidence_ids": ["e2", "e3"]},
    ]


def test_get_segments_excludes_segment_until_text_is_complete() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()

    parser.feed('[{"text":"Complete.","evidence_ids":["e1"]},')
    assert parser.get_segments() == [
        {"text": "Complete.", "evidence_ids": ["e1"]},
    ]

    parser.feed('{"text":"Partial')
    assert parser.get_segments() == [
        {"text": "Complete.", "evidence_ids": ["e1"]},
    ]


def test_get_segments_includes_partial_segment_with_empty_ids_when_text_is_known() -> (
    None
):
    """Once text of a segment is complete but evidence_ids not yet, include it with empty evidence_ids."""
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()

    parser.feed('[{"text":"Only text here.","evidence_ids":')
    assert parser.get_segments() == [{"text": "Only text here.", "evidence_ids": []}]


def test_get_segments_updates_partial_segment_when_ids_arrive() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()

    parser.feed('[{"text":"Cited text.","evidence_ids":["e1')
    assert parser.get_segments() == [{"text": "Cited text.", "evidence_ids": []}]

    parser.feed('","e2"]}]')
    assert parser.get_segments() == [
        {"text": "Cited text.", "evidence_ids": ["e1", "e2"]}
    ]


def test_get_segments_handles_space_after_colon() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()
    parser.feed(
        '[{"text": "BERT stands for ", "evidence_ids": []},'
        '{"text": "Bidirectional Encoder", "evidence_ids": ["id1"]}]'
    )

    assert parser.get_segments() == [
        {"text": "BERT stands for ", "evidence_ids": []},
        {"text": "Bidirectional Encoder", "evidence_ids": ["id1"]},
    ]


# --- incremental streaming fast path ---


def test_streams_long_unfinished_escaped_text_in_chunks() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    decoded = (
        'Quote " here, slash \\ here, newline \nunicode \u2713 and emoji \U0001f600. '
    ) * 40
    encoded = json.dumps(decoded, ensure_ascii=True)[1:-1]
    payload = f'[{{"text":"{encoded}","evidence_ids":["e1"]}}]'
    parser = JsonStreamParser()
    emitted: list[str] = []

    for start in range(0, len(payload), 7):
        emitted.extend(parser.feed(payload[start : start + 7]))
        parser.get_accumulated_text()

    assert emitted == [decoded]
    assert parser.get_accumulated_text() == decoded
    assert parser.get_segments() == [{"text": decoded, "evidence_ids": ["e1"]}]
    assert parser.parse_final() == [{"text": decoded, "evidence_ids": ["e1"]}]


def test_streams_escapes_split_at_every_character() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    decoded = 'A"B\\C\nD\u2713E\U0001f600F'
    payload = json.dumps([{"text": decoded, "evidence_ids": ["e1"]}])
    parser = JsonStreamParser()

    for char in payload:
        parser.feed(char)
        parser.get_accumulated_text()

    assert parser.get_accumulated_text() == decoded
    assert parser.get_segments() == [{"text": decoded, "evidence_ids": ["e1"]}]


def test_preserves_malformed_escapes_while_streaming_partial_text() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    latex = r"The formula is \mathbf{x}"
    invalid_unicode = r"Bad \uZZZZ escape."
    for text in (latex, invalid_unicode):
        payload = f'[{{"text":"{text}","evidence_ids":[]}}]'
        parser = JsonStreamParser()
        emitted: list[str] = []

        for char in payload:
            emitted.extend(parser.feed(char))
            parser.get_accumulated_text()

        assert emitted == [text]
        assert parser.get_accumulated_text() == text


def test_malformed_backslash_newline_does_not_hide_later_segment() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()

    assert parser.feed('[{"text":"broken\\\n') == []
    assert parser.get_accumulated_text() == "broken\\\n"

    assert parser.feed('{"text":"Recovered.","evidence_ids":["e1"]}') == ["Recovered."]
    assert parser.get_accumulated_text() == "Recovered."
    assert parser.get_segments() == [{"text": "Recovered.", "evidence_ids": ["e1"]}]


def test_even_backslash_run_before_newline_is_not_fatal() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()

    parser.feed('{"text":"line1\\\\\n')
    assert parser.get_accumulated_text() == "line1\\\\\n"

    assert parser.feed('line2"}') == ["line1\\\\\nline2"]
    assert parser.get_accumulated_text() == "line1\\\\\nline2"


def test_splits_key_whitespace_and_skips_invalid_key_candidate() -> None:
    from app.application.query_pipeline.json_stream_parser import JsonStreamParser

    parser = JsonStreamParser()

    assert parser.feed('{"te') == []
    assert parser.feed('xt":') == []
    assert parser.feed('   "Hel') == []
    assert parser.get_accumulated_text() == "Hel"
    assert parser.feed('lo."}') == ["Hello."]
    assert parser.get_accumulated_text() == "Hello."

    invalid_then_valid = JsonStreamParser()
    assert invalid_then_valid.feed('{"text": 123, "text":"Ok."}') == ["Ok."]
    assert invalid_then_valid.get_accumulated_text() == "Ok."
    assert invalid_then_valid.get_segments() == [{"text": "Ok.", "evidence_ids": []}]
