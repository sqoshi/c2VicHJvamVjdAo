import html
import unicodedata
from collections.abc import Callable

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

ALLOWED_TABLES = frozenset({"ingest_file", "raw_loan", "loan", "recon_run", "recon_result"})
MAX_ROWS = 100
MAX_QUESTION_CHARS = 200
MAX_SQL_CHARS = 10_000
VALUE_BUILDING_FUNCTIONS = frozenset(
    {"ARRAY_RESIZE", "BAR", "FORMAT", "GENERATE_SERIES", "LIST_RESIZE", "PAD", "REPEAT"}
)


class UnsafeSQLError(ValueError):
    pass


def validate_question(question: str) -> str:
    visible = "".join(c for c in question if c.isspace() or unicodedata.category(c) not in {"Cc", "Cf"})
    normalized = " ".join(visible.split())
    if not normalized:
        raise UnsafeSQLError("question must not be empty")
    if len(normalized) > MAX_QUESTION_CHARS:
        raise UnsafeSQLError(f"question is too long (max {MAX_QUESTION_CHARS} characters)")
    return html.escape(normalized, quote=False)


def _parse_single_select(sql: str) -> exp.Query:
    if len(sql) > MAX_SQL_CHARS:
        raise UnsafeSQLError(f"SQL is too long (max {MAX_SQL_CHARS} characters)")
    try:
        statements = [statement for statement in sqlglot.parse(sql, read="duckdb") if statement is not None]
    except SqlglotError as e:
        raise UnsafeSQLError(f"not valid SQL: {e}") from e
    if len(statements) != 1:
        raise UnsafeSQLError(f"expected exactly one statement, got {len(statements)}")
    query = statements[0]
    if not isinstance(query, exp.Query):
        raise UnsafeSQLError(f"only SELECT is allowed, got {query.key.upper()}")
    return query


def _allow_known_tables(query: exp.Query) -> exp.Query:
    for table in query.find_all(exp.Table):
        allowed = ALLOWED_TABLES | _visible_ctes(table)
        if not isinstance(table.this, exp.Identifier) or table.db or table.name.lower() not in allowed:
            raise UnsafeSQLError(f"table {table.sql(dialect='duckdb')} is not allowed")
    return query


def _visible_ctes(table: exp.Table) -> set[str]:
    names = set()
    node = table.parent
    while node is not None:
        if isinstance(node, exp.Query) and node.args.get("with_"):
            names |= {cte.alias_or_name.lower() for cte in node.args["with_"].expressions}
        node = node.parent
    return names


def _reject_value_building_functions(query: exp.Query) -> exp.Query:
    for function in query.find_all(exp.Func):
        name = function.name.upper() if isinstance(function, exp.Anonymous) else function.sql_name()
        if name in VALUE_BUILDING_FUNCTIONS:
            raise UnsafeSQLError(f"function {function.sql(dialect='duckdb')} is not allowed")
    return query


def _cap_rows(query: exp.Query) -> exp.Query:
    limit = query.args.get("limit")
    if limit is None:
        return query.limit(MAX_ROWS)
    if not (isinstance(limit.expression, exp.Literal) and limit.expression.is_int):
        raise UnsafeSQLError("LIMIT must be a non-negative integer literal")
    if int(limit.expression.name) > MAX_ROWS:
        limit.set("expression", exp.Literal.number(MAX_ROWS))
    return query


def validate_sql(sql: str, check_schema: Callable[[str], None] | None = None) -> str:
    query = _reject_value_building_functions(_allow_known_tables(_parse_single_select(sql)))
    validated = _cap_rows(query).sql(dialect="duckdb")
    if check_schema is not None:
        check_schema(validated)
    return validated
