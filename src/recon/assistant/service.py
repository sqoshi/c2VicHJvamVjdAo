import logging
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass

from recon.assistant.guardrail import ALLOWED_TABLES, MAX_ROWS, validate_question, validate_sql
from recon.assistant.llm import LLM, Unanswerable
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
            self._fields[f"{name}_ms"] = round((time.perf_counter() - started) * 1000, 2)

    def fields(self) -> dict[str, float | str]:
        return {**self._fields, "total_ms": round((time.perf_counter() - self._started) * 1000, 2)}


class AssistantService:
    def __init__(self, repo: DBRepository, llm: LLM, query_timeout: float) -> None:
        self._repo = repo
        self._llm = llm
        self._query_timeout = query_timeout

    def ask(self, question: str) -> Answer | Unanswerable:
        timer = StageTimer()
        try:
            with timer.stage("question"):
                question = validate_question(question)
            with timer.stage("schema"):
                schema = "\n".join(self._repo.list_table_definitions(ALLOWED_TABLES))
            with timer.stage("llm"):
                generated = self._llm.generate_sql(question, schema, self._validate)
            if isinstance(generated, Unanswerable):
                log.info("assistant declined", extra={"reason": generated.reason, **timer.fields()})
                return generated
            with timer.stage("guardrail"):
                sql = self._validate(generated)
            log.info(
                "assistant executing guarded sql", extra={"sql": sql, "prompt_version": TEXT_TO_SQL.version}
            )
            with timer.stage("query"):
                columns, rows = self._repo.run_query(sql, self._query_timeout, MAX_ROWS)
        except Exception as e:
            log.warning(
                "assistant request failed",
                extra={"error_type": type(e).__name__, "error": str(e), **timer.fields()},
            )
            raise
        log.info(
            "assistant answered",
            extra={"question_chars": len(question), "row_count": len(rows), **timer.fields()},
        )
        return Answer(sql, columns, rows)

    def _validate(self, sql: str) -> str:
        return validate_sql(sql, self._repo.validate_query_schema)
