import json
from collections.abc import Callable
from pathlib import Path

from conftest import MEMORY_LIMIT, REPORTS, ROWS, profiled_queries
from pytest_benchmark.fixture import BenchmarkFixture
from pytest_html import extras as html

from recon.db.repository import DBRepository
from recon.pipeline.service import PipelineService

PEAK_RSS = Path("/proc/self/status")
RESET_PEAK_RSS = Path("/proc/self/clear_refs")


def peak_rss_mb() -> int:
    line = next(line for line in PEAK_RSS.read_text().splitlines() if line.startswith("VmHWM:"))
    return int(line.split()[1]) // 1024


def measure[T](benchmark: BenchmarkFixture, extras: list[dict[str, str]], step: Callable[[], T]) -> T:
    RESET_PEAK_RSS.write_text("5")
    with profiled_queries(REPORTS / "profile" / benchmark.name) as queries:
        result = benchmark.pedantic(step, rounds=1, iterations=1)
    benchmark.extra_info.update(
        rows_per_source=ROWS,
        memory_limit=MEMORY_LIMIT,
        seconds=round(benchmark.stats.stats.mean, 2),
        peak_rss_mb=peak_rss_mb(),
        peak_buffer_mb=max((query["peak_buffer_mb"] for query in queries), default=None),
    )
    summary = ", ".join(f"{key}: {value}" for key, value in benchmark.extra_info.items())
    extras.append(html.html(f"<p>{summary}</p>"))
    extras.append(
        html.url(f"memray/memray-test_pipeline_benchmark.py-{benchmark.name}.html", name="memory over time")
    )
    for query in sorted(queries, key=lambda query: query["seconds"], reverse=True)[:5]:
        name = (
            f"{query['seconds']} s, {query['peak_buffer_mb']} MB buffer, {query['spilled_mb']} MB spilled: "
            f"{query['sql'][:80]}"
        )
        extras.append(html.url(str(query["profile"].relative_to(REPORTS)), name=name))
    return result


def ingest(database: Path, loan_files: Path) -> str:
    core, ledger = loan_files / "core.csv", loan_files / "ledger.csv"
    with DBRepository(database, MEMORY_LIMIT, allowed_paths=[core, ledger]) as repo:
        return PipelineService(repo).ingest(core, ledger)


def test_ingest(
    benchmark: BenchmarkFixture, extras: list[dict[str, str]], database: Path, loan_files: Path
) -> None:
    ingest_id = measure(benchmark, extras, lambda: ingest(database, loan_files))

    assert ingest_id


def test_run(
    benchmark: BenchmarkFixture, extras: list[dict[str, str]], database: Path, loan_files: Path
) -> None:
    ingest_id = ingest(database, loan_files)

    def run() -> dict[str, int]:
        out = database.with_suffix(".csv")
        with DBRepository(database, MEMORY_LIMIT, allowed_paths=[out]) as repo:
            result = PipelineService(repo).run(ingest_id, out)
        return {str(status): count for status, count in result.counts.items() if count}

    counts = measure(benchmark, extras, run)

    assert counts == json.loads((loan_files / "expected.json").read_text())
