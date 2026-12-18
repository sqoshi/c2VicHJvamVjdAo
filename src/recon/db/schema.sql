CREATE TABLE IF NOT EXISTS ingest_file (
    ingest_id   VARCHAR NOT NULL,
    source      VARCHAR NOT NULL,
    path        VARCHAR NOT NULL,
    sha256      VARCHAR NOT NULL,
    row_count   BIGINT NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (ingest_id, source)
);

CREATE TABLE IF NOT EXISTS raw_loan (
    ingest_id     VARCHAR NOT NULL,
    source        VARCHAR NOT NULL,
    line_no       BIGINT NOT NULL,
    loan_id       VARCHAR,
    customer_name VARCHAR,
    currency      VARCHAR,
    principal     VARCHAR,
    interest_rate VARCHAR,
    maturity_date VARCHAR,
    status        VARCHAR
);

CREATE TABLE IF NOT EXISTS loan (
    run_id         VARCHAR NOT NULL,
    source         VARCHAR NOT NULL,
    line_no        BIGINT NOT NULL,
    loan_id        VARCHAR,
    currency       VARCHAR,
    principal      DECIMAL(38, 2),
    interest_rate  DECIMAL(38, 4),
    maturity_date  DATE,
    status         VARCHAR,
    invalid_fields VARCHAR[] NOT NULL,
    fingerprint    VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS recon_run (
    run_id      VARCHAR PRIMARY KEY,
    ingest_id   VARCHAR NOT NULL,
    started_at  TIMESTAMPTZ NOT NULL,
    finished_at TIMESTAMPTZ NOT NULL,
    version     VARCHAR NOT NULL
);

CREATE TABLE IF NOT EXISTS recon_result (
    run_id             VARCHAR NOT NULL,
    loan_id            VARCHAR NOT NULL,
    status             VARCHAR NOT NULL
        CHECK (status IN ('MATCH', 'MISMATCH', 'MISSING_IN_LEDGER', 'MISSING_IN_CORE', 'DUPLICATE')),
    mismatched_fields  VARCHAR[],
    core_fingerprint   VARCHAR,
    ledger_fingerprint VARCHAR
);
--- for ask mode
COMMENT ON TABLE ingest_file IS 'One row per source file of an ingest.';
COMMENT ON COLUMN ingest_file.ingest_id IS 'Ingest identifier, a hash of both source files.';
COMMENT ON COLUMN ingest_file.source IS 'Source system: core or ledger.';
COMMENT ON COLUMN ingest_file.path IS 'Path of the ingested file.';
COMMENT ON COLUMN ingest_file.sha256 IS 'SHA-256 of the ingested file.';
COMMENT ON COLUMN ingest_file.row_count IS 'Number of data rows in the file.';
COMMENT ON COLUMN ingest_file.ingested_at IS 'When the files were ingested, UTC.';

COMMENT ON TABLE raw_loan IS 'Loan rows exactly as received from the source files, all values as text.';
COMMENT ON COLUMN raw_loan.ingest_id IS 'Ingest the row belongs to.';
COMMENT ON COLUMN raw_loan.source IS 'Source system: core or ledger.';
COMMENT ON COLUMN raw_loan.line_no IS 'Line number in the source file.';
COMMENT ON COLUMN raw_loan.loan_id IS 'Loan identifier as received, not normalized.';
COMMENT ON COLUMN raw_loan.customer_name IS 'Customer name as received; not compared between the systems.';
COMMENT ON COLUMN raw_loan.currency IS 'Currency as received.';
COMMENT ON COLUMN raw_loan.principal IS 'Principal amount as received.';
COMMENT ON COLUMN raw_loan.interest_rate IS 'Interest rate as received: percent in core, fraction in the ledger.';
COMMENT ON COLUMN raw_loan.maturity_date IS 'Maturity date as received.';
COMMENT ON COLUMN raw_loan.status IS 'Loan status as received.';

COMMENT ON TABLE loan IS 'Normalized loans of both systems for a run, one row per source row.';
COMMENT ON COLUMN loan.run_id IS 'Run the loan belongs to.';
COMMENT ON COLUMN loan.source IS 'Source system: core or ledger.';
COMMENT ON COLUMN loan.line_no IS 'Line number in the source file.';
COMMENT ON COLUMN loan.loan_id IS 'Loan identifier, trimmed and upper case; NULL when the row has none.';
COMMENT ON COLUMN loan.currency IS 'ISO currency code, upper case.';
COMMENT ON COLUMN loan.principal IS 'Principal amount rounded to 2 decimals.';
COMMENT ON COLUMN loan.interest_rate IS 'Interest rate in percent, rounded to 4 decimals.';
COMMENT ON COLUMN loan.maturity_date IS 'Maturity date.';
COMMENT ON COLUMN loan.status IS 'Loan status, upper case: ACTIVE or CLOSED.';
COMMENT ON COLUMN loan.invalid_fields IS 'Names of the fields whose value is not valid; the raw value is in raw_loan.';
COMMENT ON COLUMN loan.fingerprint IS 'SHA-256 of the normalized compared fields.';

COMMENT ON TABLE recon_run IS 'One row per reconciliation run; the latest run has the newest started_at.';
COMMENT ON COLUMN recon_run.run_id IS 'Run identifier, derived from the ingest and the tool version: the same input and code give the same run.';
COMMENT ON COLUMN recon_run.ingest_id IS 'Ingest the run reconciled.';
COMMENT ON COLUMN recon_run.started_at IS 'When the run started, UTC.';
COMMENT ON COLUMN recon_run.finished_at IS 'When the run finished, UTC.';
COMMENT ON COLUMN recon_run.version IS 'Version of the tool that ran.';

COMMENT ON TABLE recon_result IS 'Reconciliation result of a run, one row per loan_id.';
COMMENT ON COLUMN recon_result.run_id IS 'Run the result belongs to.';
COMMENT ON COLUMN recon_result.loan_id IS 'Loan identifier, trimmed and upper case.';
COMMENT ON COLUMN recon_result.status IS 'MATCH or MISMATCH when the loan is in both systems, MISSING_IN_LEDGER when only in core, MISSING_IN_CORE when only in the ledger, DUPLICATE when repeated within one system.';
COMMENT ON COLUMN recon_result.mismatched_fields IS 'For MISMATCH, the names of the differing fields.';
COMMENT ON COLUMN recon_result.core_fingerprint IS 'Fingerprint of the core row.';
COMMENT ON COLUMN recon_result.ledger_fingerprint IS 'Fingerprint of the ledger row.';
