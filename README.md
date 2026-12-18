# recon

Loan reconciliation between the Core Loan System and the General Ledger.

## Install

```bash
uv sync
```

## Run

```bash
uv run recon ingest --core data/core_loans.csv --ledger data/ledger_loans.csv
uv run recon run
uv run recon ask "Which EUR loans are mismatched?"
uv run uvicorn recon.reporting.api:app
```

`recon run` prints the count per status and writes `results.csv`; everything lands in `recon.duckdb`.

## Docker

```bash
docker compose run --rm tests
docker compose run --rm cli ingest --core /input/core_loans.csv --ledger /input/ledger_loans.csv
docker compose run --rm cli run
docker compose run --rm cli ask "Which EUR loans are mismatched?"
docker compose up -d api
docker compose down
```

`data/` is mounted read-only as `/input`; the database and `results.csv` live in the `state` volume.
API: http://localhost:8000/docs, **Authorize** with `admin` / `admin`.

## Test

- Unit: `uv run pytest`, [report](tests/reports/unit/report.html)
- Perf: `docker compose --profile perf run --rm perf`, [report](tests/reports/perf/report.html)
  with memray and per-query DuckDB profiles
- Eval: `RECON_LLM_MODEL=ollama:qwen3:4b OLLAMA_BASE_URL=http://<host>:11434/v1 uv run python tests/eval/assistant_eval.py`,
  [report](tests/reports/eval/report.html)

Open the reports after cloning.

![perf histogram](tests/reports/perf/histogram.svg)

## Assumptions

- Each export is a full daily snapshot, not a delta.
- ~50M rows a day means both files together.
- Both files are from the same day and complete (nothing in them to verify it).
- Core is the reference: a broken core value stops the run, unless `RECON_MAX_INVALID_SHARE` allows it.
- A broken ledger value is a mismatch (`loan.invalid_fields` tells it from a real difference).
- A loan twice in one file is a duplicate, even if missing in the other.
- Customer names are personal data: raw layer only, retention and restricted access in production.
- Locally the API has only optional basic auth (`RECON_AUTH`); production uses platform roles.

## Design decisions

Diagrams: [ARCHITECTURE.md](docs/architecture/ARCHITECTURE.md).

**Pipeline** ([data flow](docs/architecture/ARCHITECTURE.md#data-flow), [database](docs/architecture/ARCHITECTURE.md#database))
- Small tool: Python CLI, all transformations in DuckDB SQL; no dbt.
- Bronze: files as received. Silver: both sources normalized. Gold: the result.
- Fingerprints + full join on `loan_id`.
- One transaction per command; same files stored once; reruns are safe.
- Each result traces to its files (SHA-256), code version and raw line.
- Broken values are flagged, not quarantined: every loan keeps exactly one status.

**API** ([layers](docs/architecture/ARCHITECTURE.md#layers)): read-only, stateless, paged by `loan_id`.

**Assistant** ([guardrails](docs/architecture/ARCHITECTURE.md#assistant-guardrails))
- The model sees only table definitions, never data.
- Guardrails on the question (200 chars, invisible characters, tag escaping) and on the SQL
  (one `SELECT`, allowlisted tables only, blocklisted heavy functions, `LIMIT` 100).
- Every answer shows its SQL; the prompt is versioned and evaluated.

**Ops**: JSON logs, exit codes, `/metrics`, `/health`; write access only to its own files.

**Tests**: unit (offline, `FakeLLM`), perf (memory-limited container), eval (real model, 34 cases).

## Production notes

- Scheduling: Airflow, triggered by both files in GCS; if one file is late, the run waits and alerts
  after a deadline instead of reconciling half a day.
- Storage: GCS for raw files, BigQuery for silver and gold.
- Partitioning: by export date, clustered by `loan_id`.
- Scale: SQL runs in BigQuery; the job stays a thin client.
- Transformations: dbt models, contracts as dbt tests.
- Monitoring: Cloud Logging, alerts on failed runs and mismatch spikes.
- Secrets: Secret Manager, Workload Identity.
- Access: IAM roles; customer names restricted, with retention.
- Assistant: model hosted in the bank, queries capped by bytes scanned.
- CI/CD: lint, types, tests, eval gate, deploy on tag.

## Trade-offs and what I'd improve

Chosen X over Y:

- **SQL in the engine over polars/pandas**: no rows pass through Python, lower memory, at the cost of
  SQL that is harder to read and DuckDB-specific.
- **Evidence over storage**: bronze keeps both files as received, so every run can be replayed.
- **Full recompute over incremental**: simpler and auditable; every row has to be read anyway.
- **Fail fast over partial results**: a bad file or a broken core value stops everything.
- **Flag over quarantine**: every loan keeps one status, but a broken value looks like a normal mismatch.
- **Function blocklist over allowlist** in the SQL guardrail (tables are allowlisted): fewer valid
  queries rejected, less strict.

What I'd improve:

- Perf test at 50M rows per file (2x the assumed load): ingest 3.8 min, but `run` runs out of memory
  under a 750 MB cap. Fix: reconcile in `loan_id` hash buckets, so memory depends on bucket size, not file size.
- A `recon invalid` command that lists every broken value.
- Record rejected runs in `recon_run`, not only in logs.
- Versioned migrations instead of `CREATE TABLE IF NOT EXISTS`.
- Port the DuckDB-specific SQL to BigQuery.
- Eval 30/34 with `qwen3:4b`: fix the prompt example and the forecast decline.
