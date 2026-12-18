# Architecture

## Data flow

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
    ask -- "question + table definitions" --> llm(["LLM"])
```

## Layers

```mermaid
flowchart TB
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

## Database

```mermaid
erDiagram
    ingest_file ||--o{ raw_loan : "ingest_id"
    ingest_file ||--o{ recon_run : "ingest_id"
    recon_run ||--o{ loan : "run_id"
    recon_run ||--o{ recon_result : "run_id"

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
    }
```

## Assistant guardrails

```mermaid
flowchart TD
    question(["question"]) --> checkq{{"question guardrail<br/>no invisible characters · not empty · at most 200 characters · angle brackets escaped"}}
    checkq -- "question + table definitions" --> llm["LLM, untrusted<br/>timeout · at most 2 requests · token cap"]
    llm -- GeneratedSQL --> checksql{{"SQL guardrail<br/>one SELECT · allowed tables · no value-building functions · LIMIT ≤ 100<br/>EXPLAIN against the schema"}}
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
