import csv
from collections.abc import Mapping
from pathlib import Path
from typing import ClassVar, Literal

RAW_COLUMNS = (
    "loan_id",
    "customer_name",
    "currency",
    "principal",
    "interest_rate",
    "maturity_date",
    "status",
)


class ContractError(Exception):
    def __init__(self, message: str, violations: list[dict[str, object]] | None = None) -> None:
        super().__init__(message)
        self.violations = violations


class Source:
    name: ClassVar[Literal["core", "ledger"]]
    separator: ClassVar[str]
    columns: ClassVar[Mapping[str, str]]
    parsed: ClassVar[Mapping[str, str]]

    @classmethod
    def check_header(cls, path: Path) -> list[str]:
        try:
            with path.open(encoding="utf-8-sig", newline="") as file:
                header = next(csv.reader(file, delimiter=cls.separator), [])
        except UnicodeDecodeError as e:
            raise ContractError(f"{path}: unreadable CSV: {e}") from e
        if sorted(header) != sorted(cls.columns):
            raise ContractError(f"{path}: expected columns {sorted(cls.columns)}, got {sorted(header)}")
        return header


class CoreSource(Source):
    name = "core"
    separator = ","
    columns: ClassVar[Mapping[str, str]] = {column: column for column in RAW_COLUMNS}
    parsed: ClassVar[Mapping[str, str]] = {
        "principal": "TRY_CAST(principal AS DECIMAL(38, 18))",
        "interest_rate": "TRY_CAST(interest_rate AS DECIMAL(38, 18))",
        "maturity_date": "CAST(TRY_STRPTIME(maturity_date, '%Y-%m-%d') AS DATE)",
    }


class LedgerSource(Source):
    name = "ledger"
    separator = ";"
    columns: ClassVar[Mapping[str, str]] = {
        "LoanRef": "loan_id",
        "Customer": "customer_name",
        "Maturity": "maturity_date",
        "Ccy": "currency",
        "Outstanding": "principal",
        "Rate": "interest_rate",
        "State": "status",
    }
    parsed: ClassVar[Mapping[str, str]] = {
        "principal": r"""
            TRY_CAST(
                REPLACE(REGEXP_REPLACE(principal, '[\s\p{Z}]', '', 'g'), ',', '.')
                AS DECIMAL(38, 18)
            )
        """,
        "interest_rate": r"""
            TRY_CAST(
                REPLACE(REGEXP_REPLACE(interest_rate, '[\s\p{Z}]', '', 'g'), ',', '.')
                AS DECIMAL(38, 18)
            ) * 100
        """,
        "maturity_date": "CAST(TRY_STRPTIME(maturity_date, '%d.%m.%Y') AS DATE)",
    }
