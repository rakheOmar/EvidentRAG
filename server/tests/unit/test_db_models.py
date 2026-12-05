from __future__ import annotations

from typing import cast

from sqlalchemy import CheckConstraint, Table, UniqueConstraint

from app.core.config import DatabaseSettings
from app.infrastructure.db.models import (
    Answer,
    Base,
    Document,
    ErmQueryEmbedding,
    ErmScore,
    Evidence,
    Message,
    MessageEvidenceCandidate,
    Segment,
    Source,
    Thread,
)
from app.infrastructure.db.session import create_engine


def _table(model: type[Base]) -> Table:
    return cast(Table, model.__table__)


def _check_constraints(table: Table) -> list[CheckConstraint]:
    return [
        cast(CheckConstraint, constraint)
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    ]


def _unique_constraints(table: Table) -> list[UniqueConstraint]:
    return [
        cast(UniqueConstraint, constraint)
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    ]


def test_document_table_columns_match_schema() -> None:
    cols = {c.name: c for c in _table(Document).c}

    assert Document.__tablename__ == "documents"
    assert str(cols["id"].type) == "UUID"
    assert cols["id"].primary_key
    assert str(cols["source_id"].type) == "UUID"
    assert not cols["source_id"].nullable
    assert str(cols["version_number"].type) == "INTEGER"
    assert str(cols["status"].type) == "TEXT"
    assert str(cols["is_current"].type) == "BOOLEAN"
    assert len(cols) == 22


def test_source_and_document_version_lifecycle_schema() -> None:
    source_cols = {c.name: c for c in _table(Source).c}
    document_cols = {c.name: c for c in _table(Document).c}

    assert Source.__tablename__ == "sources"
    assert not source_cols["owner_id"].nullable
    assert not source_cols["source_key"].nullable
    assert any(
        isinstance(constraint, UniqueConstraint)
        and constraint.name == "uq_sources_owner_source_key"
        and {column.name for column in constraint.columns} == {"owner_id", "source_key"}
        for constraint in _table(Source).constraints
    )
    assert "deleted_at" in source_cols
    assert "canonical_document_id" in document_cols
    assert "warnings" in document_cols


def test_evidence_table_columns_match_schema() -> None:
    cols = {c.name: c for c in _table(Evidence).c}

    assert Evidence.__tablename__ == "evidence"
    assert str(cols["id"].type) == "UUID"
    assert cols["id"].primary_key
    assert len(cols) == 12


def test_thread_table_columns_match_schema() -> None:
    cols = {c.name: c for c in _table(Thread).c}

    assert Thread.__tablename__ == "threads"
    assert str(cols["id"].type) == "UUID"
    assert cols["id"].primary_key
    assert str(cols["title"].type) == "TEXT"
    assert not cols["title"].nullable
    assert str(cols["summary"].type) == "TEXT"
    assert not cols["summary"].nullable
    assert len(cols) == 7


def test_message_table_columns_match_schema() -> None:
    table = _table(Message)
    cols = {c.name: c for c in table.c}

    assert Message.__tablename__ == "messages"
    assert str(cols["thread_id"].type) == "UUID"
    assert str(cols["position"].type) == "INTEGER"
    assert str(cols["role"].type) == "TEXT"
    assert str(cols["status"].type) == "TEXT"
    assert str(cols["sub_queries"].type) == "JSONB"
    assert str(cols["reply_to_message_id"].type) == "UUID"

    checks = _check_constraints(table)
    assert any("role" in str(constraint.sqltext) for constraint in checks)
    assert any("status" in str(constraint.sqltext) for constraint in checks)

    unique_constraints = _unique_constraints(table)
    assert any(
        tuple(column.name for column in constraint.columns) == ("thread_id", "position")
        for constraint in unique_constraints
    )

    assert len(cols) == 14


def test_answer_table_columns_match_schema() -> None:
    cols = {c.name: c for c in _table(Answer).c}

    assert Answer.__tablename__ == "answers"
    assert str(cols["message_id"].type) == "UUID"
    assert not cols["message_id"].nullable
    assert cols["message_id"].unique
    assert len(cols) == 8


def test_segment_table_columns_match_schema() -> None:
    table = _table(Segment)
    cols = {c.name: c for c in table.c}

    assert Segment.__tablename__ == "segments"
    assert str(cols["answer_id"].type) == "UUID"
    assert str(cols["rating"].type) == "TEXT"
    checks = _check_constraints(table)
    assert any("rating" in str(constraint.sqltext) for constraint in checks)
    unique_constraints = _unique_constraints(table)
    assert any(
        tuple(column.name for column in constraint.columns)
        == ("answer_id", "segment_index")
        for constraint in unique_constraints
    )


def test_message_evidence_candidate_table_columns_match_schema() -> None:
    table = _table(MessageEvidenceCandidate)
    cols = {c.name: c for c in table.c}

    assert MessageEvidenceCandidate.__tablename__ == "message_evidence_candidates"
    assert str(cols["message_id"].type) == "UUID"
    assert cols["message_id"].primary_key
    checks = _check_constraints(table)
    assert any("stage" in str(constraint.sqltext) for constraint in checks)
    unique_constraints = _unique_constraints(table)
    assert any(
        tuple(column.name for column in constraint.columns)
        == ("message_id", "stage", "rank")
        for constraint in unique_constraints
    )


def test_erm_query_embedding_table_columns_match_schema() -> None:
    cols = {c.name: c for c in _table(ErmQueryEmbedding).c}

    assert ErmQueryEmbedding.__tablename__ == "erm_query_embeddings"
    assert str(cols["query_embedding_hash"].type) == "TEXT"
    assert cols["query_embedding_hash"].primary_key
    assert str(cols["embedding"].type) == "JSONB"
    assert len(cols) == 4


def test_erm_scores_table_columns_match_schema() -> None:
    cols = {c.name: c for c in _table(ErmScore).c}

    assert ErmScore.__tablename__ == "erm_scores"
    assert str(cols["query_embedding_hash"].type) == "TEXT"
    assert cols["query_embedding_hash"].primary_key
    assert str(cols["evidence_id"].type) == "UUID"
    assert cols["evidence_id"].primary_key
    assert str(cols["boost_score"].type) == "DOUBLE PRECISION"
    assert str(cols["penalty_score"].type) == "DOUBLE PRECISION"
    assert len(cols) == 6


def test_create_engine_uses_correct_url() -> None:
    settings = DatabaseSettings(
        host="pg.example.com",
        port=5433,
        user="admin",
        password="secret",
        db="ragdb",
    )

    engine = create_engine(settings)

    assert engine.url.drivername == "postgresql+asyncpg"
    assert engine.url.host == "pg.example.com"
    assert engine.url.port == 5433
    assert engine.url.username == "admin"
    assert engine.url.password == "secret"
    assert engine.url.database == "ragdb"
