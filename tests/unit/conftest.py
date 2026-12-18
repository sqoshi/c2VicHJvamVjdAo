from collections.abc import Callable, Sequence
from pathlib import Path

import duckdb
import polars as pl
import pytest
from pydantic_ai import models

from recon.db.repository import DBRepository
from recon.pipeline.sources import CoreSource, LedgerSource, Source

models.ALLOW_MODEL_REQUESTS = False

DATA = Path(__file__).parents[2] / "data"
MEMORY_LIMIT = "256MB"
CORE_HEADER = "loan_id,customer_name,currency,principal,interest_rate,maturity_date,status"
LEDGER_HEADER = "LoanRef;Customer;Maturity;Ccy;Outstanding;Rate;State"
HEADERS: dict[type[Source], str] = {CoreSource: CORE_HEADER, LedgerSource: LEDGER_HEADER}

Silver = Callable[..., pl.DataFrame]
Gold = Callable[[Sequence[str], Sequence[str]], pl.DataFrame]


def read_db(database: Path, sql: str) -> pl.DataFrame:
    with duckdb.connect(database, read_only=True) as con:
        cursor = con.execute(sql)
        columns = [column[0] for column in cursor.description or []]
        return pl.DataFrame(cursor.fetchall(), schema=columns, orient="row")


def write_csv(path: Path, header: str, *rows: str) -> Path:
    path.write_text("\n".join([header, *rows]), encoding="utf-8")
    return path


def csv_of(source_type: type[Source], directory: Path) -> Path:
    return directory / f"{source_type.name}.csv"


def build_silver(repo: DBRepository, directory: Path, source_type: type[Source], rows: Sequence[str]) -> None:
    path = write_csv(csv_of(source_type, directory), HEADERS[source_type], *rows)
    header = source_type.check_header(path)
    repo.load_raw_loans("i1", source_type.name, str(path), source_type.separator, header, source_type.columns)
    repo.insert_loans("r1", "i1", source_type.name, source_type.parsed)


def silver_of(source_type: type[Source], directory: Path) -> Silver:
    def silver(*rows: str) -> pl.DataFrame:
        database = directory / f"{source_type.name}.duckdb"
        with DBRepository(database, MEMORY_LIMIT, allowed_paths=[csv_of(source_type, directory)]) as repo:
            build_silver(repo, directory, source_type, rows)
        return read_db(database, "SELECT * FROM loan ORDER BY line_no")

    return silver


@pytest.fixture
def core(tmp_path: Path) -> Silver:
    return silver_of(CoreSource, tmp_path)


@pytest.fixture
def ledger(tmp_path: Path) -> Silver:
    return silver_of(LedgerSource, tmp_path)


@pytest.fixture
def gold(tmp_path: Path) -> Gold:
    def reconcile(core_rows: Sequence[str], ledger_rows: Sequence[str]) -> pl.DataFrame:
        database = tmp_path / "gold.duckdb"
        sources = [csv_of(CoreSource, tmp_path), csv_of(LedgerSource, tmp_path)]
        with DBRepository(database, MEMORY_LIMIT, allowed_paths=sources) as repo:
            build_silver(repo, tmp_path, CoreSource, core_rows)
            build_silver(repo, tmp_path, LedgerSource, ledger_rows)
            repo.insert_results("r1")
        return read_db(database, "SELECT * EXCLUDE (run_id) FROM recon_result ORDER BY loan_id")

    return reconcile
