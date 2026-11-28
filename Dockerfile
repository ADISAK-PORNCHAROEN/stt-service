# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm AS python-base

FROM python-base AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

COPY src/ src/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable

FROM python-base AS runtime
RUN groupadd --gid 10001 stt \
    && useradd --uid 10001 --gid 10001 --create-home stt
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"
USER 10001:10001
CMD ["uvicorn", "stt_services.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
