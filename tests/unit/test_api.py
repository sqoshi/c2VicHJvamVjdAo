import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pytest
from conftest import DATA, MEMORY_LIMIT
from fastapi.testclient import TestClient

from recon import __version__
from recon.db.repository import DBRepository
from recon.pipeline.service import PipelineService
from recon.reporting.api import APISettings, app, get_service, get_settings


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[APISettings]:
    monkeypatch.setenv("RECON_DATABASE", str(tmp_path / "recon.duckdb"))
    monkeypatch.setenv("RECON_MEMORY_LIMIT", MEMORY_LIMIT)
    get_settings.cache_clear()
    yield get_settings()
    get_settings.cache_clear()


@pytest.fixture
def api(settings: APISettings, tmp_path: Path) -> TestClient:
    core, ledger, out = DATA / "core_loans.csv", DATA / "ledger_loans.csv", tmp_path / "results.csv"
    with DBRepository(settings.database, settings.memory_limit, allowed_paths=[core, ledger, out]) as repo:
        service = PipelineService(repo)
        service.run(service.ingest(core, ledger), out)
    return TestClient(app)


@pytest.fixture
def secured_api(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("RECON_AUTH", "true")
    monkeypatch.setenv("RECON_AUTH_USERNAME", "analyst")
    monkeypatch.setenv("RECON_AUTH_PASSWORD", "s3cret")
    get_settings.cache_clear()
    return api


def results_page(api: TestClient, **params: str | int | None) -> Any:
    run_id = api.get("/runs/latest/summary").json()["run_id"]
    response = api.get(f"/runs/{run_id}/results", params=params)
    assert response.status_code == 200
    return response.json()


# --- TASK.md: O1 HTTP API -------------------------------------------------------------------------
def test_latest_summary_counts_results_per_status(api: TestClient) -> None:
    summary = api.get("/runs/latest/summary").json()

    assert summary["counts"]["MATCH"] == 8
    assert sum(summary["counts"].values()) == 14


def test_results_can_be_filtered_by_status(api: TestClient) -> None:
    page = results_page(api, status="MISMATCH")

    assert page["total_size"] == 3
    assert page["results"] == [
        {"loan_id": "LN-0009", "status": "MISMATCH", "mismatched_fields": ["principal"]},
        {"loan_id": "LN-0011", "status": "MISMATCH", "mismatched_fields": ["status"]},
        {"loan_id": "LN-0014", "status": "MISMATCH", "mismatched_fields": ["interest_rate", "maturity_date"]},
    ]


# --- beyond TASK.md -------------------------------------------------------------------------------
def test_results_are_paged_with_a_page_token(api: TestClient) -> None:
    first = results_page(api, page_size=10)
    second = results_page(api, page_size=10, page_token=first["next_page_token"])

    assert (first["total_size"], second["next_page_token"]) == (14, None)
    assert [result["loan_id"] for result in first["results"] + second["results"]] == [
        f"LN-{i:04}" for i in range(1, 15)
    ]


def test_filtered_results_are_paged_with_a_page_token(api: TestClient) -> None:
    first = results_page(api, status="MATCH", page_size=5)
    second = results_page(api, status="MATCH", page_size=5, page_token=first["next_page_token"])

    assert (len(first["results"]), len(second["results"]), second["next_page_token"]) == (5, 3, None)


def test_unknown_run_is_not_found_and_invalid_input_is_rejected(api: TestClient) -> None:
    run_id = api.get("/runs/latest/summary").json()["run_id"]

    assert api.get(f"/runs/{uuid.uuid7()}/results").status_code == 404
    assert api.get("/runs/nope/results").status_code == 422
    assert api.get(f"/runs/{run_id}/results", params={"status": "NOPE"}).status_code == 422
    assert api.get(f"/runs/{run_id}/results", params={"limit": 5}).status_code == 422


def test_summary_without_runs_is_not_found(settings: APISettings) -> None:
    with DBRepository(settings.database, settings.memory_limit):
        pass

    response = TestClient(app).get("/runs/latest/summary")

    assert response.status_code == 404
    assert response.json() == {"detail": "no run yet; run `recon run` first"}


def test_api_does_not_start_without_a_database(settings: APISettings) -> None:
    with pytest.raises(duckdb.IOException), TestClient(app):
        pass


def test_unexpected_error_is_a_500_without_internals(
    settings: APISettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_service() -> None:
        raise KeyError("secret internals")

    monkeypatch.setitem(app.dependency_overrides, get_service, broken_service)
    response = TestClient(app, raise_server_exceptions=False).get("/runs/latest/summary")

    assert (response.status_code, response.json()) == (500, {"detail": "Internal Server Error"})


def test_metrics_count_requests_per_route(api: TestClient) -> None:
    api.get("/runs/latest/summary")
    api.get("/unknown/path")

    metrics = api.get("/metrics").text

    assert 'handler="/runs/latest/summary"' in metrics
    assert "/unknown/path" not in metrics


def test_health_answers_without_touching_the_database(settings: APISettings) -> None:
    response = TestClient(app).get("/health")

    assert response.json() == {"status": "ok", "version": __version__}


def test_auth_requires_valid_credentials_on_runs_only(secured_api: TestClient) -> None:
    missing = secured_api.get("/runs/latest/summary")

    assert (missing.status_code, missing.headers["WWW-Authenticate"]) == (401, "Basic")
    assert secured_api.get("/runs/latest/summary", auth=("analyst", "wrong")).status_code == 401
    assert secured_api.get("/runs/latest/summary", auth=("analyst", "s3cret")).status_code == 200
    assert secured_api.get("/health").status_code == 200
