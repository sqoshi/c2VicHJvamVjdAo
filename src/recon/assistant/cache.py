import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Self

import duckdb
from pydantic_ai import Embedder

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS question_cache (
    scope           VARCHAR NOT NULL,
    embedding_model VARCHAR NOT NULL,
    question        VARCHAR NOT NULL,
    embedding       FLOAT[] NOT NULL,
    sql             VARCHAR NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


class SemanticCache:
    def __init__(self, path: Path, embedder: Embedder, threshold: float) -> None:
        self._con = duckdb.connect(path)
        self._con.execute(SCHEMA)
        self._embedder = embedder
        model = embedder.model
        self._embedding_model = model if isinstance(model, str) else model.model_name
        self._threshold = threshold

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self._con.close()

    def embed(self, question: str) -> Sequence[float] | None:
        try:
            return self._embedder.embed_query_sync(question).embeddings[0]
        except Exception as e:
            log.warning("question embedding failed, skipping the cache", extra={"error": str(e)})
            return None

    def find(self, embedding: Sequence[float], scope: str) -> str | None:
        row = self._con.execute(
            """
            SELECT sql, question, list_cosine_similarity(embedding, $embedding::FLOAT[]) AS similarity
            FROM question_cache
            WHERE scope = $scope AND embedding_model = $embedding_model
            ORDER BY similarity DESC
            LIMIT 1
            """,
            {"embedding": list(embedding), "scope": scope, "embedding_model": self._embedding_model},
        ).fetchone()
        hit = row is not None and row[2] >= self._threshold
        log.info(
            "question cache lookup",
            extra={
                "hit": hit,
                "similarity": row[2] if row else None,
                "cached_question": row[1] if row else None,
                "threshold": self._threshold,
            },
        )
        return row[0] if row is not None and hit else None

    def store(self, question: str, embedding: Sequence[float], scope: str, sql: str) -> None:
        self._con.execute(
            "INSERT INTO question_cache (scope, embedding_model, question, embedding, sql) "
            "VALUES ($scope, $embedding_model, $question, $embedding, $sql)",
            {
                "scope": scope,
                "embedding_model": self._embedding_model,
                "question": question,
                "embedding": list(embedding),
                "sql": sql,
            },
        )
