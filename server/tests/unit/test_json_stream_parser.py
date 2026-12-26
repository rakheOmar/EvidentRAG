from __future__ import annotations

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
