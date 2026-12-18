import json
from collections import Counter
from pathlib import Path

import polars as pl

CHUNK_ROWS = 1_000_000
BLOCK = 10_000
ONLY_IN_CORE = 1
RENAMED_IN_LEDGER = 2
DUPLICATED_IN_CORE = 3
INVALID_IN_LEDGER = 4
PRINCIPAL_DIFFERS = range(10, 110)
RATE_DIFFERS = range(200, 225)


def _in(column: pl.Expr, values: range) -> pl.Expr:
    return column.is_between(values.start, values.stop - 1)


def _digits(number: pl.Expr, width: int) -> pl.Expr:
    return number.cast(pl.String).str.zfill(width)


def _grouped(number: pl.Expr) -> pl.Expr:
    millions, thousands, units = number // 1_000_000, number // 1_000 % 1_000, number % 1_000
    return (
        pl.when(millions > 0)
        .then(
            pl.concat_str(millions.cast(pl.String), _digits(thousands, 3), _digits(units, 3), separator=" ")
        )
        .when(thousands > 0)
        .then(pl.concat_str(thousands.cast(pl.String), _digits(units, 3), separator=" "))
        .otherwise(units.cast(pl.String))
    )


def _loans(start: int, stop: int) -> pl.DataFrame:
    i = pl.col("i")
    return pl.select(i=pl.int_range(start, stop)).with_columns(
        case=i % BLOCK,
        loan_id=pl.format("LN-{}", _digits(i, 9)),
        currency=pl.when(i % 3 == 0).then(pl.lit("EUR")).otherwise(pl.lit("SEK")),
        cents=i * 7919 % 1_000_000_000 + 100_000,
        rate_bp=i % 900 + 100,
        maturity_date=pl.date(2027, 1, 1) + pl.duration(days=i % 3650),
        status=pl.when(i % 4 == 0).then(pl.lit("CLOSED")).otherwise(pl.lit("ACTIVE")),
    )


def _core(loans: pl.DataFrame) -> pl.DataFrame:
    core = loans.select(
        "loan_id",
        customer_name=pl.lit("Nordic Timber AB"),
        currency="currency",
        principal=pl.concat_str(
            (pl.col("cents") // 100).cast(pl.String), _digits(pl.col("cents") % 100, 2), separator="."
        ),
        interest_rate=pl.concat_str(
            (pl.col("rate_bp") // 100).cast(pl.String), _digits(pl.col("rate_bp") % 100, 2), separator="."
        ),
        maturity_date=pl.col("maturity_date").dt.strftime("%Y-%m-%d"),
        status="status",
    )
    return pl.concat([core, core.filter(loans["case"] == DUPLICATED_IN_CORE)])


def _ledger(loans: pl.DataFrame) -> pl.DataFrame:
    case, i = pl.col("case"), pl.col("i")
    cents = pl.col("cents") + pl.when(_in(case, PRINCIPAL_DIFFERS)).then(100).otherwise(0)
    rate_bp = pl.col("rate_bp") + pl.when(_in(case, RATE_DIFFERS)).then(1).otherwise(0)
    return loans.filter(case != ONLY_IN_CORE).select(
        LoanRef=pl.when(case == RENAMED_IN_LEDGER)
        .then(pl.col("loan_id").str.replace("LN-", "LX-"))
        .when(i % 7 == 0)
        .then(pl.concat_str(pl.lit(" "), pl.col("loan_id").str.to_lowercase(), pl.lit(" ")))
        .otherwise(pl.col("loan_id")),
        Customer=pl.lit("NORDIC TIMBER"),
        Maturity=pl.col("maturity_date").dt.strftime("%d.%m.%Y"),
        Ccy=pl.col("currency").str.to_lowercase(),
        Outstanding=pl.when(case == INVALID_IN_LEDGER)
        .then(pl.lit("n/a"))
        .otherwise(pl.concat_str(_grouped(cents // 100), _digits(cents % 100, 2), separator=","))
        .str.replace_all(
            " ",
            pl.when(i % 3 == 0)
            .then(pl.lit(" "))
            .when(i % 3 == 1)
            .then(pl.lit("\u00a0"))
            .otherwise(pl.lit("\u202f")),
        ),
        Rate=pl.concat_str(pl.lit("0"), _digits(rate_bp, 4), separator=","),
        State=pl.col("status").str.to_titlecase(),
    )


def _expected(loans: pl.DataFrame) -> Counter[str]:
    case = loans["case"]
    mismatched = (
        (case == INVALID_IN_LEDGER)
        | case.is_between(PRINCIPAL_DIFFERS.start, PRINCIPAL_DIFFERS.stop - 1)
        | case.is_between(RATE_DIFFERS.start, RATE_DIFFERS.stop - 1)
    ).sum()
    special = int(case.is_in([ONLY_IN_CORE, RENAMED_IN_LEDGER, DUPLICATED_IN_CORE]).sum())
    return Counter(
        {
            "MATCH": loans.height - special - mismatched,
            "MISMATCH": mismatched,
            "MISSING_IN_LEDGER": int(case.is_in([ONLY_IN_CORE, RENAMED_IN_LEDGER]).sum()),
            "MISSING_IN_CORE": int((case == RENAMED_IN_LEDGER).sum()),
            "DUPLICATE": int((case == DUPLICATED_IN_CORE).sum()),
        }
    )


def generate(rows: int, directory: Path) -> None:
    expected: Counter[str] = Counter()
    with (directory / "core.csv").open("wb") as core, (directory / "ledger.csv").open("wb") as ledger:
        for start in range(0, rows, CHUNK_ROWS):
            loans = _loans(start, min(start + CHUNK_ROWS, rows))
            _core(loans).write_csv(core, include_header=start == 0)
            _ledger(loans).write_csv(ledger, separator=";", include_header=start == 0)
            expected += _expected(loans)
    (directory / "expected.json").write_text(json.dumps(expected))
