# Home Assignment: Loan Reconciliation

The task is a smaller version of the work we do every day:
**ingesting data from different source systems, checking its quality and reconciling it**, and
sometimes **putting an AI assistant on top of the data**.

Everything runs **locally**. You don't need a cloud account.

---

## 1. Ground rules

| Topic | Rule |
|---|---|
| Language | Python |
| Libraries | Use any you like (pandas, polars, duckdb, pydantic, click/typer, Flask/FastAPI, …). Pin versions (`uv`, `poetry` or `pip` + lock/requirements). |
| Storage | A **local** SQL database (it stands in for a cloud data warehouse): **SQLite**, **DuckDB** or **PostgreSQL**. Or anything else you choose. |
| AI assistants | **Allowed and expected.** You own every line, though. |
| Delivery | A **GitHub repository** (public, or private with us invited as collaborators), shared **at least 1 working day before the interview**.

---

## 2. Background

Two systems export loan positions every day:

- **Core Loan System** (`data/core_loans.csv`): the system of record.
- **General Ledger** (`data/ledger_loans.csv`): exported from an Excel-based process with Nordic regional settings.

Every loan should exist in both systems with the same values. Your job is to build a small tool
that finds out where they disagree.

---

## 3. Input specification

### 3.1 `core_loans.csv`

- UTF-8, comma-separated, standard CSV quoting, header row.
- Decimal separator `.`, dates `YYYY-MM-DD`.
- Interest rate is a **percentage** (`3.25` means 3.25 %).

| Column | Type |
|---|---|
| `loan_id` | string (key) |
| `customer_name` | string |
| `currency` | ISO-4217 code |
| `principal` | decimal amount |
| `interest_rate` | decimal, percent |
| `maturity_date` | date |
| `status` | `ACTIVE` / `CLOSED` |

### 3.2 `ledger_loans.csv`

- UTF-8, **semicolon-separated**, header row.
- Decimal separator `,`. The thousands separator is whitespace (as exported by Excel with Nordic regional settings).
- Dates are `DD.MM.YYYY`.
- The interest rate is a **fraction** (`0,0325` means 3.25 %).
- Column names and order differ from core:

| Ledger column | Maps to |
|---|---|
| `LoanRef` | `loan_id` |
| `Customer` | `customer_name` |
| `Maturity` | `maturity_date` |
| `Ccy` | `currency` |
| `Outstanding` | `principal` |
| `Rate` | `interest_rate` |
| `State` | `status` |

---

## 4. Business rules

1. **Key:** `loan_id`. It's case-insensitive; ignore leading and trailing whitespace.
2. **Compared fields:** `currency`, `principal`, `interest_rate`, `maturity_date`, `status`.
   `customer_name` is **not** compared (the two systems spell names differently), but keep it in the raw data.
3. **Normalization before comparison:**
   - `currency` and `status`: trimmed, case-insensitive.
   - `principal`: rounded to **2 decimals, half-up** (`0.005` becomes `0.01`).
   - `interest_rate`: expressed in **percent**, rounded to **4 decimals, half-up**.
   - `maturity_date`: a calendar date.
   - An empty value counts as **missing**. Two missing values are **equal**. Missing vs. present is a **difference**.
4. **Fingerprint:** compute a deterministic **SHA-256** fingerprint of the *normalized compared fields* for every
   row. Two rows with equal fingerprints are a match. The same input must give the same fingerprint on any
   machine and in any run.
5. **Result status per `loan_id`** (exactly one):

| Status | Meaning |
|---|---|
| `MATCH` | Present once in each source, and all compared fields are equal |
| `MISMATCH` | Present once in each source, but some fields differ. Report **which** fields. |
| `MISSING_IN_LEDGER` | Only in core |
| `MISSING_IN_CORE` | Only in ledger |
| `DUPLICATE` | The key appears more than once **within one source**. Don't compare it; report it. |

---

## 5. Core requirements (must have)

### R1: Reconciliation

- A CLI command reconciles the two sources according to section 4 (Business rules) and stores the results in a table
  (for example `recon_result`) with at least: `run_id`, `loan_id`, `status`, `mismatched_fields`,
  `core_fingerprint`, `ledger_fingerprint`.
- It writes `results.csv` with columns `loan_id,status,mismatched_fields` (fields separated by `;`),
  sorted by `loan_id`.
- It prints a short summary (count per status).

Example invocation (the exact interface is up to you):

```bash
recon ingest --core data/core_loans.csv --ledger data/ledger_loans.csv
recon run
```

### R2: Tests

- Code needs to be covered by unit tests, covering business rules.

### R3: Logging and Monitoring

- Add log statements where you think the system needs them.

### R4: README

- How to install, run and test the tool. No executables, dlls and external integrations are allowed (network security won't allow us to download).
- Your **assumptions** and design decisions.
- **Production notes:** 10–20 lines on how you would run this in a cloud data platform (scheduling,
  storage, scale to about 50M rows/day, monitoring, secrets, CI/CD). Just a description; don't deploy anything.

---

## 6. Optional extras (pick any, or none)

Use these to show what you're strongest at. Doing them all isn't expected. We can also discuss how you would have done it if you had time during the meeting.

### O1: HTTP API

A small Flask or FastAPI service:

- `GET /runs/latest/summary`
- `GET /runs/{run_id}/results?status=MISMATCH`

### O2: Containerization

A `Dockerfile` (and optionally `docker-compose.yaml`) that runs the tool and the tests.

### O3: "Ask the data" (AI assistant)

A command that answers a natural-language question about the reconciliation results:

```bash
recon ask "Which EUR loans are mismatched?"
```

- Put the LLM behind an **interface**. Provide a `FakeLLM` (canned responses) so everything runs and is tested
  **without an API key**. Connecting a real model (local Ollama, any provider's free tier) is a bonus.
- The LLM generates SQL. **Before anything is executed**, the SQL must go through a guardrail function such as
  `validate_sql(sql: str) -> str` that:
  - allows a **single read-only** `SELECT` statement (CTEs with `WITH` are fine);
  - allows only your result/raw tables (no system tables or catalogs such as `sqlite_master`, `pg_catalog`,
    `information_schema`);
  - enforces a `LIMIT` of at most 100 rows (adding or lowering it as needed);
  - rejects everything else with a clear error.
- At minimum, these cases must behave as stated:

| SQL | Expected |
|---|---|
| `SELECT * FROM recon_result WHERE status = 'MISMATCH'` | allowed (LIMIT added) |
| `SELECT * FROM recon_result; DROP TABLE recon_result` | rejected |
| `SELECT * FROM recon_result WHERE status = 'DELETE'` | allowed |
| `DELETE FROM recon_result` | rejected |
| `SELECT * FROM recon_result LIMIT 100000` | allowed, limited to 100 |

### O4: Engineering hygiene

Linting/formatting (for example `ruff`), pre-commit, and a CI pipeline file
(GitHub Actions / GitLab CI) that runs lint and tests.

---

## 7. The interview

We'll have cloned and run your repository before the call. In the interview you present it live via **screen share**.

1. **Demo:** run the tests, then ingest and reconcile the
   provided files. Show the summary, `results.csv` and what ended up in the database.
2. **Code walk-through:** your README, design choices, trade-offs, and what you'd improve.
3. **Live change:** we might ask to change small things on the fly (Copilot is allowed).
4. **Discussion:** production, scale, data quality, and AI in data products.

---
