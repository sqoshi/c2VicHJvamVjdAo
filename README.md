# recon

Loan reconciliation between the Core Loan System and the General Ledger.

## Install

Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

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

`recon run` prints the count per status and writes `results.csv`. Everything else lands in `recon.duckdb`:

```bash
uv run python -c "import duckdb; duckdb.connect('recon.duckdb', read_only=True).sql('SELECT loan_id, status, mismatched_fields FROM recon_result ORDER BY loan_id').show()"
```

Exit codes: `0` ok, `1` the assistant refused, `2` bad arguments, `3` a data contract was violated.

## Docker

```bash
docker compose --profile test --profile cli --profile perf build
docker compose run --rm tests
docker compose run --rm cli ingest --core /input/core_loans.csv --ledger /input/ledger_loans.csv
docker compose run --rm cli run
docker compose run --rm cli ask "Which EUR loans are mismatched?"
docker compose up -d api
docker compose down
```

`data/` is mounted read-only as `/input`; the database and `results.csv` live in the `state` volume.
The API is at http://localhost:8000/docs. In Docker it is behind basic auth (`RECON_AUTH_USERNAME`,
`RECON_AUTH_PASSWORD`); with `uv run` auth is off unless `RECON_AUTH=true`. Production uses platform roles.

## Test

- Unit: `uv run pytest`, [report](tests/reports/unit/report.html)
- Perf: `docker compose --profile perf run --rm perf`, [report](tests/reports/perf/report.html)
  with memray and per-query DuckDB profiles
- Eval: `RECON_LLM_MODEL=ollama:qwen3:4b OLLAMA_BASE_URL=http://<host>:11434/v1 uv run python tests/eval/assistant_eval.py`,
  [report](tests/reports/eval/report.html)

The reports are committed, so they can be opened without running anything.

## Assumptions

- Each export is a full daily snapshot, not a delta.
- ~50M rows a day means both files together.
- Both files are from the same day and complete (nothing in them to verify it).
- Core is the reference: a broken core value stops the run, unless `RECON_MAX_INVALID_SHARE` allows it.
- A broken ledger value is a mismatch (`loan.invalid_fields` tells it from a real difference).
- A loan twice in one file is a duplicate, even if missing in the other.
- Export formats will change: a new header fails `ingest`, and the fix is one `Source` class in `sources.py`.
- Half-up rounds away from zero, so `-0.005` becomes `-0.01`.
- `results.csv` prefixes `loan_id` starting with `=+-@` with `'` against Excel formulas.
- Customer names are personal data: raw layer only, retention and restricted access in production.
- Production runs on BigQuery, so DuckDB is swappable: all SQL lives in the repository, not in services.

## Design decisions

### Code structure

Three layers: CLI and API call services, services call one repository, and only the repository talks to the database.

```mermaid
flowchart LR
    subgraph presentation[Presentation]
        cli["cli.py<br/>ingest · run · ask"]
        api["reporting/api.py<br/>FastAPI"]
    end
    subgraph services[Services]
        recon["pipeline/service.py<br/>PipelineService"]
        result["reporting/service.py<br/>ReportingService"]
        ask["assistant/service.py<br/>AssistantService"]
    end
    subgraph data[Data access]
        repo["db/repository.py<br/>DBRepository(DuckDB)"]
    end
    duckdb[("recon.duckdb")]

    cli -- "ingest, run" --> recon
    cli -- ask --> ask
    api --> result
    recon -- read-write --> repo
    result -- read-only --> repo
    ask -- read-only --> repo
    repo --> duckdb
```

### Pipeline

```mermaid
flowchart LR
    files[/"core_loans.csv<br/>ledger_loans.csv"/] --> ingest["recon ingest<br/>file contract<br/>key: sha256 of the files"]
    ingest --> bronze[("bronze<br/>ingest_file · raw_loan")]
    bronze --> run["recon run<br/>data contract<br/>key: uuid5(ingest_id, version)"]
    run --> silver[("silver<br/>loan")]
    run --> gold[("gold<br/>recon_run · recon_result")]
    run --> csv[/"results.csv"/]
    ingest -- violated --> rejected(["rollback, exit 3"])
    run -- "invalid core values above the allowed share" --> rejected
    gold --> api["reporting API<br/>read-only"]
    silver --> ask["recon ask<br/>read-only"]
    gold --> ask
    bronze --> ask
    ask -- "question + table definitions" --> llm(["LLM"])
```

