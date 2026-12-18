import logging
import secrets
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import lru_cache
from http import HTTPStatus
from pathlib import Path
from typing import Annotated
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from prometheus_fastapi_instrumentator import Instrumentator
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from recon import __version__
from recon.logs import configure_logging
from recon.reporting.schemas import ListRunResultsQuery, ListRunResultsResponse, LoanResult, RunSummary
from recon.reporting.service import ReportingService

log = structlog.stdlib.get_logger(__name__)


class APISettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RECON_", frozen=True)

    database: Path = Path("recon.duckdb")
    memory_limit: str = "1GB"
    auth: bool = False
    auth_username: str = "admin"
    auth_password: SecretStr = SecretStr("admin")


@lru_cache
def get_settings() -> APISettings:
    return APISettings()


def get_service(settings: Annotated[APISettings, Depends(get_settings)]) -> ReportingService:
    return ReportingService(settings.database, settings.memory_limit)


def check_credentials(
    settings: Annotated[APISettings, Depends(get_settings)],
    credentials: Annotated[HTTPBasicCredentials | None, Depends(HTTPBasic(auto_error=False))],
) -> None:
    if not settings.auth:
        return
    if credentials is None:
        raise HTTPException(
            HTTPStatus.UNAUTHORIZED, "missing credentials", headers={"WWW-Authenticate": "Basic"}
        )
    is_correct_username = secrets.compare_digest(
        credentials.username.encode(), settings.auth_username.encode()
    )
    is_correct_password = secrets.compare_digest(
        credentials.password.encode(), settings.auth_password.get_secret_value().encode()
    )
    if not (is_correct_username and is_correct_password):
        raise HTTPException(
            HTTPStatus.UNAUTHORIZED, "invalid credentials", headers={"WWW-Authenticate": "Basic"}
        )


router = APIRouter(
    prefix="/runs",
    tags=["runs"],
    dependencies=[Depends(check_credentials)],
    responses={
        HTTPStatus.UNAUTHORIZED: {"description": "Unauthorized"},
        HTTPStatus.NOT_FOUND: {"description": "Not Found"},
        HTTPStatus.INTERNAL_SERVER_ERROR: {"description": "Internal Server Error"},
    },
)


@router.get("/latest/summary")
def get_latest_run_summary(service: Annotated[ReportingService, Depends(get_service)]) -> RunSummary:
    """Count of results per status for the most recent run."""
    summary = service.get_latest_run_summary()
    if summary is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, "no run yet; run `recon run` first")
    return RunSummary.model_validate(summary, from_attributes=True)


@router.get("/{run_id}/results")
def list_run_results(
    run_id: UUID,
    query: Annotated[ListRunResultsQuery, Query()],
    service: Annotated[ReportingService, Depends(get_service)],
) -> ListRunResultsResponse:
    """Results of a run sorted by `loan_id`, one page at a time."""
    page = service.list_run_results(str(run_id), query.status, query.page_token, query.page_size + 1)
    if page is None:
        raise HTTPException(HTTPStatus.NOT_FOUND, f"run {run_id} not found")
    rows, total_size = page

    results = [
        LoanResult(loan_id=loan_id, status=status, mismatched_fields=fields or [])
        for loan_id, status, fields in rows[: query.page_size]
    ]
    return ListRunResultsResponse(
        results=results,
        next_page_token=results[-1].loan_id if len(rows) > query.page_size else None,
        total_size=total_size,
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    settings = get_settings()
    get_service(settings).ping()
    log.info("starting recon api", version=__version__, settings=settings.model_dump(mode="json"))
    yield


configure_logging(logging.INFO)
logging.getLogger("uvicorn").handlers.clear()
logging.getLogger("uvicorn").propagate = True
logging.getLogger("uvicorn.access").disabled = True

app = FastAPI(
    title="recon",
    summary="Loan reconciliation results between the Core Loan System and the General Ledger.",
    description=(
        "Read-only view of the reconciliation runs written by `recon run`. Results are sorted by `loan_id` "
        "and paged: pass `next_page_token` of a page as `page_token` to get the next one."
    ),
    version=__version__,
    openapi_tags=[{"name": "runs", "description": "Reconciliation runs and their per-loan results."}],
    lifespan=lifespan,
    generate_unique_id_function=lambda route: route.name,
)
app.include_router(router)


@app.get("/health", include_in_schema=False)
def check_health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


@app.exception_handler(Exception)
def unexpected_error(request: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": "Internal Server Error"}, status_code=HTTPStatus.INTERNAL_SERVER_ERROR)


@app.middleware("http")
async def log_request(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    started = time.perf_counter()
    response = await call_next(request)
    if request.url.path not in {"/health", "/metrics"}:
        log.info(
            "request handled",
            method=request.method,
            path=request.url.path,
            status=response.status_code,
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
        )
    return response


Instrumentator(should_ignore_untemplated=True, excluded_handlers=["/metrics"]).instrument(app).expose(
    app, include_in_schema=False
)
