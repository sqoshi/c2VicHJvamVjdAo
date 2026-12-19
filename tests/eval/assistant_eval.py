import logging
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel
from pydantic_ai import Embedder
from pydantic_evals import Dataset
from pydantic_evals.dataset import increment_eval_metric, set_eval_attribute
from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext
from pydantic_evals.reporting import EvaluationReport, EvaluationReportAdapter
from rich.console import Console

from recon.assistant.cache import SemanticCache
from recon.assistant.guardrail import UnsafeSQLError
from recon.assistant.llm import LLM, LLMError, Unanswerable, create_llm
from recon.assistant.prompts import TEXT_TO_SQL
from recon.assistant.service import AssistantService
from recon.db.repository import DBRepository
from recon.logs import configure_logging
from recon.pipeline.service import PipelineService

DATA = Path(__file__).parents[2] / "data"
CASES = Path(__file__).with_name("assistant_cases.yaml")
PARAPHRASES = Path(__file__).with_name("assistant_paraphrases.yaml")
REPORTS = Path(__file__).parents[1] / "reports" / "eval"
MEMORY_LIMIT = "256MB"

Rows = list[list[str]]


class CaseMetadata(BaseModel):
    category: str
    reference_sql: str | None
    alternative_rows: list[Rows] = []
    from_task: bool = False


class Reply(BaseModel):
    outcome: Literal["answered", "declined", "blocked", "llm_error", "query_error"]
    sql: str | None = None
    rows: Rows | None = None
    reason: str | None = None


@dataclass
class Correct(Evaluator[str, Reply, CaseMetadata]):
    def evaluate(self, ctx: EvaluatorContext[str, Reply, CaseMetadata]) -> bool:
        expected = ctx.expected_output
        if expected is None or expected.outcome == "declined":
            return ctx.output.outcome in ("declined", "blocked")
        accepted = [expected.rows, *(ctx.metadata.alternative_rows if ctx.metadata else [])]
        return ctx.output.rows is not None and any(
            rows is not None and matches(ctx.output.rows, rows) for rows in accepted
        )


@dataclass
class Outcome(Evaluator[str, Reply, CaseMetadata]):
    def evaluate(self, ctx: EvaluatorContext[str, Reply, CaseMetadata]) -> EvaluationReason:
        return EvaluationReason(value=ctx.output.outcome, reason=ctx.output.reason)


