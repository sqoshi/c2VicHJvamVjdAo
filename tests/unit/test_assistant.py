import asyncio
import json
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path

import pytest
from conftest import DATA, MEMORY_LIMIT
from pydantic_ai import Embedder, capture_run_messages
from pydantic_ai.embeddings import EmbeddingResult, EmbeddingSettings, TestEmbeddingModel
from pydantic_ai.embeddings.base import EmbedInputType
from pydantic_ai.exceptions import ModelHTTPError, ModelServerError, OutputTokenLimitExceeded
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from recon.assistant.cache import SemanticCache
from recon.assistant.guardrail import MAX_QUESTION_CHARS, UnsafeSQLError, validate_sql
from recon.assistant.llm import (
    RETRY_MESSAGE,
    FakeLLM,
    LLMError,
    PydanticAILLM,
    Unanswerable,
    create_llm,
)
from recon.assistant.prompts import EXAMPLES, TEXT_TO_SQL
from recon.assistant.service import AssistantService
from recon.db.repository import DBRepository
from recon.pipeline.service import PipelineService


class RecordingLLM:
    def __init__(self, sql: str = "SELECT count(*) AS results FROM recon_result") -> None:
        self.schema = ""
        self.sql = sql

    def generate_sql(self, question: str, schema: str, validate: Callable[[str], str]) -> str:
        self.schema = schema
        return self.sql


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[DBRepository]:
    database = tmp_path / "recon.duckdb"
    core, ledger, out = DATA / "core_loans.csv", DATA / "ledger_loans.csv", tmp_path / "results.csv"
    with DBRepository(database, MEMORY_LIMIT, allowed_paths=[core, ledger, out]) as writer:
        service = PipelineService(writer)
        service.run(service.ingest(core, ledger), out)
    with DBRepository(database, MEMORY_LIMIT, read_only=True) as reader:
        yield reader


# --- TASK.md: O3 Ask the data ---------------------------------------------------------------------
def test_fake_llm_is_used_unless_a_model_is_configured() -> None:
    assert isinstance(create_llm(None, timeout=5), FakeLLM)
    assert isinstance(create_llm("ollama:qwen3:4b", timeout=5), PydanticAILLM)


def test_question_is_answered_with_guarded_sql(repo: DBRepository) -> None:
    answer = AssistantService(repo, FakeLLM(), query_timeout=5).ask("Which EUR loans are mismatched?")

    assert answer.sql.endswith("LIMIT 100")
    assert answer.rows == [
        ("LN-0009", ["principal"]),
        ("LN-0011", ["status"]),
        ("LN-0014", ["interest_rate", "maturity_date"]),
    ]


