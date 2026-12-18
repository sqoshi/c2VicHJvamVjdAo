from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import CORE_HEADER, MEMORY_LIMIT, Silver, build_silver, csv_of, read_db, write_csv

from recon.db.repository import DBRepository
from recon.pipeline.sources import ContractError, CoreSource, LedgerSource


# --- TASK.md: 3. Input specification, 4. Business rules -------------------------------------------
@pytest.mark.parametrize(
    ("row", "field", "expected"),
    [
        ("LN-1,A,SEK,125000.124,3.25,2027-04-03,ACTIVE", "principal", Decimal("125000.12")),
        ("LN-1,A,SEK,-0.005,3.25,2027-04-03,ACTIVE", "principal", Decimal("-0.01")),
        ("LN-1,A,SEK,1,3.87505,2027-04-03,ACTIVE", "interest_rate", Decimal("3.8751")),
        ("LN-1,A,SEK,1,3.25,2027-04-03,ACTIVE", "maturity_date", date(2027, 4, 3)),
        (" ln-1 ,A,SEK,1,3.25,2027-04-03,ACTIVE", "loan_id", "LN-1"),
        ("\u00a0ln-1\t,A,SEK,1,3.25,2027-04-03,\u202factive", "status", "ACTIVE"),
        ("LN-1,A, sek ,1,3.25,2027-04-03,active", "currency", "SEK"),
        ("LN-1,A,SEK,1,3.87504,2027-04-03,ACTIVE", "interest_rate", Decimal("3.8750")),
        ("LN-1,A,SEK,0.005,3.25,2027-04-03,ACTIVE", "principal", Decimal("0.01")),
        ("LN-1,A,SEK,2.675,3.25,2027-04-03,ACTIVE", "principal", Decimal("2.68")),
        ("LN-1,A,SEK,\u00a0125.5\t,3.25,2027-04-03,ACTIVE", "principal", Decimal("125.50")),
    ],
)
def test_core_normalization(core: Silver, row: str, field: str, expected: object) -> None:
    assert core(row)[field][0] == expected


@pytest.mark.parametrize(
    ("row", "field", "expected"),
    [
        ("LN-1;A;03.04.2027;SEK;1 500 000,005;0,0325;Active", "principal", Decimal("1500000.01")),
        ("LN-1;A;03.04.2027;SEK;12\u00a0500\u00a0000,00;0,0325;Active", "principal", Decimal("12500000.00")),
        ("LN-1;A;03.04.2027;SEK;12\u202f500,00;0,0325;Active", "principal", Decimal("12500.00")),
        ("LN-1;A;03.04.2027;SEK;1,00;0,03875;Active", "interest_rate", Decimal("3.8750")),
        ("LN-1;A;03.04.2027;SEK;1,00;0,0387505;Active", "interest_rate", Decimal("3.8751")),
        ("LN-1;A;03.04.2027;SEK;-1 000,005;0,0325;Active", "principal", Decimal("-1000.01")),
        ("LN-1;A;31.12.2028;SEK;1,00;0,0325;Active", "maturity_date", date(2028, 12, 31)),
    ],
)
def test_ledger_normalization(ledger: Silver, row: str, field: str, expected: object) -> None:
    assert ledger(row)[field][0] == expected


def test_blank_values_are_missing_not_invalid(core: Silver) -> None:
    loan = core("LN-1,A,SEK, ,\u00a0,\t,ACTIVE")

    assert loan.select("principal", "interest_rate", "maturity_date", "invalid_fields").row(0) == (
        None,
        None,
        None,
        [],
    )


def test_raw_rows_keep_values_as_received(tmp_path: Path, ledger: Silver) -> None:
    ledger(" ln-1 ;Acme;03.04.2027;sek;1 500,00;0,0325;Active")

    raw = read_db(tmp_path / "ledger.duckdb", "SELECT * EXCLUDE (ingest_id, source) FROM raw_loan")
    assert raw.row(0) == (2, " ln-1 ", "Acme", "sek", "1 500,00", "0,0325", "03.04.2027", "Active")


