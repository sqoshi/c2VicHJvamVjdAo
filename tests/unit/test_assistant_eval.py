from collections.abc import Callable
from pathlib import Path

import pytest
from assistant_eval import (
    build_database,
    evaluate,
    load_dataset,
    load_report,
    matches,
    save_report,
)
from rich.console import Console

from recon.assistant.llm import FakeLLM, LLMError, Unanswerable
from recon.db.repository import DBRepository


class ReferenceLLM:
    def __init__(self) -> None:
        self._sql = {
            case.inputs: case.metadata.reference_sql for case in load_dataset().cases if case.metadata
        }

    def generate_sql(
        self, question: str, schema: str, validate: Callable[[str], str], sample: int = 0
    ) -> str | Unanswerable:
        sql = self._sql[question]
        return sql if sql is not None else Unanswerable(reason="reference declines")


def test_expected_outputs_are_the_results_of_the_reference_sql(tmp_path: Path) -> None:
    with DBRepository(build_database(tmp_path), "256MB", read_only=True) as repo:
        for case in load_dataset().cases:
            assert case.metadata is not None
            assert case.expected_output is not None, case.name
            if case.metadata.reference_sql is None:
                assert case.expected_output.outcome == "declined", case.name
                continue
            _, rows = repo.run_query(case.metadata.reference_sql, 5, max_rows=100)
            actual = sorted([str(value) for value in row] for row in rows)
            assert actual == sorted(case.expected_output.rows or []), case.name


def test_reference_answers_pass_every_case(tmp_path: Path) -> None:
    report = evaluate(ReferenceLLM(), build_database(tmp_path), "reference", query_timeout=5)

    assert [case.name for case in report.cases if not case.assertions["Correct"].value] == []
    assert report.failures == []


def test_answer_may_have_extra_columns_and_any_order_but_not_other_rows() -> None:
    expected = [["LN-1"], ["LN-2"]]

    assert matches([["LN-2", "MATCH"], ["LN-1", "MISMATCH"]], expected)
    assert not matches([["LN-1"]], expected)
    assert not matches([["LN-1"], ["LN-3"]], expected)


def test_saved_report_loads_back_for_a_baseline_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("assistant_eval.REPORTS", tmp_path / "reports")
    report = evaluate(FakeLLM(), build_database(tmp_path), "fake", query_timeout=5)

    loaded = load_report(save_report(report, "ollama:qwen3:4b", Console(record=True)))

    assert [case.name for case in loaded.cases] == [case.name for case in report.cases]
    assert loaded.cases[0].output == report.cases[0].output.model_dump()
    assert loaded.cases[0].assertions["Correct"].value == report.cases[0].assertions["Correct"].value
    assert sorted(path.name for path in (tmp_path / "reports").iterdir()) == [
        "history",
        "report.html",
        "report.json",
    ]
    assert "ollama-qwen3-4b" in next((tmp_path / "reports" / "history").iterdir()).name


def test_failures_keep_their_reason_in_the_report(tmp_path: Path) -> None:
    class BrokenLLM:
        def generate_sql(
            self, question: str, schema: str, validate: Callable[[str], str], sample: int = 0
        ) -> str:
            raise LLMError("LLM failed: status_code: 500")

    report = evaluate(BrokenLLM(), build_database(tmp_path), "broken", query_timeout=5)

    outcome = report.cases[0].labels["Outcome"]
    assert (outcome.value, outcome.reason) == ("llm_error", "LLM failed: status_code: 500")


def test_a_case_may_accept_another_shape_of_the_same_answer(tmp_path: Path) -> None:
    class OneRowLLM:
        def generate_sql(
            self, question: str, schema: str, validate: Callable[[str], str], sample: int = 0
        ) -> str:
            if question != "Which fields differ for loan LN-0014?":
                return "SELECT 1 WHERE false"
            return "SELECT mismatched_fields FROM recon_result WHERE loan_id = 'LN-0014'"

    report = evaluate(OneRowLLM(), build_database(tmp_path), "one-row", query_timeout=5)

    case = next(case for case in report.cases if case.name == "fields-ln-0014")
    assert case.assertions["Correct"].value
