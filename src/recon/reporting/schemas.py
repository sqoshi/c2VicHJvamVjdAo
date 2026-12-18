from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from recon.domain import Status


class RunSummary(BaseModel):
    run_id: UUID
    ingest_id: str
    counts: dict[Status, int]


class LoanResult(BaseModel):
    loan_id: str
    status: Status
    mismatched_fields: list[str]


class ListRunResultsQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Status | SkipJsonSchema[None] = None
    page_size: int = Field(default=100, ge=1, le=1000)
    page_token: str | SkipJsonSchema[None] = Field(
        default=None, description="`next_page_token` of the previous page."
    )


class ListRunResultsResponse(BaseModel):
    results: list[LoanResult]
    next_page_token: str | None
    total_size: int
