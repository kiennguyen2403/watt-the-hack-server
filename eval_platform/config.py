"""Shared settings loaded from environment variables."""
from __future__ import annotations

import os


def _env(key: str, default: str | None = None) -> str:
    val = os.environ.get(key, default)
    if val is None:
        raise RuntimeError(f"Required environment variable '{key}' is not set")
    return val


def _int_env(key: str, default: int) -> int:
    return int(os.environ.get(key, default))


# ── Connectivity ──────────────────────────────────────────────────────────────
DATABASE_URL  = _env("DATABASE_URL",  "postgresql://eval:devpassword@localhost/evaldb")
RABBITMQ_URL  = _env("RABBITMQ_URL",  "amqp://eval:devpassword@localhost/")

# ── Registry / images ─────────────────────────────────────────────────────────
REGISTRY_HOST         = _env("REGISTRY_HOST",         "localhost:5000")
BASE_IMAGE_CPU        = _env("BASE_IMAGE_CPU",        "competition/python-cpu:2026")
BASE_IMAGE_CUDA       = _env("BASE_IMAGE_CUDA",       "competition/python-cuda:2026")
PLATFORM_IMAGE        = _env("PLATFORM_IMAGE",        "eval-platform:latest")
KANIKO_IMAGE          = _env("KANIKO_IMAGE",          "gcr.io/kaniko-project/executor:v1.23.0")
# Leave empty for local (uses --insecure registry); set to "kaniko-sa" for AWS IRSA
KANIKO_SERVICE_ACCOUNT = _env("KANIKO_SERVICE_ACCOUNT", "")
# Set false for ECR (HTTPS + IRSA auth); true for local in-cluster registry (HTTP)
REGISTRY_INSECURE     = _env("REGISTRY_INSECURE",    "true").lower() == "true"

# ── Kubernetes ────────────────────────────────────────────────────────────────
K8S_NAMESPACE = _env("K8S_NAMESPACE", "eval-jobs")
EVAL_TIMEOUT  = _int_env("EVAL_TIMEOUT",  900)   # 15 min
BUILD_TIMEOUT = _int_env("BUILD_TIMEOUT", 600)   # 10 min

# ── Evaluation ────────────────────────────────────────────────────────────────
# Comma-separated list of scenario IDs to evaluate each submission against.
# Single entry = same behaviour as before. Multiple = parallel eval jobs.
SCENARIO_IDS    = [s.strip() for s in _env("SCENARIO_IDS", "duck_curve").split(",") if s.strip()]

# Scenarios that REQUIRE LLM egress for participants' controllers (operators
# mandate parses prose alerts via LLM; cybersecurity uses LLM-aided IDS). When
# the gateway sees a submission for any of these, it force-sets
# `llm_required=true` on the build message — the eval pod then gets the
# `eval-job-llm` NetworkPolicy (HTTPS+DNS egress) AND the OPENAI_API_KEY env
# var via secretKeyRef. Participants can't get this wrong from their end.
# Override via env var (comma-separated) if scenario ids change.
LLM_REQUIRED_SCENARIOS = {
    s.strip() for s in _env(
        "LLM_REQUIRED_SCENARIOS",
        "operators_mandate,operators_mandate_judging,"
        "cybersecurity_sandbox,cybersecurity_judging,"
        "gauntlet",
    ).split(",") if s.strip()
}

# ── Auth ──────────────────────────────────────────────────────────────────────
ADMIN_TOKEN = _env("ADMIN_TOKEN", "admin-dev-token")

# ── LLM egress (agentic scenarios) ────────────────────────────────────────────
# Key injected into eval-job-llm pods via K8s Secret (llm-api-secret).
# Empty string = LLM eval disabled (default). Set via the secret, not this env
# directly — this config var is only used by the eval worker to check if a key
# is configured before it dispatches an LLM-enabled job.
OPENAI_API_KEY    = os.environ.get("OPENAI_API_KEY", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

# ── Throttle ──────────────────────────────────────────────────────────────────
SUBMISSION_COOLDOWN_S    = _int_env("SUBMISSION_COOLDOWN_S",    0)      # Disabled for playtesting (was 300)
MAX_DAILY_SUBMISSIONS    = _int_env("MAX_DAILY_SUBMISSIONS",    1000)   # Raised for playtesting (was 10)
MAX_INFLIGHT_SUBMISSIONS = _int_env("MAX_INFLIGHT_SUBMISSIONS", 2)
MAX_ZIP_BYTES            = _int_env("MAX_ZIP_BYTES",            100 * 1024 * 1024)

# ── Queue names ───────────────────────────────────────────────────────────────
QUEUE_BUILD    = "submission.build"
QUEUE_EVALUATE = "submission.evaluate"
QUEUE_CLEANUP  = "submission.cleanup"
EXCHANGE_NAME  = "eval.direct"
DLX_NAME       = "eval.dlx"