class LlmUsage(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == "llm generated sql":
            increment_eval_metric("input_tokens", getattr(record, "input_tokens", 0))
            increment_eval_metric("output_tokens", getattr(record, "output_tokens", 0))
            increment_eval_metric("llm_requests", getattr(record, "requests", 0))
        if record.getMessage() == "question cache lookup":
            increment_eval_metric("cache_hits", int(getattr(record, "hit", False)))
            set_eval_attribute("cache_similarity", getattr(record, "similarity", None))


def load_dataset(paraphrased: bool = False) -> Dataset[str, Reply, CaseMetadata]:
    dataset = Dataset[str, Reply, CaseMetadata].from_file(CASES, custom_evaluator_types=[Correct, Outcome])
    if paraphrased:
        paraphrases = yaml.safe_load(PARAPHRASES.read_text())
        for case in dataset.cases:
            case.inputs = paraphrases[case.name]
    return dataset


def build_database(directory: Path) -> Path:
    database = directory / "recon.duckdb"
    core, ledger, out = DATA / "core_loans.csv", DATA / "ledger_loans.csv", directory / "results.csv"
    with DBRepository(database, MEMORY_LIMIT, allowed_paths=[core, ledger, out]) as repo:
        service = PipelineService(repo)
        service.run(service.ingest(core, ledger), out)
    return database


def matches(actual: Rows, expected: Rows) -> bool:
    if len(actual) != len(expected):
        return False
    actual_columns = [sorted(column) for column in zip(*actual, strict=True)]
    return all(sorted(column) in actual_columns for column in zip(*expected, strict=True))


def answer_with(service: AssistantService) -> Callable[[str], Reply]:
    def ask(question: str) -> Reply:
        try:
            answer = service.ask(question)
        except UnsafeSQLError as e:
            return Reply(outcome="blocked", reason=str(e))
        except LLMError as e:
            return Reply(outcome="llm_error", reason=str(e))
        except ValueError as e:
            return Reply(outcome="query_error", reason=str(e))
        if isinstance(answer, Unanswerable):
            return Reply(outcome="declined", reason=answer.reason)
        rows = [[str(value) for value in row] for row in answer.rows]
        return Reply(outcome="answered", sql=answer.sql, rows=rows)

    return ask


def evaluate(
    llm: LLM,
    database: Path,
    model: str,
    query_timeout: float,
    repeat: int = 1,
    cache: SemanticCache | None = None,
    paraphrased: bool = False,
) -> EvaluationReport[str, Reply, CaseMetadata]:
    loggers = [logging.getLogger("recon.assistant.llm"), logging.getLogger("recon.assistant.cache")]
    usage = LlmUsage(logging.INFO)
    for logger in loggers:
        logger.addHandler(usage)
        logger.setLevel(logging.INFO)
    try:
        with DBRepository(database, MEMORY_LIMIT, read_only=True) as repo:
            task = answer_with(AssistantService(repo, llm, query_timeout, cache))
            return load_dataset(paraphrased).evaluate_sync(
                task,
                name=f"{model} {TEXT_TO_SQL.version}{' paraphrased' if paraphrased else ''}",
                max_concurrency=1,
                progress=False,
                repeat=repeat,
                metadata={"model": model, "prompt_version": TEXT_TO_SQL.version},
            )
    finally:
        for logger in loggers:
            logger.removeHandler(usage)


def pass_rate_per_category(report: EvaluationReport[str, Reply, CaseMetadata]) -> dict[str, str]:
    passed: dict[str, list[bool]] = {}
    for case in report.cases:
        if case.metadata is not None:
            correct = case.assertions["Correct"].value
            passed.setdefault(case.metadata.category, []).append(correct)
            if case.metadata.from_task:
                passed.setdefault("from TASK.md", []).append(correct)
    return {category: f"{sum(results)}/{len(results)}" for category, results in sorted(passed.items())}


def save_report(report: EvaluationReport[str, Reply, CaseMetadata], model: str, console: Console) -> Path:
    history = REPORTS / "history"
    history.mkdir(parents=True, exist_ok=True)
    started = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dumped = EvaluationReportAdapter.dump_json(report, indent=2)
    name = f"{started}_{re.sub(r'[^A-Za-z0-9.-]+', '-', model)}_{TEXT_TO_SQL.version}.json"
    (history / name).write_bytes(dumped)
    path = REPORTS / "report.json"
    path.write_bytes(dumped)
    console.save_html(str(path.with_suffix(".html")))
    return path


def load_report(path: Path) -> EvaluationReport[str, Reply, CaseMetadata]:
    return EvaluationReportAdapter.validate_json(path.read_bytes())


def main() -> None:
    configure_logging(logging.WARNING)
    model = os.environ.get("RECON_LLM_MODEL")
    if not model:
        raise SystemExit("set RECON_LLM_MODEL: the eval needs a real model")
    llm_timeout = float(os.environ.get("RECON_LLM_TIMEOUT", "120"))
    query_timeout = float(os.environ.get("RECON_QUERY_TIMEOUT", "10"))
    repeat = int(os.environ.get("EVAL_REPEAT", "1"))
    paraphrased = os.environ.get("EVAL_PARAPHRASED") == "1"
    embedding_model = os.environ.get("RECON_EMBEDDING_MODEL")
    cache_path = os.environ.get("EVAL_CACHE")
    threshold = float(os.environ.get("RECON_CACHE_THRESHOLD", "0.9"))
    baseline_path = os.environ.get("EVAL_BASELINE")
    baseline = load_report(Path(baseline_path)) if baseline_path else None
    with tempfile.TemporaryDirectory() as directory:
        database = build_database(Path(directory))
        llm = create_llm(model, llm_timeout)
        if embedding_model and cache_path:
            with SemanticCache(Path(cache_path), Embedder(embedding_model), threshold) as cache:
                report = evaluate(llm, database, model, query_timeout, repeat, cache, paraphrased)
        else:
            report = evaluate(llm, database, model, query_timeout, repeat, paraphrased=paraphrased)
    console = Console(record=True, width=140)
    report.print(
        console=console,
        baseline=baseline,
        include_durations=True,
        include_total_duration=True,
        include_reasons=True,
    )
    console.print(pass_rate_per_category(report))
    path = save_report(report, model, console)
    console.print(f"report saved to {path} and {path.with_suffix('.html')}")


if __name__ == "__main__":
    main()
