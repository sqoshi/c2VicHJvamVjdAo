from pathlib import Path
from typing import Any

import pytest
from conftest import CORE_HEADER, DATA, LEDGER_HEADER, read_db, write_csv
from typer.testing import CliRunner

from recon.cli import app
from recon.db.repository import DBRepository

CORE_CSV = str(DATA / "core_loans.csv")
LEDGER_CSV = str(DATA / "ledger_loans.csv")
EXPECTED_RESULTS = """\
loan_id,status,mismatched_fields
LN-0001,MATCH,
LN-0002,MATCH,
LN-0003,MATCH,
LN-0004,MATCH,
LN-0005,MATCH,
LN-0006,MATCH,
LN-0007,DUPLICATE,
LN-0008,MISSING_IN_LEDGER,
LN-0009,MISMATCH,principal
LN-0010,MATCH,
LN-0011,MISMATCH,status
LN-0012,MATCH,
LN-0013,MISSING_IN_CORE,
LN-0014,MISMATCH,interest_rate;maturity_date
"""


@pytest.fixture
def recon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    monkeypatch.setenv("RECON_DATABASE", str(tmp_path / "recon.duckdb"))
    return CliRunner()


def query(tmp_path: Path, sql: str) -> list[tuple[object, ...]]:
    return read_db(tmp_path / "recon.duckdb", sql).rows()


# --- TASK.md: R1 Reconciliation, O3 Ask the data --------------------------------------------------
def test_ingest_and_run_reconcile_the_sample_data(recon: CliRunner, tmp_path: Path) -> None:
    out = tmp_path / "results.csv"

    ingest = recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", LEDGER_CSV])
    run = recon.invoke(app, ["run", "--out", str(out)])

    assert (ingest.exit_code, run.exit_code) == (0, 0)
    assert out.read_text() == EXPECTED_RESULTS
    assert "MATCH                  8" in run.stdout
    assert "TOTAL                 14" in run.stdout
    assert query(tmp_path, "SELECT count(*) FROM loan") == [(27,)]
    assert query(tmp_path, "SELECT count(*) FROM recon_result") == [(14,)]
    assert query(
        tmp_path, "SELECT loan_id, mismatched_fields FROM recon_result WHERE status = 'MISMATCH' ORDER BY ALL"
    ) == [
        ("LN-0009", ["principal"]),
        ("LN-0011", ["status"]),
        ("LN-0014", ["interest_rate", "maturity_date"]),
    ]


def test_ask_answers_with_guarded_sql_and_refuses_writes(recon: CliRunner, tmp_path: Path) -> None:
    recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", LEDGER_CSV])
    recon.invoke(app, ["run", "--out", str(tmp_path / "results.csv")])

    answer = recon.invoke(app, ["ask", "Which EUR loans are mismatched?"])
    refused = recon.invoke(app, ["ask", "Delete the mismatched loans"])

    assert (answer.exit_code, refused.exit_code) == (0, 1)
    assert "LIMIT 100" in answer.stdout
    assert "LN-0014" in answer.stdout


# --- beyond TASK.md -------------------------------------------------------------------------------
def test_ingesting_the_same_files_twice_stores_them_once(recon: CliRunner, tmp_path: Path) -> None:
    first = recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", LEDGER_CSV])
    second = recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", LEDGER_CSV])

    assert first.stdout == second.stdout
    assert query(tmp_path, "SELECT count(DISTINCT ingest_id) FROM ingest_file") == [(1,)]
    assert query(tmp_path, "SELECT count(*) FROM raw_loan") == [(27,)]


def crash(*args: object) -> None:
    raise RuntimeError("crash")


