import json
import multiprocessing
import os
import shutil
import subprocess
import sys
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import duckdb
import pytest
from loan_files import generate

ROWS = int(os.environ.get("PERF_ROWS", "1000000"))
MEMORY_LIMIT = os.environ.get("RECON_MEMORY_LIMIT", "750MB")
KEEP_DATA = os.environ.get("PERF_KEEP_DATA", "1") == "1"
PROFILE = os.environ.get("PERF_PROFILE", "1") == "1"
REPORTS = Path(__file__).parents[1] / "reports" / "perf"
WORK_DIR = Path(os.environ.get("PERF_WORK_DIR", REPORTS / "work"))
MB = 2**20


class ProfiledConnection:
    def __init__(
        self, con: duckdb.DuckDBPyConnection, directory: Path, queries: list[dict[str, Any]]
    ) -> None:
        self._con = con
        self._directory = directory
        self._queries = queries
        self._pending = False
        con.execute("SET enable_profiling = 'no_output'")
        con.execute("SET profiling_mode = 'detailed'")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)

    def execute(self, *args: Any) -> duckdb.DuckDBPyConnection:
        self._save_profile()
        result = self._con.execute(*args)
        self._pending = True
        return result

    def close(self) -> None:
        self._save_profile()
        self._con.close()

    def _save_profile(self) -> None:
        if not self._pending:
            return
        self._pending = False
        profile = json.loads(self._con.get_profiling_information(format="json"))
        if "query" not in profile:
            return
        path = self._directory / f"{len(self._queries):02}.json"
        path.write_text(json.dumps(profile, indent=2))
        self._queries.append(
            {
                "profile": path,
                "sql": " ".join(profile["query"]["sql"].split()),
                "seconds": round(profile["query"]["total_time"], 2),
                "peak_buffer_mb": profile["system"]["peak_buffer_memory"] // MB,
                "spilled_mb": profile["system"]["total_bytes_spilled"] // MB,
            }
        )


@contextmanager
def profiled_queries(directory: Path) -> Generator[list[dict[str, Any]]]:
    queries: list[dict[str, Any]] = []
    if not PROFILE:
        yield queries
        return
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    connect = duckdb.connect
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            duckdb,
            "connect",
            lambda *args, **kwargs: ProfiledConnection(connect(*args, **kwargs), directory, queries),
        )
        yield queries


@pytest.fixture(scope="session")
def loan_files() -> Iterator[Path]:
    directory = WORK_DIR / "data" / str(ROWS)
    if not (directory / "expected.json").exists():
        directory.mkdir(parents=True, exist_ok=True)
        generator = multiprocessing.Process(target=generate, args=(ROWS, directory))
        generator.start()
        generator.join()
        assert generator.exitcode == 0
    yield directory
    if not KEEP_DATA:
        shutil.rmtree(directory)


@pytest.fixture
def database(request: pytest.FixtureRequest) -> Path:
    path = WORK_DIR / "db" / f"{request.node.name}.duckdb"
    path.parent.mkdir(parents=True, exist_ok=True)
    for leftover in path.parent.glob(f"{path.name}*"):
        leftover.unlink()
    return path


def pytest_sessionfinish(session: pytest.Session) -> None:
    for results in (REPORTS / "memray").glob("*.bin"):
        flamegraph = [sys.executable, "-m", "memray", "flamegraph", "--force"]
        subprocess.run([*flamegraph, "--output", str(results.with_suffix(".html")), str(results)], check=True)
