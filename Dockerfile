# syntax=docker/dockerfile:1

FROM python:3.14-slim-trixie AS builder

ARG VERSION=0.0.0
COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_NO_DEV=1 \
    SETUPTOOLS_SCM_PRETEND_VERSION=${VERSION}
WORKDIR /app

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --locked --no-install-project --no-editable

COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-editable


FROM builder AS test

ENV UV_NO_DEV=0 \
    PATH=/app/.venv/bin:$PATH
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-editable
COPY tests ./tests
COPY data ./data
CMD ["pytest"]


FROM python:3.14-slim-trixie AS runtime

RUN useradd --system --uid 10001 --no-create-home --no-log-init app \
    && install --directory --owner app --group app /var/lib/recon
COPY --from=builder /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    RECON_DATABASE=/var/lib/recon/recon.duckdb
WORKDIR /var/lib/recon
USER 10001

ENTRYPOINT ["recon"]
CMD ["--help"]
