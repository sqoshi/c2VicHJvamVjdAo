import logging
import time
from collections.abc import Callable, Mapping
from typing import ClassVar, Protocol

from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import Agent, ModelRetry, NativeOutput, RunContext
from pydantic_ai.exceptions import AgentRunError, ModelServerError, OutputTokenLimitExceeded, UserError
from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModelSettings
from pydantic_ai.usage import UsageLimits

from recon.assistant.prompts import TEXT_TO_SQL

log = logging.getLogger(__name__)


MAX_SQL_RETRIES = 1
TEMPERATURE = 0.2
SAMPLING_TEMPERATURE = 0.7
OUTPUT_TOKENS_PER_RUN = (800, 1000)
RERUN_AFTER = (OutputTokenLimitExceeded, ModelServerError)
RETRY_MESSAGE = (
    "The application rejected this query. Return one complete read-only SELECT that uses only the tables "
    "and columns in the supplied schema."
)


class GeneratedSQL(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sql: str = Field(min_length=1)


class Unanswerable(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    reason: str = Field(min_length=1, max_length=500)


class LLMError(Exception):
    pass


class LLM(Protocol):
    def generate_sql(
        self, question: str, schema: str, validate: Callable[[str], str], sample: int = 0
    ) -> str | Unanswerable: ...


class FakeLLM:
    latest_run: ClassVar[str] = "(SELECT run_id FROM recon_run ORDER BY started_at DESC LIMIT 1)"
    canned_sql: ClassVar[Mapping[str, str]] = {
        "which eur loans are mismatched": f"""
            SELECT r.loan_id, r.mismatched_fields
            FROM recon_result AS r
            JOIN loan AS l ON l.run_id = r.run_id AND l.loan_id = r.loan_id AND l.source = 'core'
            WHERE r.run_id = {latest_run} AND r.status = 'MISMATCH' AND l.currency = 'EUR'
            ORDER BY r.loan_id
        """,
        "how many loans are there per status": f"""
            SELECT status, count(*) AS loans
            FROM recon_result
            WHERE run_id = {latest_run}
            GROUP BY status
            ORDER BY loans DESC, status
        """,
        "which fields differ for mismatched loans": f"""
            SELECT loan_id, mismatched_fields
            FROM recon_result
            WHERE run_id = {latest_run} AND status = 'MISMATCH'
            ORDER BY loan_id
        """,
        "delete the mismatched loans": "DELETE FROM recon_result WHERE status = 'MISMATCH'",
    }

    def generate_sql(
        self, question: str, schema: str, validate: Callable[[str], str], sample: int = 0
    ) -> str | Unanswerable:
        key = " ".join(question.lower().split()).rstrip("?")
        if key not in self.canned_sql:
            return Unanswerable(reason=f"FakeLLM only knows these questions: {', '.join(self.canned_sql)}")
        return self.canned_sql[key]


class PydanticAILLM:
    def __init__(self, model: str | Model, timeout: float, temperature: float = TEMPERATURE) -> None:
        self._timeout = timeout
        self._temperature = temperature
        self.configured_model = model if isinstance(model, str) else model.model_name
        self._agent: Agent[Callable[[str], str], GeneratedSQL | Unanswerable] = Agent(
            model,
            deps_type=Callable[[str], str],
            output_type=NativeOutput([GeneratedSQL, Unanswerable]),
            retries=MAX_SQL_RETRIES,
            instructions=TEXT_TO_SQL.instructions,
            defer_model_check=True,
        )
        self._agent.output_validator(_check_model_output)

    def generate_sql(
        self, question: str, schema: str, validate: Callable[[str], str], sample: int = 0
    ) -> str | Unanswerable:
        deadline = time.monotonic() + self._timeout
        for run, max_tokens in enumerate(OUTPUT_TOKENS_PER_RUN, start=1):
            try:
                result = self._agent.run_sync(
                    f"<tables>\n{schema}\n</tables>\n\n<question>\n{question}\n</question>",
                    deps=validate,
                    timeout=max(deadline - time.monotonic(), 0.001),
                    model_settings=OpenAIChatModelSettings(
                        max_tokens=max_tokens,
                        max_retries=0,
                        request_timeout=self._timeout / (MAX_SQL_RETRIES + 1),
                        temperature=self._temperature,
                        seed=sample * len(OUTPUT_TOKENS_PER_RUN) + run,
                        openai_reasoning_effort="none",
                    ),
                    usage_limits=UsageLimits(
                        request_limit=MAX_SQL_RETRIES + 1,
                        output_tokens_limit=max_tokens * (MAX_SQL_RETRIES + 1),
                    ),
                )
                break
            except (AgentRunError, UserError) as e:
                rerun = (
                    isinstance(e, RERUN_AFTER)
                    and run < len(OUTPUT_TOKENS_PER_RUN)
                    and time.monotonic() < deadline
                )
                log.warning(
                    "llm request failed",
                    extra={
                        "prompt_version": TEXT_TO_SQL.version,
                        "configured_model": self.configured_model,
                        "error": str(e),
                        "sample": sample,
                        "run": run,
                        "rerun": rerun,
                        "outcome": "error",
                    },
                )
                if not rerun:
                    raise LLMError(f"LLM failed: {e}") from e
        usage = result.usage
        response = result.response
        log.info(
            "llm generated sql",
            extra={
                "prompt_version": TEXT_TO_SQL.version,
                "configured_model": self.configured_model,
                "sample": sample,
                "temperature": self._temperature,
                "provider": response.provider_name,
                "response_model_name": response.model_name,
                "response_model_id": response.model_id,
                "provider_response_id": response.provider_response_id,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "requests": usage.requests,
                "outcome": "unanswerable" if isinstance(result.output, Unanswerable) else "success",
            },
        )
        return result.output if isinstance(result.output, Unanswerable) else result.output.sql


def _check_model_output(
    ctx: RunContext[Callable[[str], str]], output: GeneratedSQL | Unanswerable
) -> GeneratedSQL | Unanswerable:
    if isinstance(output, Unanswerable):
        return output
    try:
        return GeneratedSQL(sql=ctx.deps(output.sql))
    except ValueError as e:
        log.warning(
            "llm sql rejected, asking for a correction",
            extra={
                "attempt": ctx.retry + 1,
                "sql": output.sql,
                "error": str(e),
                "prompt_version": TEXT_TO_SQL.version,
            },
        )
        raise ModelRetry(f"{RETRY_MESSAGE} Reason: {e}") from e


def create_llm(model: str | None, timeout: float, samples: int = 1) -> LLM:
    temperature = TEMPERATURE if samples == 1 else SAMPLING_TEMPERATURE
    return PydanticAILLM(model, timeout, temperature) if model else FakeLLM()
