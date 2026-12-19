import logging
import time
from collections import Counter
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass

from recon.assistant.guardrail import ALLOWED_TABLES, MAX_ROWS, validate_question, validate_sql
from recon.assistant.llm import LLM, LLMError, Unanswerable
from recon.assistant.prompts import TEXT_TO_SQL
from recon.db.repository import DBRepository, Row

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Answer:
    sql: str
    columns: list[str]
    rows: list[Row]


class StageTimer:
    def __init__(self) -> None:
        self._started = time.perf_counter()
        self._fields: dict[str, float | str] = {}

    @contextmanager
    def stage(self, name: str) -> Generator[None]:
        started = time.perf_counter()
        try:
            yield
        except Exception:
            self._fields["failed_stage"] = name
            raise
        finally:
            elapsed = round((time.perf_counter() - started) * 1000, 2)
            self._fields[f"{name}_ms"] = float(self._fields.get(f"{name}_ms", 0)) + elapsed

    def fields(self) -> dict[str, float | str]:
        return {**self._fields, "total_ms": round((time.perf_counter() - self._started) * 1000, 2)}


class AssistantService:
    def __init__(self, repo: DBRepository, llm: LLM, query_timeout: float, samples: int = 1) -> None:
        self._repo = repo
        self._llm = llm
        self._query_timeout = query_timeout
        self._samples = samples

    def ask(self, question: str) -> Answer | Unanswerable:
        timer = StageTimer()
        try:
            with timer.stage("question"):
                question = validate_question(question)
            with timer.stage("schema"):
                schema = "\n".join(self._repo.list_table_definitions(ALLOWED_TABLES))
            reply = self._vote(question, schema, timer)
        except Exception as e:
            log.warning(
                "assistant request failed",
                extra={"error_type": type(e).__name__, "error": str(e), **timer.fields()},
            )
            raise
        if isinstance(reply, Unanswerable):
            log.info("assistant declined", extra={"reason": reply.reason, **timer.fields()})
            return reply
        log.info(
            "assistant answered",
            extra={"question_chars": len(question), "row_count": len(reply.rows), **timer.fields()},
        )
        return reply

    def _vote(self, question: str, schema: str, timer: StageTimer) -> Answer | Unanswerable:
        votes: Counter[tuple[str, ...] | None] = Counter()
        replies: dict[tuple[str, ...] | None, Answer | Unanswerable] = {}
        error: Exception | None = None
        for sample in range(self._samples):
            try:
                reply = self._sample(question, schema, sample, timer)
            except (LLMError, ValueError) as e:
                if self._samples == 1:
                    raise
                log.warning(
                    "assistant sample failed",
                    extra={"sample": sample, "error_type": type(e).__name__, "error": str(e)},
                )
                error = e
                continue
            key = None if isinstance(reply, Unanswerable) else tuple(sorted(map(repr, reply.rows)))
            votes[key] += 1
            replies.setdefault(key, reply)
            if votes[key] > self._samples // 2:
                break
        if error is not None and not votes:
            raise error
        winner = max(votes, key=votes.__getitem__)
        if self._samples > 1:
            log.info(
                "assistant voted",
                extra={
                    "samples": self._samples,
                    "answered_samples": votes.total(),
                    "distinct_results": len(votes),
                    "winner_votes": votes[winner],
                },
            )
        return replies[winner]

    def _sample(self, question: str, schema: str, sample: int, timer: StageTimer) -> Answer | Unanswerable:
        with timer.stage("llm"):
            generated = self._llm.generate_sql(question, schema, self._validate, sample)
        if isinstance(generated, Unanswerable):
            return generated
        with timer.stage("guardrail"):
            sql = self._validate(generated)
        log.info(
            "assistant executing guarded sql",
            extra={"sql": sql, "sample": sample, "prompt_version": TEXT_TO_SQL.version},
        )
        with timer.stage("query"):
            columns, rows = self._repo.run_query(sql, self._query_timeout, MAX_ROWS)
        return Answer(sql, columns, rows)

    def _validate(self, sql: str) -> str:
        return validate_sql(sql, self._repo.validate_query_schema)
