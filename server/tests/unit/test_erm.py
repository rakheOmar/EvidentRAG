from __future__ import annotations

import uuid
from typing import Any, Literal

import pytest

from app.application.query_pipeline import erm as erm_module
from app.application.query_pipeline.erm import (
    apply_feedback_to_erm,
    cosine_similarity,
    hash_query_embedding,
    load_erm_adjustments,
    multiplier_from_totals,
    score_rating_delta,
)
from app.infrastructure.db.models import ErmQueryEmbedding, ErmScore


class _FakeScalarResult:
    def __init__(self, values) -> None:
        self._values = values

    def scalars(self):
        return self._values


class _FakeReadSession:
    def __init__(self, rows: list[ErmScore]) -> None:
        self._rows = rows
        self.statements: list[Any] = []

    async def execute(self, statement):
        self.statements.append(statement)
        return _FakeScalarResult(self._rows)


class _FakeWriteSession:
    def __init__(self) -> None:
        self.embeddings: dict[str, ErmQueryEmbedding] = {}
        self.scores: dict[tuple[str, uuid.UUID], ErmScore] = {}

    async def get(self, model, identity):
        if model is ErmQueryEmbedding:
            return self.embeddings.get(identity)
        if model is ErmScore:
            key = (identity["query_embedding_hash"], identity["evidence_id"])
            return self.scores.get(key)
        raise AssertionError(f"Unexpected model lookup: {model}")

    def add(self, obj) -> None:
        if isinstance(obj, ErmQueryEmbedding):
            self.embeddings[obj.query_embedding_hash] = obj
        elif isinstance(obj, ErmScore):
            self.scores[(obj.query_embedding_hash, obj.evidence_id)] = obj
        else:
            raise AssertionError(f"Unexpected object added: {obj}")  # noqa: TRY004 - test assertion

    async def flush(self) -> None:
        return None


class _FakeEmbeddingClient:
    async def embed_texts_async(self, texts: list[str]) -> list[list[float]]:
        assert texts == ["What is BERT?"]
        return [[1.0, 0.0]]


@pytest.mark.parametrize(
    ("previous_rating", "next_rating", "expected"),
    [
        (None, "up", (1.0, 0.0)),
        (None, "down", (0.0, 1.0)),
        ("up", "up", (0.0, 0.0)),
        ("down", "down", (0.0, 0.0)),
        ("up", "down", (-1.0, 1.0)),
        ("down", "up", (1.0, -1.0)),
    ],
    ids=[
        "new-upvote",
        "new-downvote",
        "keep-upvote",
        "keep-downvote",
        "flip-to-downvote",
        "flip-to-upvote",
    ],
)
def test_score_rating_delta_replaces_the_previous_rating(
    previous_rating: Literal["up", "down"] | None,
    next_rating: Literal["up", "down"],
    expected: tuple[float, float],
) -> None:
    assert score_rating_delta(previous_rating, next_rating) == expected


@pytest.mark.parametrize(
    ("boost_total", "penalty_total", "state", "multiplier"),
    [
        (2.0, 0.0, "boost", 1.3),
        (0.0, 2.0, "penalty", 0.7),
        (1.0, 1.0, None, 1.0),
    ],
    ids=["boost", "penalty", "balanced"],
)
def test_multiplier_from_totals_reflects_net_feedback(
    boost_total: float,
    penalty_total: float,
    state: str | None,
    multiplier: float,
) -> None:
    adjustment = multiplier_from_totals(boost_total, penalty_total)

    assert adjustment.state == state
    assert adjustment.multiplier == pytest.approx(multiplier)


def test_cosine_similarity_handles_zero_and_perfect_match() -> None:
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0