def test_rejected_sql_never_reaches_the_database(repo: DBRepository, monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[str] = []
    monkeypatch.setattr(repo, "run_query", lambda query, timeout, max_rows: executed.append(query))
    llm = RecordingLLM("SELECT * FROM recon_result; DELETE FROM recon_result")

    with pytest.raises(UnsafeSQLError):
        AssistantService(repo, llm, query_timeout=5).ask("How many results are there?")

    assert executed == []


# --- beyond TASK.md -------------------------------------------------------------------------------
@pytest.mark.parametrize(("question", "sql"), EXAMPLES)
def test_prompt_examples_pass_the_guardrail_and_run(repo: DBRepository, question: str, sql: str) -> None:
    columns, _ = repo.run_query(validate_sql(sql, repo.validate_query_schema), 5, 100)

    assert columns


def test_llm_sees_the_table_definitions(repo: DBRepository) -> None:
    llm = RecordingLLM()

    answer = AssistantService(repo, llm, query_timeout=5).ask("How many results are there?")

    assert answer.rows == [(14,)]
    assert "CREATE TABLE recon_result(" in llm.schema
    assert "'MISMATCH'" in llm.schema


def test_generated_sql_must_match_database_schema(repo: DBRepository) -> None:
    llm = RecordingLLM("SELECT made_up_column FROM recon_result")

    with pytest.raises(ValueError, match="does not match the database schema"):
        AssistantService(repo, llm, query_timeout=5).ask("How many results are there?")


def test_rejected_sql_is_retried_with_the_validation_reason(repo: DBRepository) -> None:
    seen: list[list[ModelMessage]] = []

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(list(messages))
        sql = (
            "SELECT made_up_column FROM recon_result"
            if len(seen) == 1
            else "SELECT count(*) AS n FROM recon_result"
        )
        return ModelResponse(parts=[TextPart(json.dumps(sql_output(sql)))])

    answer = AssistantService(repo, PydanticAILLM(FunctionModel(model), timeout=5), query_timeout=5).ask(
        "How many results are there?"
    )

    assert answer.rows == [(14,)]
    assert len(seen) == 2
    sent_to_model = str(seen[1])
    assert RETRY_MESSAGE in sent_to_model
    assert "made_up_column" in sent_to_model
    assert "does not match the database schema" in sent_to_model


def test_query_errors_never_reach_the_model(repo: DBRepository) -> None:
    seen: list[list[ModelMessage]] = []

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append(list(messages))
        return ModelResponse(
            parts=[
                TextPart(json.dumps(sql_output("SELECT CAST(customer_name AS INTEGER) AS n FROM raw_loan")))
            ]
        )

    with pytest.raises(ValueError, match="Nordic Timber AB"):
        AssistantService(repo, PydanticAILLM(FunctionModel(model), timeout=5), query_timeout=5).ask(
            "Convert the customer names to numbers"
        )

    assert len(seen) == 1
    assert "Nordic" not in str(seen)


def test_fake_llm_declines_questions_it_does_not_know(repo: DBRepository) -> None:
    answer = AssistantService(repo, FakeLLM(), query_timeout=5).ask("What is the meaning of life?")

    assert isinstance(answer, Unanswerable)
    assert "which eur loans are mismatched" in answer.reason


def test_model_may_decline_instead_of_guessing(repo: DBRepository) -> None:
    llm = PydanticAILLM(
        answering({"result": {"kind": "Unanswerable", "data": {"reason": "Not about loans."}}}), 5
    )

    answer = AssistantService(repo, llm, query_timeout=5).ask("What is the weather in Warsaw?")

    assert answer == Unanswerable(reason="Not about loans.")


def test_question_length_is_a_guardrail(repo: DBRepository) -> None:
    with pytest.raises(UnsafeSQLError, match="too long"):
        AssistantService(repo, FakeLLM(), query_timeout=5).ask("x" * (MAX_QUESTION_CHARS + 1))


def sql_output(sql: str) -> dict[str, object]:
    return {"result": {"kind": "GeneratedSQL", "data": {"sql": sql}}}


def answering(output: dict[str, object]) -> FunctionModel:
    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[TextPart(json.dumps(output))])

    return FunctionModel(model)


def test_pydantic_ai_llm_sends_schema_and_question() -> None:
    llm = PydanticAILLM(answering(sql_output("SELECT 1")), timeout=5)

    with capture_run_messages() as messages:
        sql = llm.generate_sql(
            "Which EUR loans are mismatched?", "CREATE TABLE recon_result(loan_id VARCHAR)", lambda sql: sql
        )

    request = messages[0]
    assert sql == "SELECT 1"
    assert request.instructions == TEXT_TO_SQL.instructions
    assert request.parts[0].content == (
        "<tables>\nCREATE TABLE recon_result(loan_id VARCHAR)\n</tables>\n\n"
        "<question>\nWhich EUR loans are mismatched?\n</question>"
    )


def test_output_that_breaks_the_schema_becomes_an_llm_error() -> None:
    llm = PydanticAILLM(
        answering({"result": {"kind": "GeneratedSQL", "data": {"query": "SELECT 1"}}}), timeout=5
    )

    with pytest.raises(LLMError):
        llm.generate_sql("Which EUR loans are mismatched?", "", lambda sql: sql)


def test_ollama_needs_a_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)

    with pytest.raises(LLMError, match="OLLAMA_BASE_URL"):
        create_llm("ollama:qwen3:4b", timeout=5).generate_sql("q", "", lambda sql: sql)


