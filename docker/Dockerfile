# syntax=docker/dockerfile:1.7
# Lithos - Local shared knowledge base for AI agents
# Multi-stage build for smaller image

# Stage 1: Build dependencies
FROM python:3.12-slim AS builder

# Install uv for fast dependency management
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

# Create virtual environment and install dependencies
RUN uv venv /app/.venv
ENV VIRTUAL_ENV=/app/.venv
ENV PATH="/app/.venv/bin:$PATH"
ENV UV_LINK_MODE=copy

# Copy dependency metadata first so source changes do not invalidate the dependency layer.
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --extra otel --no-install-project

# Install the project separately so normal code changes reuse the cached dependency layer.
COPY src/ ./src/
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install .

# Bake the spaCy NER model into the image. It is NOT a package dependency —
# en_core_web_sm is a direct-URL wheel, which PyPI rejects, so it lives in the
# dev group (installed by `uv sync`, but the builder uses `--no-dev`). At
# runtime lithos would download it on first NER use, but baking it here keeps
# container startup network-free (matching the embedding model below). Retried
# with backoff because the GitHub release host is intermittently rate-limited
# from shared CI IPs.
RUN for attempt in 1 2 3 4 5; do \
        python -m spacy download en_core_web_sm && exit 0; \
        echo "spaCy model download attempt ${attempt} failed; retrying in $((attempt * 10))s"; \
        sleep $((attempt * 10)); \
    done; \
    echo "ERROR: spaCy model download failed after 5 attempts" >&2; \
    exit 1

# Bake the sentence-transformers embedding model into the image so the
# runtime never downloads it from HuggingFace at startup. Container startup was
# failing in CI when HF rate-limited (HTTP 429) the shared runner IPs; baking
# the model makes startup network-free and fast.
#
# The model is a build argument named after the setting it feeds, so one
# variable selects it at build time and at run time:
#   docker build --build-arg LITHOS_SEARCH__EMBEDDING_MODEL=<model> ...
# Unset or empty bakes the default. The default model is English-only; see
# "Embedding model" in the README before choosing one for another language.
#
# The download is retried with backoff: HuggingFace is intermittently
# unreachable from shared CI IPs, and without retries a transient outage fails
# the whole image build (and the PR's CI).
ARG LITHOS_SEARCH__EMBEDDING_MODEL
ENV LITHOS_SEARCH__EMBEDDING_MODEL=${LITHOS_SEARCH__EMBEDDING_MODEL:-all-MiniLM-L6-v2}
ENV HF_HOME=/opt/hf-cache
RUN for attempt in 1 2 3 4 5; do \
        python -c "import os; from sentence_transformers import SentenceTransformer; SentenceTransformer(os.environ['LITHOS_SEARCH__EMBEDDING_MODEL'])" && exit 0; \
        echo "HuggingFace model download attempt ${attempt} failed; retrying in $((attempt * 10))s"; \
        sleep $((attempt * 10)); \
    done; \
    echo "ERROR: HuggingFace model download failed after 5 attempts" >&2; \
    exit 1

# Stage 2: Runtime image
FROM python:3.12-slim AS runtime

WORKDIR /app

# Copy virtual environment from builder
COPY --from=builder /app/.venv /app/.venv

# Copy the pre-baked embedding model cache from the builder.
COPY --from=builder /opt/hf-cache /opt/hf-cache

# Set environment
ENV VIRTUAL_ENV=/app/.venv
ENV PATH="/app/.venv/bin:$PATH"
ENV PYTHONUNBUFFERED=1
# Load the embedding model from the baked cache and never reach out to
# HuggingFace at runtime. To use another model, bake it with the
# LITHOS_SEARCH__EMBEDDING_MODEL build argument. Setting HF_HUB_OFFLINE=0 and
# TRANSFORMERS_OFFLINE=0 instead downloads it at startup, into a cache that is
# lost whenever the container is recreated.
ENV HF_HOME=/opt/hf-cache
ENV HF_HUB_OFFLINE=1
ENV TRANSFORMERS_OFFLINE=1
# Lithos opens Chroma with usage telemetry off; this keeps it off for any other
# Chroma client run in the container.
ENV ANONYMIZED_TELEMETRY=False

# Install curl for HEALTHCHECK
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

# Create runtime user and data directory with host-friendly ownership
RUN groupadd --gid 1000 lithos \
    && useradd --uid 1000 --gid 1000 --create-home --home-dir /home/lithos --shell /usr/sbin/nologin lithos \
    && mkdir -p /data/knowledge /data/index /data/chroma /data/graph \
    && chown -R 1000:1000 /data /home/lithos /opt/hf-cache

# Default environment variables
ENV HOME=/home/lithos
ENV LITHOS_DATA_DIR=/data
ENV LITHOS_HOST=0.0.0.0
ENV LITHOS_PORT=8765
# The image runs with the model it was built with unless told otherwise.
ARG LITHOS_SEARCH__EMBEDDING_MODEL
ENV LITHOS_SEARCH__EMBEDDING_MODEL=${LITHOS_SEARCH__EMBEDDING_MODEL:-all-MiniLM-L6-v2}

# Expose SSE port
EXPOSE 8765

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD curl -f http://localhost:8765/health || exit 1

USER 1000:1000

# Default command: run the HTTP server (serves both /mcp and /sse)
CMD ["python", "-m", "lithos.cli", "serve", "--transport", "http", "--host", "0.0.0.0", "--port", "8765"]
