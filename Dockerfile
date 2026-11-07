ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:782412e85d0f0984994c290652577d4018aff08145c85b262bb63dc0c7522254

FROM ${PYTHON_IMAGE} AS builder

# Install uv for package management
COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /usr/local/bin/uv

# Set working directory
WORKDIR /app

# Enable bytecode compilation
ENV UV_COMPILE_BYTECODE=1

# Copy from the cache instead of linking since it's a mounted volume
ENV UV_LINK_MODE=copy

# Build-time extras to install alongside defaults. Pass via --build-arg
# COGNEE_EXTRAS="extra1 extra2"
# Core extras are: debug, aws, postgres, neo4j, llama-index, dlt, ollama, mistral, groq, anthropic, instructor
ARG COGNEE_EXTRAS=""

# Install the project's dependencies using the lockfile and settings
# This layer will be cached as long as uv.lock and pyproject.toml are unchanged
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=README.md,target=README.md \
    set --; \
    for extra in ${COGNEE_EXTRAS}; do \
        set -- "$@" --extra "$extra"; \
    done; \
    uv sync "$@" --extra debug --extra api --extra postgres --extra neo4j --extra llama-index --extra aws --extra dlt --extra ollama --extra mistral --extra groq --extra anthropic --extra instructor --extra tracing --frozen --no-install-project --no-dev --no-editable

# Then, add the rest of the project source code and install it
# Installing separately from its dependencies allows optimal layer caching
ADD . /app
RUN --mount=type=cache,target=/root/.cache/uv \
    set --; \
    for extra in ${COGNEE_EXTRAS}; do \
        set -- "$@" --extra "$extra"; \
    done; \
    uv sync "$@" --extra debug --extra aws --extra api --extra postgres --extra neo4j --extra llama-index --extra dlt --extra ollama --extra mistral --extra groq --extra anthropic --extra instructor --frozen --no-dev --no-editable

# FalkorDB community adapter 0.4.0: adopt upstream, but install --no-deps.
# 0.4.0's metadata pins cognee==1.4.2 (circular for this self-hosted source
# build) and litellm==1.89.2; all real deps (falkordb/starlette/instructor/
# litellm) already ship in the image. 0.4.0 natively accepts the provenance
# kwargs (source_ref_key/pipeline_run_id) patch_adapter.py block 5 widened.
# If PyPI later publishes a fixed-metadata release, prefer it and drop this.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
COPY patches/cognee_community_hybrid_adapter_falkor-0.4.0-py3-none-any.whl /tmp/falkor-wheel/
RUN echo '99324b2ea8373968053b2d33e82c10730e2d480205e51938b0f97bd222e6c62b  /tmp/falkor-wheel/cognee_community_hybrid_adapter_falkor-0.4.0-py3-none-any.whl' | sha256sum -c - \
    && uv pip install --python /app/.venv/bin/python --no-deps /tmp/falkor-wheel/*.whl \
    && rm -r /tmp/falkor-wheel

# Bake in the GLiNER runtime (keyless graph extraction): CPU-only torch from
# the PyTorch index plus the gliner extra, so a container never installs it at
# runtime. This must stay after the final exact sync, which removes packages not
# present in the lockfile.
RUN --mount=type=cache,target=/root/.cache/uv \
    /app/.venv/bin/python -m cognee.tasks.graph.gliner_demo.install

# Apply local compatibility fixes to the separately released FalkorDB adapter
# (now on top of 0.4.0; blocks 0.4.0 already carries degrade to no-ops).
# This must stay after both the final exact sync and the 0.4.0 adapter install,
# so no later package operation can overwrite or invalidate the patched source.
COPY ./patches/patch_adapter.py /tmp/patch_adapter.py
RUN /app/.venv/bin/python /tmp/patch_adapter.py && rm /tmp/patch_adapter.py

FROM python:3.12-slim-bookworm@sha256:782412e85d0f0984994c290652577d4018aff08145c85b262bb63dc0c7522254

# git: the code-graph route shallow-clones GitHub/GitLab repository URLs at
# runtime via cognee/tasks/repo_processor/expand_repositories.py. It runs with
# --depth=1 and discards the clone after extracting the file tree into storage.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    git \
    libpq5 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy the virtualenv from the builder
COPY --from=builder /app/.venv /app/.venv

# Set up environment to use virtualenv
ENV PATH="/app/.venv/bin:$PATH"

# Copy application files
COPY ./alembic ./alembic
COPY ./cognee ./cognee
COPY ./distributed ./distributed
COPY ./entrypoint.sh ./entrypoint.sh
COPY ./alembic.ini ./alembic.ini
COPY ./cognee_db_workers ./cognee_db_workers
COPY ./evals ./evals
COPY ./pyproject.toml ./pyproject.toml

ENV MIGRATION_PATH=/app/alembic

ENTRYPOINT ["./entrypoint.sh"]
