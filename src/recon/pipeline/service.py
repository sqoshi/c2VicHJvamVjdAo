import hashlib
import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path

from recon import __version__
from recon.db.repository import DBRepository
from recon.domain import RunResult
from recon.pipeline.sources import ContractError, CoreSource, LedgerSource, Source

log = logging.getLogger(__name__)

SOURCES: tuple[type[Source], ...] = (CoreSource, LedgerSource)
RUN_NAMESPACE = uuid.UUID("f1aee03e-1c70-48cc-8a18-236ffa89ca35")


class PipelineService:
    def __init__(self, repo: DBRepository, max_invalid_share: float = 0.0) -> None:
        self._repo = repo
        self._max_invalid_share = max_invalid_share

    def ingest(self, core_path: Path, ledger_path: Path) -> str:
        paths = [core_path, ledger_path]
        hashes = [_sha256(path) for path in paths]
        ingest_id = hashlib.sha256("".join(hashes).encode()).hexdigest()[:16]
        ingested_at = datetime.now(UTC)
        if self._repo.exists_ingest(ingest_id):
            self._repo.update_ingested_at(ingest_id, ingested_at)
            log.info("files already ingested", extra={"ingest_id": ingest_id})
            return ingest_id

        rows_per_source = {}
        with self._repo.transaction():
            for source_type, path, sha256 in zip(SOURCES, paths, hashes, strict=True):
                header = source_type.check_header(path)
                try:
                    row_count = self._repo.load_raw_loans(
                        ingest_id,
                        source_type.name,
                        str(path),
                        source_type.separator,
                        header,
                        source_type.columns,
                    )
                except ValueError as e:
                    raise ContractError(f"{path}: unreadable CSV: {e}") from e
                if row_count == 0:
                    raise ContractError(f"{path}: no rows")
                if _sha256(path) != sha256:
                    raise ContractError(f"{path}: the file changed while it was loaded")
                self._repo.insert_ingest_file(
                    ingest_id, source_type.name, str(path), sha256, row_count, ingested_at
                )
                rows_per_source[source_type.name] = row_count
        log.info("files ingested", extra={"ingest_id": ingest_id, "rows_per_source": rows_per_source})
        return ingest_id

    def find_ingest(self, ingest_id: str | None) -> str | None:
        if ingest_id is None:
            return self._repo.get_latest_ingest_id()
        return ingest_id if self._repo.exists_ingest(ingest_id) else None

    def run(self, ingest_id: str, out: Path) -> RunResult:
        run_id = str(uuid.uuid5(RUN_NAMESPACE, f"{ingest_id}/{__version__}"))
        started_at = datetime.now(UTC)
        log.info("run started", extra={"run_id": run_id, "ingest_id": ingest_id})
        with self._repo.transaction():
            self._repo.delete_run(run_id)
            for source_type in SOURCES:
                self._repo.insert_loans(run_id, ingest_id, source_type.name, source_type.parsed)
            invalid = self._repo.count_invalid_rows_by_source(run_id)
            invalid_core, core_rows = invalid.get("core", (0, 0))
            if invalid_core > self._max_invalid_share * core_rows:
                raise ContractError(
                    f"ingest {ingest_id}: core is the system of record and {invalid_core} of {core_rows} "
                    f"row(s) have invalid values, more than the allowed share {self._max_invalid_share:g}",
                    self._repo.list_invalid_values(run_id, ingest_id, "core", limit=10),
                )
            self._repo.insert_results(run_id)
            self._repo.insert_run(run_id, ingest_id, started_at, datetime.now(UTC), __version__)

        for source, (invalid_rows, _) in invalid.items():
            if invalid_rows:
                log.warning(
                    "invalid values found",
                    extra={
                        "run_id": run_id,
                        "source": source,
                        "invalid_rows": invalid_rows,
                        "first_invalid_values": self._repo.list_invalid_values(
                            run_id, ingest_id, source, limit=10
                        ),
                    },
                )
        self._repo.copy_results_to_csv(run_id, str(out))
        counts = self._repo.count_results_by_status(run_id)
        log.info(
            "run finished",
            extra={"run_id": run_id, "ingest_id": ingest_id, "counts": counts, "results_csv": str(out)},
        )
        return RunResult(run_id, ingest_id, counts)


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()