@pytest.mark.asyncio
async def test_load_erm_adjustments_applies_similarity_threshold_and_weighting() -> (
    None
):
    evidence_id = uuid.uuid4()
    matching_hash = hash_query_embedding([1.0, 0.0])
    weak_hash = hash_query_embedding([0.0, 1.0])

    rows = [
        ErmScore(
            query_embedding_hash=matching_hash,
            evidence_id=evidence_id,
            boost_score=2.0,
            penalty_score=0.0,
            query_embedding=ErmQueryEmbedding(
                query_embedding_hash=matching_hash,
                embedding=[1.0, 0.0],
            ),
        ),
        ErmScore(
            query_embedding_hash=weak_hash,
            evidence_id=evidence_id,
            boost_score=10.0,
            penalty_score=0.0,
            query_embedding=ErmQueryEmbedding(
                query_embedding_hash=weak_hash,
                embedding=[0.0, 1.0],
            ),
        ),
    ]

    session = _FakeReadSession(rows)
    adjustments = await load_erm_adjustments(
        session,
        query_embedding=[1.0, 0.0],
        evidence_ids=[evidence_id],
        owner_id="owner-a",
    )

    adjustment = adjustments[evidence_id]
    assert adjustment.state == "boost"
    assert adjustment.multiplier == pytest.approx(1.3)
    compiled = str(
        session.statements[0].compile(compile_kwargs={"literal_binds": True})
    )
    assert "sources.owner_id" in compiled
    assert "'owner-a'" in compiled


@pytest.mark.asyncio
async def test_load_erm_adjustments_reuses_cosine_per_embedding_within_invocation(
    monkeypatch,
) -> None:
    boosted_id = uuid.uuid4()
    other_id = uuid.uuid4()
    matching_hash = hash_query_embedding([1.0, 0.0])
    weak_hash = hash_query_embedding([0.0, 1.0])
    matching_embedding = ErmQueryEmbedding(
        query_embedding_hash=matching_hash,
        embedding=[1.0, 0.0],
    )
    weak_embedding = ErmQueryEmbedding(
        query_embedding_hash=weak_hash,
        embedding=[0.0, 1.0],
    )
    rows = [
        ErmScore(
            query_embedding_hash=matching_hash,
            evidence_id=boosted_id,
            boost_score=1.0,
            penalty_score=0.0,
            query_embedding=matching_embedding,
        ),
        ErmScore(
            query_embedding_hash=matching_hash,
            evidence_id=other_id,
            boost_score=2.0,
            penalty_score=0.0,
            query_embedding=matching_embedding,
        ),
        ErmScore(
            query_embedding_hash=weak_hash,
            evidence_id=boosted_id,
            boost_score=10.0,
            penalty_score=0.0,
            query_embedding=weak_embedding,
        ),
    ]
    calls: list[tuple[list[float], list[float]]] = []
    real_cosine_similarity = erm_module.cosine_similarity

    def counting_cosine_similarity(left: list[float], right: list[float]) -> float:
        calls.append((left, right))
        return real_cosine_similarity(left, right)

    monkeypatch.setattr(erm_module, "cosine_similarity", counting_cosine_similarity)
    session = _FakeReadSession(rows)

    first = await load_erm_adjustments(
        session,
        query_embedding=[1.0, 0.0],
        evidence_ids=[boosted_id, other_id],
        owner_id="owner-a",
    )
    assert len(calls) == 2
    assert first[boosted_id].multiplier == pytest.approx(1.15)
    assert first[other_id].multiplier == pytest.approx(1.3)

    second = await load_erm_adjustments(
        session,
        query_embedding=[1.0, 0.0],
        evidence_ids=[boosted_id, other_id],
        owner_id="owner-a",
    )
    assert len(calls) == 4
    assert second == first


@pytest.mark.asyncio
async def test_load_erm_adjustments_requires_owner_id() -> None:
    session = _FakeReadSession([])
    with pytest.raises(TypeError):
        await load_erm_adjustments(  # type: ignore[call-arg]
            session,
            query_embedding=[1.0, 0.0],
            evidence_ids=[uuid.uuid4()],
        )


@pytest.mark.asyncio
async def test_apply_feedback_to_erm_creates_and_updates_scores() -> None:
    session = _FakeWriteSession()
    evidence_id = uuid.uuid4()

    await apply_feedback_to_erm(
        session,
        query_text="What is BERT?",
        evidence_ids=[evidence_id],
        previous_rating=None,
        next_rating="up",
        embedding_client=_FakeEmbeddingClient(),
    )
    await apply_feedback_to_erm(
        session,
        query_text="What is BERT?",
        evidence_ids=[evidence_id],
        previous_rating="up",
        next_rating="down",
        embedding_client=_FakeEmbeddingClient(),
    )

    query_hash = hash_query_embedding([1.0, 0.0])
    score = session.scores[(query_hash, evidence_id)]
    assert score.boost_score == 0.0
    assert score.penalty_score == 1.0
