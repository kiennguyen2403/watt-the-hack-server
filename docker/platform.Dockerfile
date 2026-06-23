# ==============================================================================
# Platform Infrastructure Image
# Used for: Gateway, Build Worker, Eval Worker
# ==============================================================================
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install kubectl (needed by eval worker to fetch results)
RUN curl -LO "https://dl.k8s.io/release/$(curl -L -s https://dl.k8s.io/release/stable.txt)/bin/linux/amd64/kubectl" && \
    chmod +x kubectl && \
    mv kubectl /usr/local/bin/

WORKDIR /app

# Install dependencies
COPY requirements-platform.txt /app/
RUN pip install -r requirements-platform.txt

# Copy source code
COPY eval_platform /app/eval_platform

# Non-root user
RUN useradd -m -u 10000 eval_infra && chown -R eval_infra:eval_infra /app
USER eval_infra

# Command is overridden in Kubernetes deployments/docker-compose
CMD ["uvicorn", "eval_platform.api.gateway:app", "--host", "0.0.0.0", "--port", "8000"]
