from pathlib import Path

from recon.db.repository import DBRepository, Row
from recon.domain import RunResult, Status


class ReportingService:
    def __init__(self, database: Path, memory_limit: str) -> None:
        self._database = database
        self._memory_limit = memory_limit

    def ping(self) -> None:
        with self._repo() as repo:
            repo.ping()

    def get_latest_run_summary(self) -> RunResult | None:
        with self._repo() as repo:
            latest = repo.get_latest_run()
            if latest is None:
                return None
            run_id, ingest_id = latest
            return RunResult(run_id, ingest_id, repo.count_results_by_status(run_id))

    def list_run_results(
        self, run_id: str, status: Status | None, after: str | None, limit: int
    ) -> tuple[list[Row], int] | None:
        with self._repo() as repo:
            if not repo.exists_run(run_id):
                return None
            counts = repo.count_results_by_status(run_id)
            total_size = counts[status] if status else sum(counts.values())
            return repo.list_results(run_id, status, after, limit), total_size

    def _repo(self) -> DBRepository:
        return DBRepository(self._database, self._memory_limit, read_only=True)
