import hashlib

from conftest import Gold, Silver

CORE_ROW = "LN-1,Acme AB,SEK,1500000.00,3.25,2027-04-03,ACTIVE"
LEDGER_ROW = "LN-1;ACME;03.04.2027;SEK;1 500 000,00;0,0325;Active"


def statuses(gold: Gold, core_rows: list[str], ledger_rows: list[str]) -> list[tuple[object, ...]]:
    return gold(core_rows, ledger_rows).select("loan_id", "status", "mismatched_fields").rows()


# --- TASK.md: 4. Business rules -------------------------------------------------------------------
def test_keys_match_across_sources_ignoring_case_and_whitespace(gold: Gold) -> None:
    result = statuses(gold, [CORE_ROW.replace("LN-1", "ln-1")], [LEDGER_ROW.replace("LN-1", "\u00a0Ln-1\t")])

    assert result == [("LN-1", "MATCH", None)]


def test_customer_name_is_not_compared(gold: Gold) -> None:
    result = statuses(gold, [CORE_ROW], [LEDGER_ROW.replace("ACME", "Completely Different Name")])

    assert result == [("LN-1", "MATCH", None)]


def test_same_values_in_both_formats_match(gold: Gold) -> None:
    assert statuses(gold, [CORE_ROW], [LEDGER_ROW]) == [("LN-1", "MATCH", None)]


def test_two_missing_values_are_equal(gold: Gold) -> None:
    result = statuses(gold, ["LN-1,A,SEK,1,,2027-04-03,ACTIVE"], ["LN-1;A;03.04.2027;SEK;1,00;;Active"])

    assert result == [("LN-1", "MATCH", None)]


def test_missing_vs_present_is_a_difference(gold: Gold) -> None:
    result = statuses(gold, [CORE_ROW], ["LN-1;A;03.04.2027;SEK;1 500 000,00;;Active"])

    assert result == [("LN-1", "MISMATCH", ["interest_rate"])]


def test_fingerprint_is_sha256_of_canonical_json(core: Silver) -> None:
    canonical = (
        '{"currency":"SEK","principal":"1500000.00","interest_rate":null,'
        '"maturity_date":"2027-04-03","status":"ACTIVE"}'
    )

    actual = core("LN-1,A,SEK,1500000,,2027-04-03,ACTIVE")["fingerprint"][0]

    assert actual == hashlib.sha256(canonical.encode()).hexdigest()


def test_mismatched_fields_are_listed_in_canonical_order(gold: Gold) -> None:
    result = statuses(gold, [CORE_ROW], ["LN-1;A;04.04.2027;EUR;1 500 000,01;0,0325;Closed"])

    assert result == [("LN-1", "MISMATCH", ["currency", "principal", "maturity_date", "status"])]


def test_loans_present_in_one_source_only(gold: Gold) -> None:
    result = statuses(gold, [CORE_ROW], [LEDGER_ROW.replace("LN-1", "LN-2")])

    assert result == [("LN-1", "MISSING_IN_LEDGER", None), ("LN-2", "MISSING_IN_CORE", None)]


def test_duplicate_key_after_normalization_is_reported_and_not_compared(gold: Gold) -> None:
    results = gold([CORE_ROW], [LEDGER_ROW, LEDGER_ROW.replace("LN-1", " ln-1 ")])

    assert results.select("loan_id", "status", "mismatched_fields").rows() == [("LN-1", "DUPLICATE", None)]
    assert results["core_fingerprint"][0] is not None
    assert results["ledger_fingerprint"][0] is None


def test_duplicate_in_core_is_not_compared_with_the_ledger(gold: Gold) -> None:
    assert statuses(gold, [CORE_ROW, CORE_ROW.replace("SEK", "EUR")], [LEDGER_ROW]) == [
        ("LN-1", "DUPLICATE", None)
    ]


# --- beyond TASK.md -------------------------------------------------------------------------------
def test_invalid_ledger_value_is_a_mismatch_even_against_a_missing_core_value(gold: Gold) -> None:
    result = statuses(gold, ["LN-1,A,SEK,1,,2027-04-03,ACTIVE"], ["LN-1;A;03.04.2027;SEK;1,00;abc;Active"])

    assert result == [("LN-1", "MISMATCH", ["interest_rate"])]


def test_invalid_values_in_both_sources_are_a_mismatch(gold: Gold) -> None:
    result = statuses(gold, ["LN-1,A,SEK,abc,1,2027-01-01,ACTIVE"], ["LN-1;A;01.01.2027;SEK;abc;0,01;Active"])

    assert result == [("LN-1", "MISMATCH", ["principal"])]


def test_duplicate_wins_over_missing(gold: Gold) -> None:
    assert statuses(gold, [CORE_ROW, CORE_ROW], []) == [("LN-1", "DUPLICATE", None)]


def test_duplicate_in_both_sources_is_one_result(gold: Gold) -> None:
    assert statuses(gold, [CORE_ROW, CORE_ROW], [LEDGER_ROW, LEDGER_ROW]) == [("LN-1", "DUPLICATE", None)]