def test_llm_gets_at_most_two_attempts() -> None:
    calls = 0

    def always_wrong(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        return ModelResponse(parts=[TextPart(json.dumps(sql_output("DROP TABLE loan")))])

    def reject(sql: str) -> str:
        raise ValueError("rejected")

    with pytest.raises(LLMError):
        PydanticAILLM(FunctionModel(always_wrong), timeout=5).generate_sql("q", "", reject)
    assert calls == 2


def test_slow_query_is_interrupted(repo: DBRepository) -> None:
    with pytest.raises(ValueError, match="timed out"):
        repo.run_query(
            "SELECT count(*) FROM range(100000) a, range(100000) b WHERE a.range + b.range = -1", 0.2, 100
        )


def test_query_fetches_at_most_the_row_cap_even_without_a_limit(repo: DBRepository) -> None:
    columns, rows = repo.run_query("SELECT range AS n FROM range(1000000)", 5, max_rows=100)

    assert (columns, len(rows)) == (["n"], 100)


def test_a_hanging_model_request_fails_after_its_own_deadline() -> None:
    calls = 0

    async def hangs_once(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.sleep(5)
        return ModelResponse(parts=[TextPart(json.dumps(sql_output("SELECT 1")))])

    llm = PydanticAILLM(FunctionModel(hangs_once), timeout=1)

    with pytest.raises(LLMError, match=r"timed out after 0\.5 seconds"):
        llm.generate_sql("q", "", lambda sql: sql)
    assert calls == 1


def test_a_server_error_is_rerun_once_with_another_seed_and_more_tokens() -> None:
    settings: list[tuple[object, object]] = []

    def fails_once(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        model_settings = info.model_settings or {}
        settings.append((model_settings.get("seed"), model_settings.get("max_tokens")))
        if len(settings) == 1:
            raise ModelHTTPError.for_category(ModelServerError, status_code=500, model_name="m")
        return ModelResponse(parts=[TextPart(json.dumps(sql_output("SELECT 1")))])

    sql = PydanticAILLM(FunctionModel(fails_once), timeout=5).generate_sql("q", "", lambda sql: sql)

    assert sql == "SELECT 1"
    assert settings == [(1, 800), (2, 1000)]


def test_a_model_stuck_in_a_loop_twice_is_an_llm_error() -> None:
    calls = 0

    def loops(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        raise OutputTokenLimitExceeded("token limit reached")

    with pytest.raises(LLMError, match="token limit reached"):
        PydanticAILLM(FunctionModel(loops), timeout=5).generate_sql("q", "", lambda sql: sql)
    assert calls == 2


# --- question cache -------------------------------------------------------------------------------
class KnownEmbeddings(TestEmbeddingModel):
    def __init__(self, vectors: Mapping[str, list[float]]) -> None:
        super().__init__()
        self.vectors = vectors

    async def embed(
        self,
        inputs: str | Sequence[str],
        *,
        input_type: EmbedInputType,
        settings: EmbeddingSettings | None = None,
    ) -> EmbeddingResult:
        result = await super().embed(inputs, input_type=input_type, settings=settings)
        result.embeddings = [self.vectors[text] for text in result.inputs]
        return result


QUESTION_VECTORS = {
    "How many results are there?": [1.0, 0.0, 0.0],
    "What is the number of results?": [0.99, 0.1, 0.0],
    "Which loans are missing in the ledger?": [0.0, 1.0, 0.0],
}


class CountingLLM(RecordingLLM):
    def __init__(self, sql: str = "SELECT count(*) AS results FROM recon_result") -> None:
        super().__init__(sql)
        self.calls = 0

    def generate_sql(self, question: str, schema: str, validate: Callable[[str], str]) -> str:
        self.calls += 1
        return super().generate_sql(question, schema, validate)


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[SemanticCache]:
    embedder = Embedder(KnownEmbeddings(QUESTION_VECTORS))
    with SemanticCache(tmp_path / "question_cache.duckdb", embedder, threshold=0.9) as cache:
        yield cache


def test_a_similar_question_reuses_the_cached_query(repo: DBRepository, cache: SemanticCache) -> None:
    llm = CountingLLM()
    service = AssistantService(repo, llm, query_timeout=5, cache=cache)

    first = service.ask("How many results are there?")
    second = service.ask("What is the number of results?")

    assert llm.calls == 1
    assert first == second


def test_a_different_question_goes_to_the_model(repo: DBRepository, cache: SemanticCache) -> None:
    llm = CountingLLM()
    service = AssistantService(repo, llm, query_timeout=5, cache=cache)

    service.ask("How many results are there?")
    service.ask("Which loans are missing in the ledger?")

    assert llm.calls == 2


def test_a_cached_query_goes_through_the_guardrail_again(
    repo: DBRepository, cache: SemanticCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cache, "find", lambda embedding, scope: "DELETE FROM recon_result")
    llm = CountingLLM()

    with pytest.raises(UnsafeSQLError):
        AssistantService(repo, llm, query_timeout=5, cache=cache).ask("How many results are there?")

    assert llm.calls == 0


def test_only_queries_that_ran_are_cached(repo: DBRepository, cache: SemanticCache) -> None:
    failing = AssistantService(
        repo, CountingLLM("SELECT made_up_column FROM recon_result"), query_timeout=5, cache=cache
    )
    with pytest.raises(ValueError):
        failing.ask("How many results are there?")
    llm = CountingLLM()

    AssistantService(repo, llm, query_timeout=5, cache=cache).ask("What is the number of results?")

    assert llm.calls == 1


def test_a_failing_embedding_model_skips_the_cache(repo: DBRepository, tmp_path: Path) -> None:
    with SemanticCache(tmp_path / "cache.duckdb", Embedder(KnownEmbeddings({})), threshold=0.9) as cache:
        answer = AssistantService(repo, CountingLLM(), query_timeout=5, cache=cache).ask(
            "How many results are there?"
        )

    assert answer.rows == [(14,)]
