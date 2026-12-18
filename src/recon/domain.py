from dataclasses import dataclass
from enum import StrEnum

COMPARED_FIELDS = ("currency", "principal", "interest_rate", "maturity_date", "status")
INVALID = "INVALID"


class Status(StrEnum):
    MATCH = "MATCH"
    MISMATCH = "MISMATCH"
    MISSING_IN_LEDGER = "MISSING_IN_LEDGER"
    MISSING_IN_CORE = "MISSING_IN_CORE"
    DUPLICATE = "DUPLICATE"


@dataclass(frozen=True)
class RunResult:
    run_id: str
    ingest_id: str
    counts: dict[Status, int]
