import logging
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import typer
from pydantic_ai import Embedder
from rich.console import Console
from rich.table import Table

from recon import __version__
from recon.assistant.cache import SemanticCache
from recon.assistant.llm import LLMError, Unanswerable, create_llm
from recon.assistant.service import AssistantService
from recon.db.repository import DBRepository
from recon.logs import configure_logging
from recon.pipeline.service import PipelineService
from recon.pipeline.sources import ContractError

log = logging.getLogger("recon")

app = typer.Typer(
    help="Reconcile loan positions between the Core Loan System and the General Ledger.",
    add_completion=False,
    pretty_exceptions_show_locals=False,
)


@dataclass(frozen=True)
class GlobalOptions:
    database: Path
    memory_limit: str


@app.callback()
def main(
    ctx: typer.Context,
    database: Annotated[
        Path, typer.Option(dir_okay=False, envvar="RECON_DATABASE", help="DuckDB database file.")
    ] = Path("recon.duckdb"),
    memory_limit: Annotated[
        str, typer.Option(envvar="RECON_MEMORY_LIMIT", help="DuckDB memory limit, e.g. 512MB or 4GB.")
    ] = "1GB",
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Show debug logs.")] = False,
) -> None:
    configure_logging(logging.DEBUG if verbose else logging.INFO)
    ctx.obj = GlobalOptions(database, memory_limit)


@app.command()
def version() -> None:
    """Print the tool version."""
    typer.echo(__version__)


@app.command()
def ingest(
    ctx: typer.Context,
    core: Annotated[Path, typer.Option(exists=True, dir_okay=False, help="Core Loan System CSV export.")],
    ledger: Annotated[Path, typer.Option(exists=True, dir_okay=False, help="General Ledger CSV export.")],
) -> None:
    """Load both source files, as received, into bronze as one ingest."""
    options: GlobalOptions = ctx.obj
    with DBRepository(options.database, options.memory_limit, allowed_paths=[core, ledger]) as repo:
        try:
            ingest_id = PipelineService(repo).ingest(core, ledger)
        except ContractError as e:
            raise _contract_violated(e) from e
    typer.echo(ingest_id)


@app.command()
def run(
    ctx: typer.Context,
    ingest_id: Annotated[str | None, typer.Option(help="Ingest to reconcile [default: latest].")] = None,
    out: Annotated[Path, typer.Option(dir_okay=False, help="Results CSV.")] = Path("results.csv"),
    max_invalid_share: Annotated[
        float,
        typer.Option(
            min=0,
            max=1,
            envvar="RECON_MAX_INVALID_SHARE",
            help="Share of core rows with invalid values that are reported as mismatches; above it the run "
            "is rejected.",
        ),
    ] = 0.0,
) -> None:
    """Build silver and gold for an ingest and write the results CSV; a rerun replaces the same run."""
    options: GlobalOptions = ctx.obj
    with DBRepository(options.database, options.memory_limit, allowed_paths=[out]) as repo:
        service = PipelineService(repo, max_invalid_share)
        found = service.find_ingest(ingest_id)
        if found is None:
            message = (
                f"ingest {ingest_id} not found"
                if ingest_id
                else "nothing ingested yet; run `recon ingest` first"
            )
            raise typer.BadParameter(message, param_hint="'--ingest-id'")
        try:
            result = service.run(found, out)
        except ContractError as e:
            raise _contract_violated(e) from e

    typer.echo(f"run {result.run_id} (ingest {result.ingest_id})")
    for status, count in result.counts.items():
        typer.echo(f"{status:<18}{count:>6}")
    typer.echo(f"{'TOTAL':<18}{sum(result.counts.values()):>6}")


@app.command()
def ask(
    ctx: typer.Context,
    question: Annotated[str, typer.Argument(help="Question about the reconciliation results.")],
    model: Annotated[
        str | None,
        typer.Option(
            envvar="RECON_LLM_MODEL",
            help="PydanticAI model name, e.g. ollama:qwen3:4b with OLLAMA_BASE_URL (FakeLLM when not set).",
        ),
    ] = None,
    llm_timeout: Annotated[
        float,
        typer.Option(min=1, envvar="RECON_LLM_TIMEOUT", help="Seconds the LLM may take for one question."),
    ] = 30.0,
    query_timeout: Annotated[
        float, typer.Option(min=1, envvar="RECON_QUERY_TIMEOUT", help="Seconds the generated query may run.")
    ] = 10.0,
    embedding_model: Annotated[
        str | None,
        typer.Option(
            envvar="RECON_EMBEDDING_MODEL",
            help="Embedding model for the question cache, e.g. ollama:nomic-embed-text (off when not set).",
        ),
    ] = None,
    cache_threshold: Annotated[
        float,
        typer.Option(
            min=0,
            max=1,
            envvar="RECON_CACHE_THRESHOLD",
            help="Cosine similarity from which a cached query answers a new question.",
        ),
    ] = 0.9,
) -> None:
    """Answer a question with SQL from an LLM, checked by a guardrail and run read-only."""
    options: GlobalOptions = ctx.obj
    if not options.database.exists():
        raise typer.BadParameter("no database yet; run `recon ingest` first", param_hint="'--database'")
    try:
        with (
            DBRepository(options.database, options.memory_limit, read_only=True) as repo,
            _open_cache(options.database, embedding_model, cache_threshold) as cache,
        ):
            answer = AssistantService(repo, create_llm(model, llm_timeout), query_timeout, cache).ask(
                question
            )
    except (LLMError, ValueError) as e:
        typer.echo(f"Cannot answer: {e}", err=True)
        raise typer.Exit(1) from e
    if isinstance(answer, Unanswerable):
        typer.echo(f"Cannot answer: {answer.reason}")
        return
    typer.echo(answer.sql)
    table = Table(*answer.columns)
    for row in answer.rows:
        table.add_row(*[str(value) for value in row])
    Console().print(table)


@contextmanager
def _open_cache(
    database: Path, embedding_model: str | None, threshold: float
) -> Generator[SemanticCache | None]:
    if embedding_model is None:
        yield None
        return
    with SemanticCache(
        database.with_name("question_cache.duckdb"), Embedder(embedding_model), threshold
    ) as cache:
        yield cache


def _contract_violated(error: ContractError) -> typer.Exit:
    log.error("data contract violated", extra={"error": str(error), "first_invalid_values": error.violations})
    return typer.Exit(3)
