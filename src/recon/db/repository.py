import threading
from collections.abc import Collection, Generator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import Any, ClassVar, Self

import duckdb
from sqlglot import exp, select

from recon.domain import COMPARED_FIELDS, INVALID, Status

Params = Mapping[str, object]
Row = tuple[Any, ...]


TRIM_PATTERN = r"^[\s\p{Z}]+|[\s\p{Z}]+$"
SPREADSHEET_FORMULA_PREFIX = r"^[=+\-@\t\r]"
MAX_LOGGED_VALUE_CHARS = 100


class DuckDB:
    dialect: ClassVar[str] = "duckdb"

    def __init__(
        self,
        database: str | Path,
        memory_limit: str,
        read_only: bool = False,
        allowed_paths: Collection[Path] = (),
    ) -> None:
        self._con = duckdb.connect(
            database,
            read_only=read_only,
            config={
                "memory_limit": memory_limit,
                "autoinstall_known_extensions": False,
                "autoload_known_extensions": False,
                "enable_external_access": not read_only,
                "lock_configuration": read_only,
            },
        )
        if not read_only:
            self._con.execute("SET TimeZone = 'UTC'")
            self._con.execute(files("recon.db").joinpath("schema.sql").read_text())
            self._con.execute("SET allowed_paths = $paths", {"paths": [str(path) for path in allowed_paths]})
            self._con.execute("SET enable_external_access = false")
            self._con.execute("SET lock_configuration = true")

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self._con.close()

    @contextmanager
    def transaction(self) -> Generator[None]:
        self._con.begin()
        try:
            yield
        except BaseException:
            self._con.rollback()
            raise
        self._con.commit()

    def run_query(self, sql: str, timeout: float, max_rows: int) -> tuple[list[str], list[Row]]:
        timer = threading.Timer(timeout, self._con.interrupt)
        timer.start()
        try:
            cursor = self._con.execute(sql)
            return [column[0] for column in cursor.description or []], cursor.fetchmany(max_rows)
        except duckdb.InterruptException as e:
            raise ValueError(f"query timed out after {timeout} s") from e
        except duckdb.Error as e:
            raise ValueError(str(e)) from e
        finally:
            timer.cancel()

    def _execute(self, statement: exp.Expression, params: Params) -> None:
        self._con.execute(statement.sql(self.dialect), dict(params))

    def _insert_row(self, table: str, row: Params) -> None:
        placeholders = ", ".join(f":{column}" for column in row)
        self._execute(exp.insert(f"VALUES ({placeholders})", table, columns=list(row)), row)

    def _insert_select(self, table: str, query: exp.Select, params: Params) -> int:
        inserted = self._query(exp.insert(query, table, columns=query.named_selects), params)
        return int(inserted[0][0])

    def _copy_to_csv(self, query: exp.Select, path: str, params: Params) -> None:
        copy = exp.Copy(
            this=query.subquery(),
            kind=False,
            files=[exp.Placeholder(this="path")],
            params=[
                exp.CopyParameter(this=exp.var("HEADER")),
                exp.CopyParameter(this=exp.var("USE_TMP_FILE"), expression=exp.false()),
            ],
        )
        self._execute(copy, {**params, "path": path})

    def _query(self, query: exp.Expression, params: Params | None = None) -> list[Row]:
        return self._con.execute(query.sql(self.dialect), dict(params or {})).fetchall()


