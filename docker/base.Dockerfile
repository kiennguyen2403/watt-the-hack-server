# ==============================================================================
# Platform-Owned Base Image — competition/python-cpu:2026
#
# Intentionally minimal: only the platform runtime is pre-installed.
# Participants add their own ML libraries via requirements.txt.
# This keeps the image small (~200 MB) and Kaniko env builds fast.
# ==============================================================================
FROM python:3.11-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Minimal system deps: curl for healthchecks, ca-certificates for HTTPS pip installs
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates git \
    && rm -rf /var/lib/apt/lists/*

# Platform deps + LLM client libraries (for agentic scenarios).
# Pre-installed here so participant requirements.txt rebuilds don't need them.
RUN pip install --upgrade pip && pip install \
    pydantic>=2.7.0 \
    openai>=1.30.0 \
    anthropic>=0.28.0

# ==============================================================================
# Evaluation runtime (platform-owned, not overridable by participants)
# ==============================================================================
# Install the watt_the_hack engine from PyPI (published by
# AaronEliasZachariah/City-of-Melbourne-Watt-the-Hack-Advanced-Track via its
# publish.yml). Pin the version with --build-arg ENGINE_VERSION=<x.y.z>.
# NOTE: scenarios are NOT taken from this package — see `COPY scenarios` below
# (the eval job's SCENARIOS_DATA_DIR points at /opt/scenarios). So bump
# ENGINE_VERSION only when the engine CODE changes, not on a scenario release.
ARG ENGINE_VERSION=0.2.4
RUN pip install "watt-the-hack==${ENGINE_VERSION}"

# Scenarios are baked into the base image used by eval jobs.
COPY scenarios /opt/scenarios

# eval_platform runtime kept on PYTHONPATH (not published to PyPI)
COPY eval_platform /opt/eval_platform
ENV PYTHONPATH="/opt"
ENV SCENARIOS_DATA_DIR="/opt/scenarios"

# Non-root user — mandatory security control
RUN useradd -m -u 10001 -s /bin/bash evaluser && \
    mkdir -p /workspace /tmp/eval && \
    chown evaluser:evaluser /workspace /tmp/eval

# ==============================================================================
# Participant layer (injected by Kaniko during submission build)
# ==============================================================================
# COPY requirements.txt /workspace/requirements.txt
# RUN pip install -r /workspace/requirements.txt
# COPY . /workspace/

USER evaluser
WORKDIR /workspace

ENTRYPOINT ["python", "-m", "eval_platform.runtime.run"]