- Python CLI, all transformations in DuckDB SQL: rows never go through Python; dbt is too much for five tables.
- Bronze: files as received. Silver: both sources normalized. Gold: the result. Any run can be replayed from bronze.
- Fingerprints + group by `loan_id`: all five statuses in one pass.
- One transaction per command, IDs from file hashes: reruns are safe, nothing is half written.
- Each result traces to its files (SHA-256), code version and raw line: every number can be explained.
- Broken values are flagged, not quarantined: every loan keeps exactly one status, totals add up.

```mermaid
%%{init: {"er": {"fontSize": 11, "entityPadding": 3, "minEntityHeight": 20, "nodeSpacing": 8, "rankSpacing": 30}}}%%
erDiagram
    direction LR
    ingest_file ||--o{ raw_loan : "ingest_id"
    ingest_file ||--o{ recon_run : "ingest_id"
    recon_run ||--o{ loan : "run_id"
    recon_result }o--|| recon_run : "run_id"
    raw_loan ||--o{ loan : "source, line_no"

    ingest_file {
        string ingest_id PK
        string source PK
        string path
        string sha256
        bigint row_count
    }
    raw_loan {
        string ingest_id
        string source
        bigint line_no
        string loan_id
        string all_fields_as_text
    }
    loan {
        string run_id
        string source
        bigint line_no
        string loan_id
        decimal principal
        list invalid_fields
        string fingerprint
    }
    recon_run {
        string run_id PK
        string ingest_id
        string version
    }
    recon_result {
        string run_id
        string loan_id
        string status
        list mismatched_fields
        string core_fingerprint
        string ledger_fingerprint
    }
```

### API

Read-only, stateless, paged by `loan_id` so deep pages stay fast.

### Assistant

```mermaid
flowchart LR
    question(["question"]) --> checkq{{"question guardrail<br/>no invisible characters · not empty · at most 200 characters · angle brackets escaped"}}
    checkq -- "question + table definitions" --> llm["LLM, untrusted<br/>timeout · token cap"]
    llm -- GeneratedSQL --> checksql{{"SQL guardrail<br/>one SELECT · allowed tables · blocklisted heavy functions · LIMIT ≤ 100<br/>EXPLAIN against the schema"}}
    llm -- Unanswerable --> declined(["Cannot answer: reason"])
    checksql -- "rejected once: the reason,<br/>schema names only, no data" --> llm
    checksql -- ok --> duckdb[("DuckDB sandbox<br/>read-only · no file access · locked config<br/>query timeout · at most 100 rows fetched")]
    duckdb -- rows --> answer(["SQL and rows, to the user only"])
    checkq -- rejected --> refused(["refused, exit 1"])
    checksql -- rejected again --> refused

    classDef untrusted stroke-dasharray: 6 4
    classDef stop stroke:#d1242f,stroke-width:2px
    class llm untrusted
    class refused stop
```

- The model sees only table definitions, never data.
- Generated SQL is untrusted: guardrails on the question (200 chars, invisible characters, tag escaping)
  and on the SQL (one `SELECT`, allowlisted tables, blocklisted heavy functions, `LIMIT` 100).
- Every answer shows its SQL; the prompt is versioned and evaluated.
- A rejected query goes back to the model once with the reason (self-correction with validator feedback).
- Self-consistency is opt-in: `RECON_LLM_SAMPLES=3` samples up to three queries one after another (one model
  server), at temperature 0.7, and returns the most common result; it stops once a result has the majority.
  On the eval with `qwen3:4b` it scored 32/34 against 30/34 for one sample, at 2.3x the tokens and 2.1x the
  latency (4.4 s to 9.3 s per question). One run of 34 cases, so the default stays one sample.

### Ops

JSON logs, exit codes, `/metrics`, `/health`; write access only to its own files.

### Tests

Unit (offline, `FakeLLM`), perf (memory-limited container), eval (real model, 34 cases).

## Production notes

- Scheduling: Airflow, triggered by both files in GCS; if one file is late, the run waits and alerts
  after a deadline instead of reconciling half a day.
- Storage: GCS for raw files, BigQuery for silver and gold.
- Partitioning: by export date, clustered by `loan_id`.
- Scale: SQL runs in BigQuery; the job stays a thin client.
- Transformations: dbt models, contracts as dbt tests.
- Backfills: rerun the same export date; the run ID makes it replace the old result.
- Data quality: alerts on failed runs and when the mismatch or missing share jumps from day to day.
- Monitoring: Cloud Logging and Cloud Monitoring dashboards per run.
- Secrets: Secret Manager, Workload Identity.
- Access: IAM roles; customer names restricted, with retention.
- Docs: OpenAPI spec versioned with the code and published to the API catalog.
- Assistant: model hosted in the bank, queries capped by bytes scanned.
- CI/CD: lint, types, tests, eval gate, deploy on tag.
