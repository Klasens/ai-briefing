FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first, so code changes do not reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev

COPY config ./config

RUN useradd --uid 1000 --create-home app && mkdir -p /data && chown app /data
USER app
VOLUME ["/data"]

# The commit this image was built from, reported by the reader's /healthz.
ARG AINEWS_REVISION=unknown
ENV AINEWS_REVISION=$AINEWS_REVISION

CMD ["ainews", "run"]