class DBRepository(DuckDB):
    def ping(self) -> None:
        self._query(select("1"))

    def validate_query_schema(self, sql: str) -> None:
        try:
            self._con.execute(f"EXPLAIN {sql}")
        except duckdb.Error as e:
            raise ValueError(f"query does not match the database schema: {e}") from e

    def list_table_definitions(self, tables: Collection[str]) -> list[str]:
        query = (
            select("sql")
            .from_("duckdb_tables()")
            .where("LIST_CONTAINS(:tables, table_name)")
            .order_by("table_name")
        )
        return [sql for (sql,) in self._query(query, {"tables": list(tables)})]

    def exists_ingest(self, ingest_id: str) -> bool:
        query = select("1").from_("ingest_file").where("ingest_id = :ingest_id").limit(1)
        return bool(self._query(query, {"ingest_id": ingest_id}))

    def exists_run(self, run_id: str) -> bool:
        query = select("1").from_("recon_run").where("run_id = :run_id").limit(1)
        return bool(self._query(query, {"run_id": run_id}))

    def get_latest_run(self) -> tuple[str, str] | None:
        query = select("run_id", "ingest_id").from_("recon_run").order_by("started_at DESC").limit(1)
        latest = self._query(query)
        return latest[0] if latest else None

    def get_latest_ingest_id(self) -> str | None:
        query = select("ingest_id").from_("ingest_file").order_by("ingested_at DESC").limit(1)
        latest = self._query(query)
        return str(latest[0][0]) if latest else None

    def update_ingested_at(self, ingest_id: str, ingested_at: datetime) -> None:
        statement = exp.update(
            "ingest_file",
            {"ingested_at": exp.Placeholder(this="ingested_at")},
            where="ingest_id = :ingest_id",
        )
        self._execute(statement, {"ingest_id": ingest_id, "ingested_at": ingested_at})

    def insert_ingest_file(
        self, ingest_id: str, source: str, path: str, sha256: str, row_count: int, ingested_at: datetime
    ) -> None:
        row = {
            "ingest_id": ingest_id,
            "source": source,
            "path": path,
            "sha256": sha256,
            "row_count": row_count,
            "ingested_at": ingested_at,
        }
        self._insert_row("ingest_file", row)

    def load_raw_loans(
        self,
        ingest_id: str,
        source: str,
        path: str,
        separator: str,
        header: Sequence[str],
        columns: Mapping[str, str],
    ) -> int:
        csv = "read_csv(:path, delim = :separator, header = true, auto_detect = false, columns = :columns)"
        rows = select(
            ":ingest_id AS ingest_id",
            ":source AS source",
            "ROW_NUMBER() OVER () + 1 AS line_no",
            *[f'"{name}" AS {column}' for name, column in columns.items()],
        ).from_(csv)
        params = {
            "ingest_id": ingest_id,
            "source": source,
            "path": path,
            "separator": separator,
            "columns": dict.fromkeys(header, "VARCHAR"),
        }
        try:
            return self._insert_select("raw_loan", rows, params)
        except duckdb.InvalidInputException as e:
            raise ValueError(str(e).splitlines()[0]) from e

    def delete_run(self, run_id: str) -> None:
        for table in ("recon_result", "loan", "recon_run"):
            self._execute(exp.delete(table, where="run_id = :run_id"), {"run_id": run_id})

    def insert_loans(self, run_id: str, ingest_id: str, source: str, parsed: Mapping[str, str]) -> None:
        trimmed = (
            select(
                "line_no",
                *[
                    f"NULLIF(REGEXP_REPLACE({column}, '{TRIM_PATTERN}', '', 'g'), '') AS {column}"
                    for column in ("loan_id", *COMPARED_FIELDS)
                ],
                dialect=self.dialect,
            )
            .from_("raw_loan")
            .where("ingest_id = :ingest_id AND source = :source")
        )
        typed = select(
            "line_no",
            "UPPER(loan_id) AS loan_id",
            "UPPER(currency) AS currency",
            "principal",
            "interest_rate",
            "maturity_date",
            "UPPER(status) AS status",
            *[f"{expression} AS parsed_{field}" for field, expression in parsed.items()],
            dialect=self.dialect,
        ).from_("trimmed")
        invalid_fields = """
            LIST_CONCAT(
                CASE WHEN loan_id IS NULL THEN ['loan_id'] ELSE [] END,
                CASE WHEN currency IS NOT NULL AND NOT REGEXP_FULL_MATCH(currency, '[A-Z]{3}')
                    THEN ['currency'] ELSE [] END,
                CASE WHEN principal IS NOT NULL AND parsed_principal IS NULL
                    THEN ['principal'] ELSE [] END,
                CASE WHEN interest_rate IS NOT NULL AND parsed_interest_rate IS NULL
                    THEN ['interest_rate'] ELSE [] END,
                CASE WHEN maturity_date IS NOT NULL AND parsed_maturity_date IS NULL
                    THEN ['maturity_date'] ELSE [] END,
                CASE WHEN status IS NOT NULL AND status NOT IN ('ACTIVE', 'CLOSED')
                    THEN ['status'] ELSE [] END
            ) AS invalid_fields
        """
        validated = select(
            "line_no",
            "loan_id",
            "currency",
            "CAST(ROUND(parsed_principal, 2) AS DECIMAL(38, 2)) AS principal",
            "CAST(ROUND(parsed_interest_rate, 4) AS DECIMAL(38, 4)) AS interest_rate",
            "parsed_maturity_date AS maturity_date",
            "status",
            invalid_fields,
        ).from_("typed")
        canonical = ", ".join(f"{field} := {_canonical(field, ':source')}" for field in COMPARED_FIELDS)
        loans = (
            select(
                ":run_id AS run_id",
                ":source AS source",
                "line_no",
                "loan_id",
                *COMPARED_FIELDS,
                "invalid_fields",
                f"SHA256(TO_JSON(STRUCT_PACK({canonical}))) AS fingerprint",
            )
            .with_("trimmed", trimmed)
            .with_("typed", typed)
            .with_("validated", validated)
            .from_("validated")
        )
        self._insert_select("loan", loans, {"run_id": run_id, "ingest_id": ingest_id, "source": source})

    def count_invalid_rows_by_source(self, run_id: str) -> dict[str, tuple[int, int]]:
        query = (
            select("source", "COUNT(*) FILTER (WHERE LEN(invalid_fields) > 0)", "COUNT(*)")
            .from_("loan")
            .where("run_id = :run_id")
            .group_by("source")
        )
        return {source: (invalid, total) for source, invalid, total in self._query(query, {"run_id": run_id})}

    def list_invalid_values(
        self, run_id: str, ingest_id: str, source: str, limit: int
    ) -> list[dict[str, object]]:
        value = f"""
            LEFT(
                CASE invalid.field
                    WHEN 'loan_id' THEN raw.loan_id
                    WHEN 'currency' THEN raw.currency
                    WHEN 'principal' THEN raw.principal
                    WHEN 'interest_rate' THEN raw.interest_rate
                    WHEN 'maturity_date' THEN raw.maturity_date
                    WHEN 'status' THEN raw.status
                END,
                {MAX_LOGGED_VALUE_CHARS}
            ) AS value
        """
        query = (
            select("loan.line_no", "invalid.field", value)
            .from_("loan")
            .join("UNNEST(loan.invalid_fields) AS invalid(field)", join_type="cross")
            .join(
                "raw_loan AS raw",
                on="raw.ingest_id = :ingest_id AND raw.source = loan.source AND raw.line_no = loan.line_no",
            )
            .where("loan.run_id = :run_id AND loan.source = :source")
            .order_by("loan.line_no", "invalid.field")
            .limit(limit)
        )
        params = {"run_id": run_id, "ingest_id": ingest_id, "source": source}
        rows = self._query(query, params)
        return [{"line_no": line_no, "field": field, "value": value} for line_no, field, value in rows]

    def insert_results(self, run_id: str) -> None:
        per_loan = (
            select(
                "loan_id",
                "COUNT(*) FILTER (WHERE source = 'core') AS core_n",
                "COUNT(*) FILTER (WHERE source = 'ledger') AS ledger_n",
                "ANY_VALUE(fingerprint) FILTER (WHERE source = 'core') AS core_fingerprint",
                "ANY_VALUE(fingerprint) FILTER (WHERE source = 'ledger') AS ledger_fingerprint",
            )
            .from_("loan")
            .where("run_id = :run_id AND loan_id IS NOT NULL")
            .group_by("loan_id")
        )
        status = f"""
            CASE
                WHEN core_n > 1 OR ledger_n > 1 THEN '{Status.DUPLICATE}'
                WHEN ledger_n = 0 THEN '{Status.MISSING_IN_LEDGER}'
                WHEN core_n = 0 THEN '{Status.MISSING_IN_CORE}'
                WHEN core_fingerprint = ledger_fingerprint THEN '{Status.MATCH}'
                ELSE '{Status.MISMATCH}'
            END AS status
        """
        reconciled = select(
            "loan_id",
            status,
            "CASE WHEN core_n = 1 THEN core_fingerprint END AS core_fingerprint",
            "CASE WHEN ledger_n = 1 THEN ledger_fingerprint END AS ledger_fingerprint",
        ).from_("per_loan")
        canonical = select(
            "loan_id", *[f"{_canonical(field, 'source')} AS {field}" for field in COMPARED_FIELDS]
        ).from_("loan")
        differing = ", ".join(
            f"CASE WHEN core.{field} IS DISTINCT FROM ledger.{field} THEN ['{field}'] ELSE [] END"
            for field in COMPARED_FIELDS
        )
        mismatched = (
            select("reconciled.loan_id", f"LIST_CONCAT({differing}) AS mismatched_fields")
            .from_("reconciled")
            .join("core", on="core.loan_id = reconciled.loan_id")
            .join("ledger", on="ledger.loan_id = reconciled.loan_id")
            .where(f"reconciled.status = '{Status.MISMATCH}'")
        )
        results = (
            select(
                ":run_id AS run_id",
                "reconciled.loan_id",
                "status",
                "mismatched_fields",
                "core_fingerprint",
                "ledger_fingerprint",
            )
            .with_("per_loan", per_loan)
            .with_("reconciled", reconciled)
            .with_("core", canonical.where("run_id = :run_id AND source = 'core'"))
            .with_("ledger", canonical.where("run_id = :run_id AND source = 'ledger'"))
            .with_("mismatched", mismatched)
            .from_("reconciled")
            .join("mismatched", on="mismatched.loan_id = reconciled.loan_id", join_type="left")
        )
        self._insert_select("recon_result", results, {"run_id": run_id})

    def insert_run(
        self, run_id: str, ingest_id: str, started_at: datetime, finished_at: datetime, version: str
    ) -> None:
        row = {
            "run_id": run_id,
            "ingest_id": ingest_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "version": version,
        }
        self._insert_row("recon_run", row)

    def copy_results_to_csv(self, run_id: str, path: str) -> None:
        loan_id = f"""
            CASE WHEN REGEXP_MATCHES(loan_id, '{SPREADSHEET_FORMULA_PREFIX}') THEN '''' || loan_id
                ELSE loan_id
            END AS loan_id
        """
        results = (
            select(loan_id, "status", "ARRAY_TO_STRING(mismatched_fields, ';') AS mismatched_fields")
            .from_("recon_result")
            .where("run_id = :run_id")
            .order_by("loan_id")
        )
        self._copy_to_csv(results, path, {"run_id": run_id})

    def list_results(self, run_id: str, status: str | None, after: str | None, limit: int) -> list[Row]:
        query = (
            select("loan_id", "status", "mismatched_fields").from_("recon_result").where("run_id = :run_id")
        )
        params: dict[str, object] = {"run_id": run_id}
        if status is not None:
            query = query.where("status = :status")
            params["status"] = status
        if after is not None:
            query = query.where("loan_id > :after")
            params["after"] = after
        return self._query(query.order_by("loan_id").limit(limit), params)

    def count_results_by_status(self, run_id: str) -> dict[Status, int]:
        query = (
            select("status", "COUNT(*)").from_("recon_result").where("run_id = :run_id").group_by("status")
        )
        found: dict[str, int] = dict(self._query(query, {"run_id": run_id}))
        return {status: found.get(status, 0) for status in Status}


def _canonical(field: str, source: str) -> str:
    return f"""
        CASE WHEN LIST_CONTAINS(invalid_fields, '{field}') THEN '{INVALID} in ' || {source}
            ELSE CAST({field} AS TEXT)
        END
    """
