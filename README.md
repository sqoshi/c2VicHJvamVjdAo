# recon

Loan reconciliation between the Core Loan System and the General Ledger.

## Development

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

## Docker

```bash
docker build -t recon .
docker run --rm recon version
```
