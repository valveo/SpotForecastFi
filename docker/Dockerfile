# syntax=docker/dockerfile:1
# Base images are pinned by tag; Dependabot proposes updates.
FROM ghcr.io/astral-sh/uv:0.13-python3.13-trixie-slim AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md LICENSE NOTICE ./
COPY spotforecast ./spotforecast
RUN uv sync --locked --no-dev --no-editable

FROM python:3.13-slim-trixie AS runtime
LABEL org.opencontainers.image.source="https://github.com/valveo/SpotForecastFi" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.description="SpotForecastFi: Finnish day-ahead electricity price forecasts"
# LightGBM needs the OpenMP runtime.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libgomp1 \
 && rm -rf /var/lib/apt/lists/*
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app \
 && mkdir -p /data/archive /data/raw /data/models && chown -R app:app /data
COPY --from=build --chown=app:app /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 ARCHIVE_DIR=/data/archive
USER app
WORKDIR /app
ENTRYPOINT ["python", "-m", "spotforecast"]
CMD ["archive"]
