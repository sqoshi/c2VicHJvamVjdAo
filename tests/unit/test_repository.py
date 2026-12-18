from pathlib import Path

import duckdb
import pytest
from conftest import CORE_HEADER, MEMORY_LIMIT, read_db, write_csv

from recon.db.repository import DBRepository
from recon.pipeline.sources import CoreSource


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "recon.duckdb"


def test_raw_rows_are_loaded_with_their_line_numbers(path: Path, tmp_path: Path) -> None:
    csv = write_csv(tmp_path / "core.csv", CORE_HEADER, "a,,,,,,", "b,,,,,,", ",,,,,,")
    with DBRepository(path, MEMORY_LIMIT, allowed_paths=[csv]) as repo:
        repo.load_raw_loans(
            "b1", "core", str(csv), CoreSource.separator, CORE_HEADER.split(","), CoreSource.columns
        )

    assert read_db(path, "SELECT line_no, loan_id FROM raw_loan ORDER BY line_no").rows() == [
        (2, "a"),
        (3, "b"),
        (4, None),
    ]


def test_read_only_repositories_can_be_open_at_the_same_time(path: Path) -> None:
    with DBRepository(path, MEMORY_LIMIT):
        pass

    with (
        DBRepository(path, MEMORY_LIMIT, read_only=True) as first,
        DBRepository(path, MEMORY_LIMIT, read_only=True) as second,
    ):
        first.ping()
        second.ping()


def test_writer_reads_and_writes_only_the_allowed_files(path: Path, tmp_path: Path) -> None:
    allowed = write_csv(tmp_path / "core.csv", CORE_HEADER, "a,,,,,,")
    other = write_csv(tmp_path / "other.csv", CORE_HEADER, "b,,,,,,")
    header = CORE_HEADER.split(",")

    with DBRepository(path, MEMORY_LIMIT, allowed_paths=[allowed]) as repo:
        assert repo.load_raw_loans("b1", "core", str(allowed), ",", header, CoreSource.columns) == 1
        with pytest.raises(duckdb.PermissionException):
            repo.load_raw_loans("b1", "core", str(other), ",", header, CoreSource.columns)
        with pytest.raises(duckdb.PermissionException):
            repo.copy_results_to_csv("r1", str(tmp_path / "results.csv"))


def test_unreadable_csv_error_does_not_repeat_the_row(path: Path, tmp_path: Path) -> None:
    csv = write_csv(tmp_path / "core.csv", CORE_HEADER, "LN-1,Jane Doe,SEK,1,1,2027-01-01,ACTIVE,extra")
    header = CORE_HEADER.split(",")

    with (
        DBRepository(path, MEMORY_LIMIT, allowed_paths=[csv]) as repo,
        pytest.raises(ValueError, match="Line: 2") as error,
    ):
        repo.load_raw_loans("b1", "core", str(csv), ",", header, CoreSource.columns)

    assert "Jane Doe" not in str(error.value)