def test_crashed_ingest_leaves_nothing_and_can_be_retried(
    recon: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(DBRepository, "insert_ingest_file", crash)
        crashed = recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", LEDGER_CSV])
    assert query(tmp_path, "SELECT count(*) FROM ingest_file") == [(0,)]

    retried = recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", LEDGER_CSV])

    assert (crashed.exit_code, retried.exit_code) == (1, 0)
    assert query(tmp_path, "SELECT count(*) FROM raw_loan") == [(27,)]


def test_crashed_run_leaves_nothing_and_can_be_retried(
    recon: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = str(tmp_path / "results.csv")
    recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", LEDGER_CSV])
    with monkeypatch.context() as patch:
        patch.setattr(DBRepository, "insert_run", crash)
        crashed = recon.invoke(app, ["run", "--out", out])
    assert query(tmp_path, "SELECT count(*) FROM recon_result") == [(0,)]

    retried = recon.invoke(app, ["run", "--out", out])

    assert (crashed.exit_code, retried.exit_code) == (1, 0)
    for table in ("loan", "recon_result"):
        orphans = f"SELECT count(*) FROM {table} WHERE run_id NOT IN (SELECT run_id FROM recon_run)"
        assert query(tmp_path, orphans) == [(0,)]


def test_crashed_rerun_keeps_the_previous_results(
    recon: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = str(tmp_path / "results.csv")
    recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", LEDGER_CSV])
    recon.invoke(app, ["run", "--out", out])
    with monkeypatch.context() as patch:
        patch.setattr(DBRepository, "insert_run", crash)
        crashed = recon.invoke(app, ["run", "--out", out])

    assert crashed.exit_code == 1
    assert query(tmp_path, "SELECT count(*) FROM recon_run") == [(1,)]
    assert query(tmp_path, "SELECT count(*) FROM recon_result") == [(14,)]


def test_file_changed_while_it_was_loaded_is_rejected(
    recon: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core = write_csv(tmp_path / "core.csv", CORE_HEADER, "LN-1,A,SEK,1,1,2027-01-01,ACTIVE")
    load = DBRepository.load_raw_loans

    def load_then_append(repo: DBRepository, *args: Any) -> int:
        rows = load(repo, *args)
        with core.open("a") as file:
            file.write("\nLN-2,A,SEK,1,1,2027-01-01,ACTIVE")
        return rows

    monkeypatch.setattr(DBRepository, "load_raw_loans", load_then_append)
    result = recon.invoke(app, ["ingest", "--core", str(core), "--ledger", LEDGER_CSV])

    assert result.exit_code == 3
    assert query(tmp_path, "SELECT count(*) FROM raw_loan") == [(0,)]


@pytest.mark.parametrize(
    "row",
    ["LN-1;A;01.01.2027;SEK;1,00;0,01", "LN-1;A;01.01.2027;SEK;1,00;0,01;Active;extra"],
)
def test_row_with_wrong_number_of_fields_is_rejected_at_ingest(
    recon: CliRunner, tmp_path: Path, row: str
) -> None:
    ledger = write_csv(tmp_path / "ledger.csv", LEDGER_HEADER, "LN-0;A;01.01.2027;SEK;1,00;0,01;Active", row)

    result = recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", str(ledger)])

    assert result.exit_code == 3
    assert query(tmp_path, "SELECT count(*) FROM raw_loan") == [(0,)]


def test_file_that_is_not_utf8_is_rejected_at_ingest(recon: CliRunner, tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.csv"
    ledger.write_bytes(
        f"{LEDGER_HEADER}\nLN-1;Malm\xf6 AB;01.01.2027;SEK;1,00;0,01;Active\n".encode("latin-1")
    )

    result = recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", str(ledger)])

    assert result.exit_code == 3
    assert query(tmp_path, "SELECT count(*) FROM raw_loan") == [(0,)]


def test_ledger_row_without_a_key_is_reported_and_left_out(recon: CliRunner, tmp_path: Path) -> None:
    core = write_csv(tmp_path / "core.csv", CORE_HEADER, "LN-1,A,SEK,1,1,2027-01-01,ACTIVE")
    ledger = write_csv(
        tmp_path / "ledger.csv",
        LEDGER_HEADER,
        "LN-1;A;01.01.2027;SEK;1,00;0,01;Active",
        " ;B;01.01.2027;SEK;2,00;0,01;Active",
    )
    out = tmp_path / "results.csv"

    recon.invoke(app, ["ingest", "--core", str(core), "--ledger", str(ledger)])
    run = recon.invoke(app, ["run", "--out", str(out)])

    assert run.exit_code == 0
    assert out.read_text().splitlines()[1:] == ["LN-1,MATCH,"]
    assert query(tmp_path, "SELECT source, line_no, invalid_fields FROM loan WHERE loan_id IS NULL") == [
        ("ledger", 3, ["loan_id"])
    ]


def test_rerun_of_the_same_ingest_replaces_its_results(recon: CliRunner, tmp_path: Path) -> None:
    recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", LEDGER_CSV])
    first = recon.invoke(app, ["run", "--out", str(tmp_path / "first.csv")])
    second = recon.invoke(app, ["run", "--out", str(tmp_path / "second.csv")])

    assert first.stdout == second.stdout
    assert (tmp_path / "first.csv").read_text() == (tmp_path / "second.csv").read_text()
    assert query(tmp_path, "SELECT count(*) FROM recon_run") == [(1,)]
    assert query(tmp_path, "SELECT count(*), count(DISTINCT run_id) FROM recon_result") == [(14, 1)]
    assert query(tmp_path, "SELECT count(*) FROM loan") == [(27,)]


def test_new_version_reconciles_next_to_the_old_one(
    recon: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = str(tmp_path / "results.csv")
    recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", LEDGER_CSV])
    recon.invoke(app, ["run", "--out", out])
    monkeypatch.setattr("recon.pipeline.service.__version__", "99.0")
    recon.invoke(app, ["run", "--out", out])

    assert query(tmp_path, "SELECT count(*) FROM recon_run WHERE version = '99.0'") == [(1,)]
    assert query(tmp_path, "SELECT count(DISTINCT run_id), count(*) FROM recon_result") == [(2, 28)]


def test_file_without_rows_is_rejected_at_ingest(recon: CliRunner, tmp_path: Path) -> None:
    ledger = write_csv(tmp_path / "ledger.csv", LEDGER_HEADER)

    result = recon.invoke(app, ["ingest", "--core", CORE_CSV, "--ledger", str(ledger)])

    assert result.exit_code == 3
    assert query(tmp_path, "SELECT count(*) FROM raw_loan") == [(0,)]


def test_invalid_core_value_rejects_the_run(recon: CliRunner, tmp_path: Path) -> None:
    core = write_csv(tmp_path / "core.csv", CORE_HEADER, "LN-1,A,SEK,abc,1,2027-01-01,ACTIVE")
    out = tmp_path / "results.csv"

    ingest = recon.invoke(app, ["ingest", "--core", str(core), "--ledger", LEDGER_CSV])
    run = recon.invoke(app, ["run", "--out", str(out)])

    assert (ingest.exit_code, run.exit_code) == (0, 3)
    assert query(tmp_path, "SELECT count(*) FROM raw_loan WHERE source = 'core'") == [(1,)]
    for table in ("loan", "recon_run", "recon_result"):
        assert query(tmp_path, f"SELECT count(*) FROM {table}") == [(0,)]
    assert not out.exists()


def test_invalid_core_values_within_the_allowed_share_are_mismatches(
    recon: CliRunner, tmp_path: Path
) -> None:
    core = write_csv(
        tmp_path / "core.csv",
        CORE_HEADER,
        "LN-1,A,SEK,abc,1,2027-01-01,ACTIVE",
        "LN-2,A,SEK,1,1,2027-01-01,ACTIVE",
    )
    ledger = write_csv(
        tmp_path / "ledger.csv",
        LEDGER_HEADER,
        "LN-1;A;01.01.2027;SEK;1,00;0,01;Active",
        "LN-2;A;01.01.2027;SEK;1,00;0,01;Active",
    )
    out = tmp_path / "results.csv"
    recon.invoke(app, ["ingest", "--core", str(core), "--ledger", str(ledger)])

    rejected = recon.invoke(app, ["run", "--max-invalid-share", "0.4", "--out", str(out)])
    accepted = recon.invoke(app, ["run", "--max-invalid-share", "0.5", "--out", str(out)])

    assert (rejected.exit_code, accepted.exit_code) == (3, 0)
    assert out.read_text().splitlines()[1:] == ["LN-1,MISMATCH,principal", "LN-2,MATCH,"]


def test_invalid_ledger_value_is_reported_as_a_mismatch(recon: CliRunner, tmp_path: Path) -> None:
    core = write_csv(tmp_path / "core.csv", CORE_HEADER, "LN-1,A,SEK,1,1,2027-01-01,ACTIVE")
    ledger = write_csv(tmp_path / "ledger.csv", LEDGER_HEADER, "LN-1;A;01.01.2027;SEK;abc;0,01;Active")
    out = tmp_path / "results.csv"

    recon.invoke(app, ["ingest", "--core", str(core), "--ledger", str(ledger)])
    run = recon.invoke(app, ["run", "--out", str(out)])

    assert run.exit_code == 0
    assert out.read_text().splitlines()[1] == "LN-1,MISMATCH,principal"
    assert query(tmp_path, "SELECT source, invalid_fields FROM loan WHERE len(invalid_fields) > 0") == [
        ("ledger", ["principal"])
    ]


def test_run_without_an_ingest_is_a_usage_error(recon: CliRunner, tmp_path: Path) -> None:
    out = str(tmp_path / "results.csv")

    assert recon.invoke(app, ["run", "--out", out]).exit_code == 2
    assert recon.invoke(app, ["run", "--ingest-id", "nope", "--out", out]).exit_code == 2


@pytest.mark.parametrize(
    ("loan_id", "written"),
    [
        ('"=HYPERLINK(""x"")"', '"\'=HYPERLINK(""X"")"'),
        ("+1+1", "'+1+1"),
        ("-1+1", "'-1+1"),
        ("@SUM(A1)", "'@SUM(A1)"),
        ("LN-=1", "LN-=1"),
    ],
)
def test_results_csv_neutralises_spreadsheet_formulas(
    recon: CliRunner, tmp_path: Path, loan_id: str, written: str
) -> None:
    core = write_csv(tmp_path / "core.csv", CORE_HEADER, f"{loan_id},A,SEK,1,1,2027-01-01,ACTIVE")
    out = tmp_path / "results.csv"

    recon.invoke(app, ["ingest", "--core", str(core), "--ledger", LEDGER_CSV])
    recon.invoke(app, ["run", "--out", str(out)])

    assert f"\n{written},MISSING_IN_LEDGER," in out.read_text()
