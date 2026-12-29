# syntax=docker/dockerfile:1.7
FROM ghcr.io/astral-sh/uv:0.11.8 AS uv
FROM python:3.12.16-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS tooling
COPY --from=uv /uv /uvx /bin/
RUN apt-get update \
    && apt-get install --no-install-recommends -y ffmpeg libvips42 util-linux \
    && rm -rf /var/lib/apt/lists/*
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /workspace

FROM tooling AS dependencies
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project

FROM dependencies AS development
COPY . .
RUN uv sync --locked
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload", "--ws-max-size", "1048576", "--no-access-log"]

FROM tooling AS production-dependencies
COPY pyproject.toml uv.lock ./
COPY app app
# rembg uses scikit-image processing, not its sample photos and download
# examples. Exclude those examples (including a signed URL) before COPY.
RUN uv sync --locked --no-dev --no-editable \
    && rm -rf /opt/venv/lib/python*/site-packages/skimage/data

FROM python:3.12.16-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS runtime
RUN apt-get update \
    && apt-get install --no-install-recommends -y ffmpeg libvips42 util-linux \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=production-dependencies /opt/venv /opt/venv
COPY app app
COPY alembic.ini ./
COPY migrations migrations
COPY scripts scripts
RUN chmod -R a=rX app migrations scripts && chmod a=r alembic.ini
RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin kaede
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ENV NUMBA_CACHE_DIR=/tmp/numba
ARG KAEDE_SOFTWARE_VERSION=development
ENV KAEDE_SOFTWARE_VERSION=${KAEDE_SOFTWARE_VERSION}
USER kaede
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--ws-max-size", "1048576", "--no-access-log"]