# --- beyond TASK.md -------------------------------------------------------------------------------
def test_utf8_bom_is_ignored(tmp_path: Path) -> None:
    path = write_csv(tmp_path / "core.csv", "\ufeff" + CORE_HEADER, "LN-1,A,SEK,1,1,2027-01-01,ACTIVE")

    header = CoreSource.check_header(path)
    with DBRepository(tmp_path / "recon.duckdb", MEMORY_LIMIT, allowed_paths=[path]) as repo:
        repo.load_raw_loans("b1", "core", str(path), CoreSource.separator, header, CoreSource.columns)
    assert read_db(tmp_path / "recon.duckdb", "SELECT loan_id FROM raw_loan").rows() == [("LN-1",)]


def test_invalid_values_are_flagged_not_treated_as_missing(tmp_path: Path) -> None:
    database = tmp_path / "recon.duckdb"
    with DBRepository(database, MEMORY_LIMIT, allowed_paths=[csv_of(LedgerSource, tmp_path)]) as repo:
        build_silver(
            repo,
            tmp_path,
            LedgerSource,
            [
                "LN-1;A;31.02.2027;SEK;1.500.000,00;abc;Active",
                " ;A;01.01.2027;SEK;1,00;0,01;Active",
                f"LN-2;A;01.01.2027;SEK;1,00;0,01;{'X' * 1000}",
            ],
        )
        invalid = repo.list_invalid_values("r1", "i1", "ledger", limit=10)

    assert invalid == [
        {"line_no": 2, "field": "interest_rate", "value": "abc"},
        {"line_no": 2, "field": "maturity_date", "value": "31.02.2027"},
        {"line_no": 2, "field": "principal", "value": "1.500.000,00"},
        {"line_no": 3, "field": "loan_id", "value": " "},
        {"line_no": 4, "field": "status", "value": "X" * 100},
    ]
    assert read_db(database, "SELECT invalid_fields FROM loan ORDER BY line_no").rows() == [
        (["principal", "interest_rate", "maturity_date"],),
        (["loan_id"],),
        (["status"],),
    ]


def test_unknown_currency_and_status_are_invalid(core: Silver) -> None:
    loan = core("LN-1,A,SEKK,1,1,2027-01-01,PENDING")

    assert loan.select("currency", "status", "invalid_fields").row(0) == (
        "SEKK",
        "PENDING",
        ["currency", "status"],
    )


def test_columns_in_another_order_are_mapped_by_name(core: Silver, tmp_path: Path) -> None:
    path = write_csv(
        tmp_path / "core.csv",
        "status,maturity_date,interest_rate,principal,currency,customer_name,loan_id",
        "ACTIVE,2027-04-03,3.25,10.00,SEK,A,LN-1",
    )
    database = tmp_path / "recon.duckdb"
    header = CoreSource.check_header(path)
    with DBRepository(database, MEMORY_LIMIT, allowed_paths=[path]) as repo:
        repo.load_raw_loans("b1", "core", str(path), CoreSource.separator, header, CoreSource.columns)

    raw = read_db(
        database, "SELECT loan_id, currency, principal, interest_rate, maturity_date, status FROM raw_loan"
    )
    assert raw.row(0) == ("LN-1", "SEK", "10.00", "3.25", "2027-04-03", "ACTIVE")


def test_windows_line_endings_are_not_part_of_the_values(tmp_path: Path) -> None:
    path = tmp_path / "ledger.csv"
    path.write_bytes(
        b"LoanRef;Customer;Maturity;Ccy;Outstanding;Rate;State\r\nLN-1;A;03.04.2027;SEK;1,00;0,01;Active\r\n"
    )
    database = tmp_path / "recon.duckdb"
    header = LedgerSource.check_header(path)
    with DBRepository(database, MEMORY_LIMIT, allowed_paths=[path]) as repo:
        repo.load_raw_loans("b1", "ledger", str(path), LedgerSource.separator, header, LedgerSource.columns)

    assert read_db(database, "SELECT loan_id, status FROM raw_loan").rows() == [("LN-1", "Active")]


def test_ledger_file_given_as_core_is_rejected(tmp_path: Path) -> None:
    path = write_csv(
        tmp_path / "ledger.csv",
        "LoanRef;Customer;Maturity;Ccy;Outstanding;Rate;State",
        "LN-1;A;03.04.2027;SEK;1,00;0,01;Active",
    )

    with pytest.raises(ContractError, match="expected columns"):
        CoreSource.check_header(path)
