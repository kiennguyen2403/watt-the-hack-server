"""
FastAPI Gateway
===============
Entry point: uvicorn eval_platform.api.gateway:app

Throttle & protection layers (applied at POST /submissions):
  1. Size check       — streaming read, reject before full upload
  2. ZIP validation   — structure, metadata schema, requirements size
  3. Authentication   — X-Team-Token verified against DB (constant-time compare)
  4. Cooldown window  — SUBMISSION_COOLDOWN_S between any two submissions per team
  5. Daily cap        — MAX_DAILY_SUBMISSIONS per UTC calendar day
  6. In-flight cap    — MAX_INFLIGHT_SUBMISSIONS non-terminal jobs at a time
  7. Duplicate guard  — same sha256(strategy.py) rejected within 24 h
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import logging
import secrets
import time
import uuid
import zipfile
from datetime import date, datetime, timezone
from typing import Annotated, Any

import aio_pika
import asyncpg
from fastapi import FastAPI, File, Form, Header, HTTPException, Query, Request, Security, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.security import APIKeyHeader
from prometheus_client import (
    Counter, Gauge, Histogram, REGISTRY,
    generate_latest, CONTENT_TYPE_LATEST,
)
from pydantic import BaseModel

from eval_platform import config
from eval_platform.infra import get_pool, init_pool, publish, setup_mq_topology

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

_team_token_scheme = APIKeyHeader(
    name="X-Team-Token",
    auto_error=False,
    description="Team API token issued by hackathon organizers.",
)
_admin_token_scheme = APIKeyHeader(
    name="X-Admin-Token",
    auto_error=False,
    description="Platform admin token (`ADMIN_TOKEN` env var).",
)

_TAGS: list[dict] = [
    {
        "name": "submissions",
        "description": "Upload and track strategy submissions.",
    },
    {
        "name": "leaderboard",
        "description": "Public ranked leaderboard — snapshot and live SSE stream.",
    },
    {
        "name": "admin",
        "description": "Admin-only operations. Requires `X-Admin-Token` header.",
    },
]

app = FastAPI(
    title="Watt-The-Hack Eval Platform",
    version="1.0.0",
    description=(
        "Strategy submission, evaluation pipeline, and leaderboard for the "
        "Watt-The-Hack energy grid hackathon.\n\n"
        "## Authentication\n"
        "- **Team endpoints** (`/submissions/*`): pass your `X-Team-Token` in the request header.\n"
        "- **SSE stream** (`/submissions/{id}/stream`): pass token as `?token=` query param "
        "(browser `EventSource` cannot set custom headers).\n"
        "- **Admin endpoints**: pass `X-Admin-Token` header.\n"
        "- **Leaderboard**: public, no auth required."
    ),
    openapi_tags=_TAGS,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------

_http_requests = Counter(
    "eval_http_requests_total",
    "Total HTTP requests",
    ["method", "path", "status_code"],
)
_http_duration = Histogram(
    "eval_http_duration_seconds",
    "HTTP request latency",
    ["method", "path"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
_submissions_received = Counter(
    "eval_submissions_received_total",
    "Submissions accepted into the pipeline",
)
_submissions_rejected = Counter(
    "eval_submissions_rejected_total",
    "Submissions rejected (validation, throttle, auth)",
    ["reason"],
)
_submissions_by_status = Gauge(
    "eval_submissions_by_status",
    "Current submission count per status",
    ["status"],
)


@app.middleware("http")
async def _metrics_middleware(request: Request, call_next):
    path = request.url.path
    start = time.monotonic()
    response = await call_next(request)
    elapsed = time.monotonic() - start
    _http_requests.labels(request.method, path, response.status_code).inc()
    if path != "/metrics":
        _http_duration.labels(request.method, path).observe(elapsed)
    return response

# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class SubmissionCreated(BaseModel):
    submission_id: str
    status: str
    message: str
    # Seconds the team must wait before the next submission is accepted (the
    # per-team cooldown). 0 when the cooldown is disabled. The portal uses this
    # to show a countdown immediately after a successful submit; a blocked
    # resubmit additionally gets the Retry-After header on the 429.
    cooldown_seconds: int = 0

class SubmissionStatus(BaseModel):
    submission_id: str
    status: str
    status_message: str | None
    build_attempts: int
    eval_attempts: int
    image_ref: str | None
    k8s_eval_job_name: str | None
    submitted_at: str
    eval_finished_at: str | None

class ScenarioScoreResponse(BaseModel):
    scenario_id: str
    final_score: float
    raw_cost: float
    normalized_score: float
    cost_breakdown: dict[str, float]
    component_scores: dict[str, float | None]
    renewable_ratio: float | None
    scored_at: str

class ScoreResponse(BaseModel):
    submission_id: str
    team_name: str
    final_score: float          # normalized points; higher is better
    raw_cost: float             # average raw run cost; lower is better
    normalized_score: float
    cost_breakdown: dict[str, float]
    component_scores: dict[str, float | None]
    renewable_ratio: float | None
    scored_at: str
    scenarios: list[ScenarioScoreResponse]   # per-scenario breakdown

class LeaderboardEntry(BaseModel):
    rank: int
    team_name: str
    final_score: float
    cost_score: float | None
    renewable_score: float | None
    stability_score: float | None
    reliability_score: float | None
    scored_at: str

class RetryResponse(BaseModel):
    submission_id: str
    action: str
    message: str

# ---------------------------------------------------------------------------
# Startup: warm up MQ topology
# ---------------------------------------------------------------------------

@app.on_event("startup")
async def _startup() -> None:
    await init_pool()
    try:
        conn = await aio_pika.connect_robust(config.RABBITMQ_URL)
        async with conn:
            ch = await conn.channel()
            await setup_mq_topology(ch)
        log.info("RabbitMQ topology declared")
    except Exception as exc:
        log.warning("Could not pre-declare MQ topology on startup: %s", exc)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def _authenticate(db: asyncpg.Connection, x_team_token: str | None, team_id: str) -> None:
    if not x_team_token:
        raise HTTPException(401, "Missing X-Team-Token header")
    row = await db.fetchrow(
        "SELECT token_hash, is_active FROM teams WHERE id=$1", team_id
    )
    if not row:
        raise HTTPException(401, f"Unknown team_id '{team_id}'. Please ensure your team ID is registered and typed exactly.")
    if not row["is_active"]:
        raise HTTPException(403, "Team account is suspended or inactive")
    
    # Production: replace with bcrypt.checkpw(x_team_token.encode(), row["token_hash"].encode())
    if not hmac.compare_digest(x_team_token, row["token_hash"]):
        raise HTTPException(401, "Invalid team token. Check your TEAM_TOKEN configuration.")


async def _enforce_throttle(db: asyncpg.Connection, team_id: str) -> None:
    """
    Three sequential rate-limit checks.
    All raise HTTP 429 with a Retry-After header on violation.
    """
    # 1. Cooldown window
    last_row = await db.fetchrow(
        "SELECT submitted_at FROM submissions WHERE team_id=$1 ORDER BY submitted_at DESC LIMIT 1",
        team_id,
    )
    if last_row:
        last_at: datetime = last_row["submitted_at"]
        if last_at.tzinfo is None:
            last_at = last_at.replace(tzinfo=timezone.utc)
        elapsed = (datetime.now(timezone.utc) - last_at).total_seconds()
        remaining = int(config.SUBMISSION_COOLDOWN_S - elapsed)
        if remaining > 0:
            raise HTTPException(
                429,
                detail=f"Cooldown active. Wait {remaining}s before submitting again.",
                headers={"Retry-After": str(remaining)},
            )

    # 2. Daily cap (UTC calendar day)
    start_of_day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    daily_count = await db.fetchval(
        "SELECT COUNT(*) FROM submissions WHERE team_id=$1 AND submitted_at >= $2",
        team_id,
        start_of_day,
    )
    if daily_count >= config.MAX_DAILY_SUBMISSIONS:
        raise HTTPException(
            429,
            detail=f"Daily limit reached ({config.MAX_DAILY_SUBMISSIONS}/day). Resets at midnight UTC.",
            headers={"Retry-After": "86400"},
        )

    # 3. In-flight cap
    terminal = (
        "COMPLETED", "VALIDATION_FAILED", "BUILD_FAILED",
        "EVAL_FAILED", "TIMEOUT", "DISQUALIFIED",
    )
    placeholders = ", ".join(f"${i+2}" for i in range(len(terminal)))
    inflight = await db.fetchval(
        f"SELECT COUNT(*) FROM submissions WHERE team_id=$1 AND status NOT IN ({placeholders})",
        team_id, *terminal,
    )
    if inflight >= config.MAX_INFLIGHT_SUBMISSIONS:
        raise HTTPException(
            429,
            detail=f"You have {inflight} submission(s) in progress. Wait for them to finish.",
        )


# Terminal states that DON'T consume a scenario attempt — a build/validation
# error or timeout is a free retry. Anything else (in-flight OR a COMPLETED
# success) consumes one of the team's attempts for that scenario. Mirrored on
# the frontend as ATTEMPT_FAILED_STATUSES so the portal's "attempts remaining"
# chip matches what the gateway actually enforces.
_ATTEMPT_FREE_STATES = (
    "VALIDATION_FAILED", "BUILD_FAILED", "EVAL_FAILED", "TIMEOUT", "DISQUALIFIED",
)


async def _enforce_scenario_cap(db: asyncpg.Connection, team_id: str, scenario_id: str) -> None:
    """Enforce max submissions per scenario (1 for Gauntlet, 3 for others).

    Must be called inside a transaction. Takes a transaction-scoped advisory
    lock keyed on (team_id, scenario_id) so concurrent submits from the same
    team — up to 6 members hitting submit at once — serialise here instead of
    all reading the same pre-insert count and slipping past the cap.

    The count includes IN-FLIGHT submissions (not just scored ones): the
    just-inserted rows of earlier-but-still-evaluating attempts are visible to
    the next serialised caller once it commits. Counting only the async-written
    `scores` table (the old behaviour) left a wide TOCTOU window because scores
    land long after the submit transaction commits.
    """
    cap = 1 if scenario_id == "gauntlet" else 3

    # Serialise concurrent submits for this (team, scenario). Held until the
    # surrounding transaction commits, i.e. across the count below AND the
    # INSERT that follows in upload_submission. hashtext() yields the int4 args
    # pg_advisory_xact_lock(int4, int4) expects.
    await db.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))",
        team_id, scenario_id,
    )

    placeholders = ", ".join(f"${i+3}" for i in range(len(_ATTEMPT_FREE_STATES)))
    count = await db.fetchval(
        f"""SELECT COUNT(*) FROM submissions
            WHERE team_id=$1 AND scenario_id=$2
              AND status NOT IN ({placeholders})""",
        team_id, scenario_id, *_ATTEMPT_FREE_STATES,
    )
    if count >= cap:
        raise HTTPException(
            429,
            detail=f"Submission limit reached for scenario {scenario_id} (cap: {cap})."
        )


def _authenticate_admin(x_admin_token: str | None) -> None:
    """Raises 401 if the admin token is missing or wrong."""
    if not x_admin_token or not hmac.compare_digest(x_admin_token, config.ADMIN_TOKEN):
        raise HTTPException(401, "Invalid or missing X-Admin-Token header")


async def _authenticate_owner(
    db: asyncpg.Connection,
    submission_id: str,
    x_team_token: str | None,
) -> asyncpg.Record:
    """
    Verifies caller owns the submission.
    Returns the submission row on success; raises 401/403/404 on failure.
    """
    if not x_team_token:
        raise HTTPException(401, "Missing X-Team-Token header")

    row = await db.fetchrow("SELECT * FROM submissions WHERE id=$1", submission_id)
    if not row:
        raise HTTPException(404, "Submission not found")

    team_row = await db.fetchrow(
        "SELECT token_hash FROM teams WHERE id=$1", row["team_id"]
    )
    if not team_row or not hmac.compare_digest(x_team_token, team_row["token_hash"]):
        raise HTTPException(403, "Token does not match submission owner")

    return row


async def _check_duplicate(db: asyncpg.Connection, team_id: str, source_hash: str) -> None:
    """Reject byte-identical source code re-submitted within 24 h."""
    row = await db.fetchrow(
        """SELECT id, status FROM submissions
           WHERE team_id=$1 AND source_hash=$2
             AND submitted_at >= NOW() - INTERVAL '24 hours'
           LIMIT 1""",
        team_id, source_hash,
    )
    if row:
        raise HTTPException(
            409,
            detail=(
                f"Identical strategy already submitted today "
                f"(id={row['id']}, status={row['status']}). "
                f"Make a code change before re-submitting."
            ),
        )


def _validate_zip(data: bytes) -> dict[str, Any]:
    """Validate ZIP structure and metadata.json. Returns parsed metadata."""
    required_files = {"strategy.py", "requirements.txt", "metadata.json"}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = set(zf.namelist())
            missing = required_files - names
            if missing:
                raise HTTPException(400, f"Missing required files: {sorted(missing)}")

            try:
                meta = json.loads(zf.read("metadata.json"))
            except json.JSONDecodeError as exc:
                raise HTTPException(400, f"Invalid metadata.json: {exc}")

            required_meta = {"strategy_name", "entrypoint", "scenario_id"}
            missing_meta = required_meta - meta.keys()
            if missing_meta:
                raise HTTPException(400, f"metadata.json missing keys: {sorted(missing_meta)}")

            if "class_name" not in meta and "function_name" not in meta:
                raise HTTPException(400, "metadata.json must include either 'class_name' or 'function_name'")

            if len(zf.read("requirements.txt")) > 64 * 1024:
                raise HTTPException(400, "requirements.txt exceeds 64 KB")

            return meta
    except zipfile.BadZipFile:
        raise HTTPException(400, "Uploaded file is not a valid ZIP archive")


# Scenario baselines (naive_cost, optimal_cost) used to normalize raw cost into
# leaderboard points. The `scenario_baselines` DB TABLE is the single source of
# truth — it is also what the `leaderboard` materialized view joins, so updating
# one row updates BOTH /score and the leaderboard. These literals are only a
# bootstrap fallback, used until the table is loaded or if it is unavailable.
_DEFAULT_BASELINES: dict[str, tuple[float, float]] = {
    # Every public id is evaluated against its `_judging` variant, so each
    # fallback must equal the judging-measured (naive, optimal) — i.e. byte-match
    # the `scenario_baselines` table seeded by infra/k8s/03-configmaps.yaml.
    # (duck_curve/ai_grid_shock/operators were pre-retuning placeholders; fixed
    # so a table-load failure can't silently score these three against garbage.)
    "duck_curve": (973333.8491999997, 849541.3165446176),
    # Frequency Frenzy: the public id is `frequency_frenzy`; submissions are
    # evaluated against `frequency_frenzy_judging`, so the baseline is the
    # judging-measured cost. `melbourne_cold_winter` is the retired legacy id,
    # kept as an alias with the SAME values so any in-flight stale client still
    # scores correctly.
    "frequency_frenzy": (3327933.2525, 1320760.4169),
    "melbourne_cold_winter": (3327933.2525, 1320760.4169),
    "ai_grid_shock": (5761211.64, 1772024.0892028778),
    "operators_mandate": (45262338.70447365, 28503217.65975602),
    "cybersecurity_sandbox": (2838664.0, 1540000.0),
    "gauntlet": (9937694.29, 2739445.04),
}

# The Gauntlet is weighted heavily on the leaderboard. The materialised
# `leaderboard` view applies this multiplier server-side; the gateway's
# per-team /score endpoint applies the same multiplier here so both code
# paths report a consistent total.
GAUNTLET_SCORE_MULTIPLIER: float = 3.0

_BASELINES: dict[str, tuple[float, float]] = dict(_DEFAULT_BASELINES)
_BASELINES_LOADED_AT: float = 0.0
_BASELINES_TTL_S = 30.0


async def _ensure_baselines(db: asyncpg.Connection) -> None:
    """Refresh the in-process baseline cache from the scenario_baselines table.

    The table is authoritative; cached for _BASELINES_TTL_S so a baseline change
    (one UPDATE) propagates to /score within the TTL with no restart. Falls back
    to the last-known (or default) values if the table is missing/unreadable.
    """
    global _BASELINES, _BASELINES_LOADED_AT
    now = time.monotonic()
    if _BASELINES_LOADED_AT and (now - _BASELINES_LOADED_AT) < _BASELINES_TTL_S:
        return
    try:
        rows = await db.fetch(
            "SELECT scenario_id, naive_cost, optimal_cost FROM scenario_baselines"
        )
        if rows:
            _BASELINES = {
                r["scenario_id"]: (float(r["naive_cost"]), float(r["optimal_cost"]))
                for r in rows
            }
        _BASELINES_LOADED_AT = now
    except Exception:
        log.warning("scenario_baselines unavailable; using cached/default baselines")


def _normalized_score(scenario_id: str, raw_cost: float) -> float:
    """
    Convert raw cost into leaderboard points.

    Baseline cost maps to 0, optimal cost maps to 100, and beating optimal
    continues to earn points up to the scenario cap. Reads the cached baselines
    (see _ensure_baselines) — the scenario_baselines table is the source of truth.
    """
    baseline = _BASELINES.get(scenario_id)
    if not baseline:
        return 0.0
    naive_cost, optimal_cost = baseline
    denominator = naive_cost - optimal_cost
    if denominator <= 0:
        return 0.0
    score = 100.0 * (naive_cost - raw_cost) / denominator
    return max(0.0, min(score, 150.0))


def _aggregate_normalized_score(rows) -> float:
    """Sum normalised scenario scores with the Gauntlet weighted ``3x``.

    Matches the materialised `leaderboard` SQL in infra/k8s/03-configmaps.yaml
    so /score and the leaderboard never disagree on a team's total.
    """
    total = 0.0
    for r in rows:
        sid = r["scenario_id"]
        s = _normalized_score(sid, float(r["final_score"]))
        if sid == "gauntlet":
            s *= GAUNTLET_SCORE_MULTIPLIER
        total += s
    return total


def _scenario_score_response(row) -> ScenarioScoreResponse:
    normalized_score = _normalized_score(row["scenario_id"], float(row["final_score"]))
    return ScenarioScoreResponse(
        scenario_id=row["scenario_id"],
        final_score=normalized_score,
        raw_cost=float(row["final_score"]),
        normalized_score=normalized_score,
        cost_breakdown={
            "fcas_revenue":       row["fcas_revenue"],
            "export_tariff":      row["export_tariff"],
            "import_tariff":      row["import_tariff"],
            "carbon_cost":        row["carbon_cost"],
            "diesel_fuel_cost":   row["diesel_fuel_cost"],
            "ramp_charge":        row["ramp_charge"],
            "blackout_penalty":   row["blackout_penalty"],
            "overvoltage_charge": row["overvoltage_charge"],
            "battery_wear":       row["battery_wear"],
            "peak_demand_charge": row["peak_demand_charge"],
        },
        component_scores={
            "cost":        row["cost_score"],
            "renewable":   row["renewable_score"],
            "stability":   row["stability_score"],
            "reliability": row["reliability_score"],
        },
        renewable_ratio=row["renewable_ratio"],
        scored_at=str(row["scored_at"]),
    )

# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/health", tags=["health"], summary="Liveness probe")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    """Prometheus scrape endpoint — refreshes submission status gauges from DB."""
    try:
        async with get_pool().acquire() as db:
            rows = await db.fetch(
                "SELECT status, COUNT(*) AS n FROM submissions GROUP BY status"
            )
            for row in rows:
                _submissions_by_status.labels(status=row["status"]).set(row["n"])
    except Exception:
        pass
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)


@app.post(
    "/submissions",
    response_model=SubmissionCreated,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["submissions"],
    summary="Upload a submission ZIP",
    responses={
        400: {"description": "Invalid ZIP structure or metadata"},
        401: {"description": "Missing or invalid X-Team-Token"},
        409: {"description": "Identical strategy already submitted today"},
        413: {"description": "ZIP exceeds size limit"},
        429: {"description": "Rate limit exceeded (cooldown / daily cap / in-flight cap)"},
    },
)
async def upload_submission(
    team_id: Annotated[str, Form(description="Your team UUID")],
    file: Annotated[UploadFile, File(description="submission.zip ≤ 100 MB")],
    x_team_token: Annotated[str | None, Security(_team_token_scheme)] = None,
) -> SubmissionCreated:
    """
    Upload a submission ZIP containing `strategy.py`, `requirements.txt`, and `metadata.json`.

    Protection order applied before any storage write:
    size → ZIP structure → auth → cooldown → daily cap → in-flight cap → duplicate guard.
    """
    # ── 1. Streaming size check (no DB work wasted) ──────────────────────────
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await file.read(1024 * 1024)  # 1 MB chunks
        if not chunk:
            break
        total += len(chunk)
        if total > config.MAX_ZIP_BYTES:
            raise HTTPException(413, f"ZIP exceeds {config.MAX_ZIP_BYTES // 1024 // 1024} MB limit")
        chunks.append(chunk)
    data = b"".join(chunks)

    # ── 2. ZIP structure validation ───────────────────────────────────────────
    meta = _validate_zip(data)

    # ── 3. Content hashes (no DB yet) ─────────────────────────────────────────
    zip_hash = _sha256(data)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        reqs_bytes = zf.read("requirements.txt")
        src_bytes  = zf.read(meta["entrypoint"])
    requirements_hash = _sha256(reqs_bytes)
    source_hash       = _sha256(src_bytes)

    # scenario_id drives the per-scenario attempt cap, the stored column, and
    # the eval target in the MQ message. Compute once here; reuse everywhere.
    scenario_id = meta.get("scenario_id", "duck_curve")

    # ── 4–9. DB-backed checks + insert (single connection) ────────────────────
    # _authenticate is read-only and stays OUTSIDE the transaction so an unknown
    # team / bad token still 401s before we open one. Everything that must be
    # race-free — throttle, duplicate guard, the per-scenario cap, and the two
    # inserts — runs inside ONE transaction. _enforce_scenario_cap takes a
    # transaction-scoped advisory lock on (team_id, scenario_id) held until
    # commit, so the cap count and the INSERT below are a single atomic critical
    # section: concurrent submits from the same team serialise here. Wrapping
    # both inserts in the transaction also makes submission+artifact atomic
    # (previously an artifact-insert failure could orphan the submission row).
    submission_id = str(uuid.uuid4())
    zip_key = f"db://submissions/{submission_id}/submission.zip"
    async with get_pool().acquire() as db:
        await _authenticate(db, x_team_token, team_id)
        async with db.transaction():
            await _enforce_throttle(db, team_id)
            await _check_duplicate(db, team_id, source_hash)
            await _enforce_scenario_cap(db, team_id, scenario_id)

            await db.execute(
                """INSERT INTO submissions (
                       id, team_id, strategy_name, entrypoint, class_name,
                       gpu_required, estimated_vram_mb,
                       zip_hash, requirements_hash, source_hash, zip_storage_key,
                       scenario_id
                   ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)""",
                submission_id, team_id,
                meta["strategy_name"], meta["entrypoint"], meta.get("class_name"),
                bool(meta.get("gpu_required", False)),
                meta.get("estimated_vram_mb"),
                zip_hash, requirements_hash, source_hash, zip_key,
                scenario_id,
            )
            await db.execute(
                """INSERT INTO submission_artifacts (submission_id, zip_data)
                   VALUES ($1, $2)""",
                submission_id,
                data,
            )

    # ── 10. Publish build message ─────────────────────────────────────────────
    # Force `llm_required=true` for scenarios that need LLM egress (operators
    # mandate, cybersecurity). Participants used to have to set this in their
    # metadata.json — easy to forget, and the failure mode (zero-egress
    # NetworkPolicy + no OPENAI_API_KEY) was opaque. Now the gateway is the
    # single source of truth: if the scenario needs LLM, the eval pod gets it.
    # scenario_id was resolved before the DB block.
    llm_required = (
        bool(meta.get("llm_required", False))
        or scenario_id in config.LLM_REQUIRED_SCENARIOS
    )

    mq = await aio_pika.connect_robust(config.RABBITMQ_URL)
    async with mq:
        ch = await mq.channel()
        await publish(config.QUEUE_BUILD, {
            "submission_id":    submission_id,
            "team_id":          team_id,
            "zip_storage_key":  zip_key,
            "requirements_hash": requirements_hash,
            "gpu_required":     bool(meta.get("gpu_required", False)),
            "estimated_vram_mb": meta.get("estimated_vram_mb"),
            "llm_required":     llm_required,
            "scenario_id":      scenario_id,
        }, channel=ch)

    _submissions_received.inc()
    return SubmissionCreated(
        submission_id=submission_id,
        status="BUILD_QUEUED",
        message=f"Submission accepted. Next allowed in {config.SUBMISSION_COOLDOWN_S}s.",
        cooldown_seconds=config.SUBMISSION_COOLDOWN_S,
    )


@app.get(
    "/submissions/{submission_id}",
    response_model=SubmissionStatus,
    tags=["submissions"],
    summary="Get submission status",
    responses={
        401: {"description": "Missing X-Team-Token"},
        403: {"description": "Token does not match submission owner"},
        404: {"description": "Submission not found"},
    },
)
async def get_submission(
    submission_id: str,
    x_team_token: Annotated[str | None, Security(_team_token_scheme)] = None,
) -> SubmissionStatus:
    """Poll the lifecycle status of a submission. Caller must own the submission."""
    async with get_pool().acquire() as db:
        row = await _authenticate_owner(db, submission_id, x_team_token)

    return SubmissionStatus(
        submission_id=str(row["id"]),
        status=row["status"],
        status_message=row["status_message"],
        build_attempts=row["build_attempts"],
        eval_attempts=row["eval_attempts"],
        image_ref=row["image_ref"],
        k8s_eval_job_name=row["k8s_eval_job_name"],
        submitted_at=str(row["submitted_at"]),
        eval_finished_at=str(row["eval_finished_at"]) if row["eval_finished_at"] else None,
    )


@app.get(
    "/submissions/{submission_id}/logs",
    tags=["submissions"],
    summary="Stream evaluation logs",
    responses={
        401: {"description": "Missing X-Team-Token"},
        403: {"description": "Token does not match submission owner"},
        404: {"description": "Logs not yet available"},
    },
)
async def get_logs(
    submission_id: str,
    x_team_token: Annotated[str | None, Security(_team_token_scheme)] = None,
) -> Response:
    """
    Return whichever log we have for this submission.

    Lookup order:
      1. `submission_eval_artifacts.eval_log` — the eval pod's stdout, present
         for COMPLETED, EVAL_FAILED, and TIMEOUT submissions (failures now
         persist via `_capture_failed_eval_log`).
      2. `submissions.build_log` — Kaniko pod stdout, present for BUILD_FAILED
         submissions where the build worker captured it.
    Returns 404 only when both are absent. The 404 case is now rare — usually
    means the failure happened so early (e.g. message validation) that no pod
    ever started.
    """
    async with get_pool().acquire() as db:
        await _authenticate_owner(db, submission_id, x_team_token)
        row = await db.fetchrow(
            """SELECT
                   (SELECT eval_log FROM submission_eval_artifacts
                    WHERE submission_id=$1 ORDER BY scenario_id LIMIT 1) AS eval_log,
                   s.build_log
               FROM submissions s WHERE s.id=$1""",
            submission_id,
        )

    eval_log = row["eval_log"] if row else None
    build_log = row["build_log"] if row else None
    if eval_log:
        return Response(eval_log, media_type="text/plain")
    if build_log:
        # Prepend a hint so participants understand this is the build phase,
        # not the eval phase — the two often surface very different errors.
        return Response(
            f"=== Build (Kaniko) log ===\n{build_log}",
            media_type="text/plain",
        )
    raise HTTPException(404, "Logs not available yet")


@app.get(
    "/submissions/{submission_id}/source",
    tags=["submissions"],
    summary="Fetch the team's own submitted controller source",
    responses={
        401: {"description": "Missing X-Team-Token"},
        403: {"description": "Token does not match submission owner"},
        404: {"description": "Submission ZIP not found"},
    },
)
async def get_submission_source(
    submission_id: str,
    x_team_token: Annotated[str | None, Security(_team_token_scheme)] = None,
) -> Response:
    """
    Owner-scoped read of the submitted controller (`entrypoint`) as plain text.

    The team should already know what they submitted, but the "Recent submissions"
    panel on the portal needs to render the exact bytes the evaluator received
    so participants can audit a stale or accidental upload after the fact.
    """
    async with get_pool().acquire() as db:
        # Reuse the existing owner gate — same auth contract as /logs and /score.
        sub_row = await _authenticate_owner(db, submission_id, x_team_token)
        artifact = await db.fetchrow(
            "SELECT zip_data FROM submission_artifacts WHERE submission_id = $1",
            submission_id,
        )

    if not artifact:
        raise HTTPException(404, "Submission ZIP not found")

    entrypoint = sub_row["entrypoint"] or "strategy.py"
    try:
        with zipfile.ZipFile(io.BytesIO(bytes(artifact["zip_data"]))) as zf:
            try:
                src = zf.read(entrypoint).decode("utf-8", errors="replace")
            except KeyError:
                raise HTTPException(
                    404, f"Entrypoint '{entrypoint}' not found in stored ZIP"
                )
    except zipfile.BadZipFile:
        raise HTTPException(500, "Stored ZIP is corrupted")

    return Response(content=src, media_type="text/plain; charset=utf-8")


@app.get(
    "/submissions/{submission_id}/score",
    response_model=ScoreResponse,
    tags=["submissions"],
    summary="Get final score",
    responses={
        401: {"description": "Missing X-Team-Token"},
        403: {"description": "Token does not match submission owner"},
        404: {"description": "Score not yet available — submission may still be evaluating"},
    },
)
async def get_score(
    submission_id: str,
    x_team_token: Annotated[str | None, Security(_team_token_scheme)] = None,
) -> ScoreResponse:
    """
    Return the aggregated score (average across all scenarios) plus a per-scenario breakdown.
    Available once evaluation completes for all scenarios.
    """
    async with get_pool().acquire() as db:
        await _authenticate_owner(db, submission_id, x_team_token)
        rows = await db.fetch(
            """SELECT sc.*, t.name AS team_name
               FROM scores sc
               JOIN submissions s ON sc.submission_id = s.id
               JOIN teams t ON s.team_id = t.id
               WHERE sc.submission_id=$1
               ORDER BY sc.scenario_id""",
            submission_id,
        )
        await _ensure_baselines(db)

    if not rows:
        raise HTTPException(404, "Score not yet available — submission may still be evaluating")

    def _avg(field: str) -> float:
        vals = [r[field] for r in rows if r[field] is not None]
        return sum(vals) / len(vals) if vals else 0.0

    def _avg_or_none(field: str) -> float | None:
        vals = [r[field] for r in rows if r[field] is not None]
        return sum(vals) / len(vals) if vals else None

    scenarios = [
        _scenario_score_response(row)
        for row in rows
    ]
    normalized_score = _aggregate_normalized_score(rows)

    return ScoreResponse(
        submission_id=str(rows[0]["submission_id"]),
        team_name=rows[0]["team_name"],
        final_score=normalized_score,
        raw_cost=_avg("final_score"),
        normalized_score=normalized_score,
        cost_breakdown={
            "fcas_revenue":       _avg("fcas_revenue"),
            "export_tariff":      _avg("export_tariff"),
            "import_tariff":      _avg("import_tariff"),
            "carbon_cost":        _avg("carbon_cost"),
            "diesel_fuel_cost":   _avg("diesel_fuel_cost"),
            "ramp_charge":        _avg("ramp_charge"),
            "blackout_penalty":   _avg("blackout_penalty"),
            "overvoltage_charge": _avg("overvoltage_charge"),
            "battery_wear":       _avg("battery_wear"),
            "peak_demand_charge": _avg("peak_demand_charge"),
        },
        component_scores={
            "cost":        _avg_or_none("cost_score"),
            "renewable":   _avg_or_none("renewable_score"),
            "stability":   _avg_or_none("stability_score"),
            "reliability": _avg_or_none("reliability_score"),
        },
        renewable_ratio=_avg_or_none("renewable_ratio"),
        scored_at=str(max(row["scored_at"] for row in rows)),
        scenarios=scenarios,
    )


class TeamSubmissionRow(BaseModel):
    submission_id: str
    strategy_name: str | None
    scenario_id: str | None        # last-scored scenario if any, else None while in flight
    status: str
    status_message: str | None
    submitted_at: str
    eval_finished_at: str | None
    raw_cost: float | None          # MIN(scores.final_score) for the submission
    normalized_score: float | None  # leaderboard points derived from raw_cost + baseline


@app.get(
    "/teams/{team_id}/submissions",
    response_model=list[TeamSubmissionRow],
    tags=["submissions"],
    summary="List the calling team's submissions (most recent first)",
    responses={
        401: {"description": "Missing X-Team-Token, or token does not match team_id"},
        403: {"description": "Team is deactivated"},
    },
)
async def list_team_submissions(
    team_id: str,
    limit: Annotated[int, Query(ge=1, le=100, description="Cap on rows returned")] = 25,
    x_team_token: Annotated[str | None, Security(_team_token_scheme)] = None,
) -> list[TeamSubmissionRow]:
    """
    Returns the team's recent submissions with status + raw cost + normalized score.

    Powers the "Recent submissions" panel on the portal. Token-gated to the
    requested team — a team can never see another team's submissions through
    this route. While a submission is mid-flight, `raw_cost` and
    `normalized_score` are `null`; once it reaches COMPLETED they are populated
    from the scores table.
    """
    async with get_pool().acquire() as db:
        # _authenticate covers: missing token, unknown team, inactive team,
        # token mismatch. Reusing it keeps the auth contract identical to
        # POST /submissions, so a team that can submit can also list.
        await _authenticate(db, x_team_token, team_id)
        rows = await db.fetch(
            """SELECT
                   s.id, s.strategy_name, s.status, s.status_message,
                   s.submitted_at, s.eval_finished_at,
                   (
                       SELECT MIN(sc.final_score) FROM scores sc
                       WHERE sc.submission_id = s.id
                   ) AS raw_cost,
                   -- Prefer the scenario_id stored at submit time (present for
                   -- in-flight rows too, so the portal's per-scenario attempt
                   -- count matches the cap). Fall back to the scored value for
                   -- historical rows predating the submissions.scenario_id column.
                   COALESCE(
                       s.scenario_id,
                       (
                           SELECT sc.scenario_id FROM scores sc
                           WHERE sc.submission_id = s.id
                           ORDER BY sc.scored_at DESC LIMIT 1
                       )
                   ) AS scenario_id
               FROM submissions s
               WHERE s.team_id = $1
               ORDER BY s.submitted_at DESC
               LIMIT $2""",
            team_id, limit,
        )
        # Pre-warm the baseline cache so _normalized_score reads fresh values
        # — organisers may have tweaked scenario_baselines during the event.
        await _ensure_baselines(db)

    out: list[TeamSubmissionRow] = []
    for r in rows:
        raw = float(r["raw_cost"]) if r["raw_cost"] is not None else None
        scenario = r["scenario_id"]
        normalized = (
            _normalized_score(scenario, raw) if (scenario and raw is not None) else None
        )
        out.append(
            TeamSubmissionRow(
                submission_id=str(r["id"]),
                strategy_name=r["strategy_name"],
                scenario_id=scenario,
                status=r["status"],
                status_message=r["status_message"],
                submitted_at=str(r["submitted_at"]),
                eval_finished_at=(
                    str(r["eval_finished_at"]) if r["eval_finished_at"] else None
                ),
                raw_cost=raw,
                normalized_score=normalized,
            )
        )
    return out


@app.get(
    "/leaderboard",
    response_model=list[LeaderboardEntry],
    tags=["leaderboard"],
    summary="Leaderboard snapshot",
)
async def get_leaderboard(limit: int = 50) -> list[LeaderboardEntry]:
    """Return the current ranked leaderboard (highest normalized points first). Public."""
    async with get_pool().acquire() as db:
        rows = await db.fetch(
            "SELECT * FROM leaderboard ORDER BY rank ASC LIMIT $1", limit
        )
    return [LeaderboardEntry(**{**dict(r), "scored_at": str(r["scored_at"])}) for r in rows]


_TERMINAL_STATUSES = frozenset({
    "COMPLETED", "VALIDATION_FAILED", "BUILD_FAILED",
    "EVAL_FAILED", "TIMEOUT", "DISQUALIFIED",
})


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


@app.get(
    "/submissions/{submission_id}/stream",
    tags=["submissions"],
    summary="Live submission status stream (SSE)",
    responses={
        200: {"content": {"text/event-stream": {}}, "description": "SSE stream of status and score events"},
        401: {"description": "Missing or invalid token"},
        403: {"description": "Token does not match submission owner"},
        404: {"description": "Submission not found"},
    },
)
async def stream_submission(
    submission_id: str,
    token: str | None = None,
) -> StreamingResponse:
    """
    Server-Sent Events stream. Emits `status` events every ~3 s until a terminal state is
    reached, then emits a final `score` event (if COMPLETED) and closes.

    Pass the team token as `?token=` — browser `EventSource` cannot set custom headers.

    **Events:**
    - `event: status` — `{submission_id, status, status_message, eval_finished_at}`
    - `event: score` — full score payload (only on COMPLETED)
    - `event: error` — fatal error, stream closes
    """
    async with get_pool().acquire() as db:
        await _authenticate_owner(db, submission_id, token)

    async def generator():
        pool = get_pool()
        while True:
            async with pool.acquire() as db:
                row = await db.fetchrow(
                    "SELECT * FROM submissions WHERE id=$1", submission_id
                )

            if not row:
                yield _sse("error", {"message": "Submission not found"})
                return

            yield _sse("status", {
                "submission_id":    str(row["id"]),
                "status":           row["status"],
                "status_message":   row["status_message"],
                "eval_finished_at": str(row["eval_finished_at"]) if row["eval_finished_at"] else None,
            })

            if row["status"] in _TERMINAL_STATUSES:
                if row["status"] == "COMPLETED":
                    async with pool.acquire() as db:
                        score_rows = await db.fetch(
                            """SELECT sc.*, t.name AS team_name
                               FROM scores sc
                               JOIN submissions s ON sc.submission_id = s.id
                               JOIN teams t ON s.team_id = t.id
                               WHERE sc.submission_id=$1
                               ORDER BY sc.scenario_id""",
                            submission_id,
                        )
                        await _ensure_baselines(db)
                    if score_rows:
                        def _avg(field):
                            vals = [r[field] for r in score_rows if r[field] is not None]
                            return sum(vals) / len(vals) if vals else 0.0
                        def _avg_n(field):
                            vals = [r[field] for r in score_rows if r[field] is not None]
                            return sum(vals) / len(vals) if vals else None
                        normalized_score = _aggregate_normalized_score(score_rows)
                        yield _sse("score", {
                            "submission_id": str(score_rows[0]["submission_id"]),
                            "team_name":     score_rows[0]["team_name"],
                            "final_score":   normalized_score,
                            "raw_cost":      _avg("final_score"),
                            "normalized_score": normalized_score,
                            "cost_breakdown": {
                                "fcas_revenue":       _avg("fcas_revenue"),
                                "export_tariff":      _avg("export_tariff"),
                                "import_tariff":      _avg("import_tariff"),
                                "carbon_cost":        _avg("carbon_cost"),
                                "diesel_fuel_cost":   _avg("diesel_fuel_cost"),
                                "ramp_charge":        _avg("ramp_charge"),
                                "blackout_penalty":   _avg("blackout_penalty"),
                                "overvoltage_charge": _avg("overvoltage_charge"),
                                "battery_wear":       _avg("battery_wear"),
                                "peak_demand_charge": _avg("peak_demand_charge"),
                            },
                            "component_scores": {
                                "cost":        _avg_n("cost_score"),
                                "renewable":   _avg_n("renewable_score"),
                                "stability":   _avg_n("stability_score"),
                                "reliability": _avg_n("reliability_score"),
                            },
                            "renewable_ratio": _avg_n("renewable_ratio"),
                            "scored_at": str(max(r["scored_at"] for r in score_rows)),
                            "scenarios": [
                                {
                                    "scenario_id": r["scenario_id"],
                                    "final_score": _normalized_score(r["scenario_id"], float(r["final_score"])),
                                    "raw_cost": float(r["final_score"]),
                                    "normalized_score": _normalized_score(r["scenario_id"], float(r["final_score"])),
                                }
                                for r in score_rows
                            ],
                        })
                return

            await asyncio.sleep(3)

    return StreamingResponse(generator(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


@app.get(
    "/leaderboard/stream",
    tags=["leaderboard"],
    summary="Live leaderboard stream (SSE)",
    responses={
        200: {"content": {"text/event-stream": {}}, "description": "SSE stream of leaderboard snapshots"},
    },
)
async def stream_leaderboard() -> StreamingResponse:
    """
    Server-Sent Events stream. Pushes the full leaderboard immediately on connect,
    then again on every `NOTIFY leaderboard_updated` from PostgreSQL (fired after each eval).
    Sends `: keepalive` comments every 15 s to prevent proxy timeouts. Public.

    **Events:**
    - `event: leaderboard` — list of `LeaderboardEntry` objects, ordered by rank
    """

    async def generator():
        conn: asyncpg.Connection = await asyncpg.connect(config.DATABASE_URL)
        queue: asyncio.Queue = asyncio.Queue()

        def _on_notify(conn, pid, channel, payload):
            queue.put_nowait("update")

        await conn.add_listener("leaderboard_updated", _on_notify)
        try:
            async def _fetch_leaderboard():
                rows = await conn.fetch(
                    "SELECT * FROM leaderboard ORDER BY rank ASC LIMIT 50"
                )
                return [
                    {**dict(r), "scored_at": str(r["scored_at"])}
                    for r in rows
                ]

            yield _sse("leaderboard", await _fetch_leaderboard())

            while True:
                try:
                    await asyncio.wait_for(queue.get(), timeout=15)
                    yield _sse("leaderboard", await _fetch_leaderboard())
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            await conn.remove_listener("leaderboard_updated", _on_notify)
            await conn.close()

    return StreamingResponse(generator(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


@app.post(
    "/submissions/{submission_id}/retry",
    response_model=RetryResponse,
    tags=["admin"],
    summary="Re-queue a failed submission",
    responses={
        400: {"description": "Invalid phase parameter"},
        401: {"description": "Missing or invalid X-Admin-Token"},
        404: {"description": "Submission not found"},
        409: {"description": "Submission is not in a retryable terminal state"},
    },
)
async def retry_submission(
    submission_id: str,
    phase: str = "build",
    x_admin_token: Annotated[str | None, Security(_admin_token_scheme)] = None,
) -> RetryResponse:
    """Re-queue a failed submission at the specified phase (`build` or `eval`). Admin only."""
    _authenticate_admin(x_admin_token)
    if phase not in ("build", "eval"):
        raise HTTPException(400, "phase must be 'build' or 'eval'")

    async with get_pool().acquire() as db:
        row = await db.fetchrow("SELECT * FROM submissions WHERE id=$1", submission_id)
        if not row:
            raise HTTPException(404, "Submission not found")

        terminal_ok = {"BUILD_FAILED", "EVAL_FAILED", "TIMEOUT"}
        if row["status"] not in terminal_ok:
            raise HTTPException(409, f"Cannot retry from status '{row['status']}'")

        mq = await aio_pika.connect_robust(config.RABBITMQ_URL)
        async with mq:
            ch = await mq.channel()
            if phase == "build":
                await db.execute(
                    "UPDATE submissions SET status='BUILD_QUEUED', build_attempts=build_attempts+1 WHERE id=$1",
                    submission_id,
                )
                await publish(config.QUEUE_BUILD, {
                    "submission_id":    submission_id,
                    "team_id":          str(row["team_id"]),
                    "zip_storage_key":  row["zip_storage_key"],
                    "requirements_hash": row["requirements_hash"],
                    "gpu_required":     row["gpu_required"],
                    "is_retry":         True,
                }, channel=ch)
            else:
                await db.execute(
                    "UPDATE submissions SET status='EVAL_QUEUED', eval_attempts=eval_attempts+1 WHERE id=$1",
                    submission_id,
                )
                await publish(config.QUEUE_EVALUATE, {
                    "submission_id":     submission_id,
                    "team_id":           str(row["team_id"]),
                    "image_ref":         row["image_ref"],
                    "zip_storage_key":   row["zip_storage_key"],
                    "gpu_required":      row["gpu_required"],
                    "estimated_vram_mb": row["estimated_vram_mb"],
                    "is_retry":          True,
                }, channel=ch)

    return RetryResponse(submission_id=submission_id, action=phase, message=f"Re-queued for {phase}.")


# =============================================================================
# Admin ops console — /admin/* + the HTML viewer at /admin
# =============================================================================
#
# Day-of operations endpoints, gated by X-Admin-Token (same scheme as /retry).
# Everything destructive cascades by hand because the schema lacks ON DELETE
# CASCADE on the team_id and submission_id columns of `scores` (only the
# *_artifacts tables cascade). After any change that affects what the public
# leaderboard shows, REFRESH MATERIALIZED VIEW CONCURRENTLY leaderboard + NOTIFY
# leaderboard_updated — otherwise the SSE-connected frontend keeps showing the
# stale ranking until the next successful eval.


class AdminTeamCreate(BaseModel):
    name: str
    email: str | None = None


class AdminTeamUpdate(BaseModel):
    name: str | None = None
    email: str | None = None
    is_active: bool | None = None


class AdminTeamCreated(BaseModel):
    id: str
    name: str
    token: str
    message: str


class AdminTeamRow(BaseModel):
    id: str
    name: str
    email: str | None
    is_active: bool
    created_at: str
    submission_count: int
    score_count: int
    leaderboard_score: float | None


class AdminSubmissionRow(BaseModel):
    id: str
    team_id: str
    team_name: str
    strategy_name: str | None
    scenario_id: str | None
    status: str
    status_message: str | None
    submitted_at: str
    eval_finished_at: str | None
    final_score: float | None       # raw cost (lower is better); historical name kept for compat
    normalized_score: float | None  # leaderboard points for `scenario_id`, computed via _normalized_score
    has_zip: bool


class AdminOk(BaseModel):
    ok: bool
    detail: str


async def _refresh_leaderboard(db: asyncpg.Connection) -> None:
    """Recompute the materialized view + notify SSE clients.

    Called after any admin mutation that affects what teams see on the public
    leaderboard. Uses CONCURRENTLY so readers aren't blocked (requires the
    unique `leaderboard_team_name_idx`, which the schema creates).
    """
    await db.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY leaderboard")
    await db.execute("NOTIFY leaderboard_updated")


@app.get(
    "/admin/teams",
    response_model=list[AdminTeamRow],
    tags=["admin"],
    summary="List all teams (admin)",
    responses={401: {"description": "Missing or invalid X-Admin-Token"}},
)
async def admin_list_teams(
    x_admin_token: Annotated[str | None, Security(_admin_token_scheme)] = None,
) -> list[AdminTeamRow]:
    """Every team — active or not — with submission/score counts and current leaderboard total."""
    _authenticate_admin(x_admin_token)
    async with get_pool().acquire() as db:
        rows = await db.fetch(
            """SELECT
                   t.id, t.name, t.email, t.is_active, t.created_at,
                   COALESCE(s_counts.n, 0) AS submission_count,
                   COALESCE(sc_counts.n, 0) AS score_count,
                   lb.final_score AS leaderboard_score
               FROM teams t
               LEFT JOIN (
                   SELECT team_id, COUNT(*) AS n FROM submissions GROUP BY team_id
               ) s_counts ON s_counts.team_id = t.id
               LEFT JOIN (
                   SELECT team_id, COUNT(*) AS n FROM scores GROUP BY team_id
               ) sc_counts ON sc_counts.team_id = t.id
               LEFT JOIN leaderboard lb ON lb.team_name = t.name
               ORDER BY t.created_at DESC"""
        )
    return [
        AdminTeamRow(
            id=str(r["id"]),
            name=r["name"],
            email=r["email"],
            is_active=r["is_active"],
            created_at=str(r["created_at"]),
            submission_count=r["submission_count"],
            score_count=r["score_count"],
            leaderboard_score=(
                float(r["leaderboard_score"]) if r["leaderboard_score"] is not None else None
            ),
        )
        for r in rows
    ]


@app.post(
    "/admin/teams",
    response_model=AdminTeamCreated,
    status_code=status.HTTP_201_CREATED,
    tags=["admin"],
    summary="Create a team (admin)",
    responses={
        401: {"description": "Missing or invalid X-Admin-Token"},
        409: {"description": "Team name already taken"},
    },
)
async def admin_create_team(
    body: AdminTeamCreate,
    x_admin_token: Annotated[str | None, Security(_admin_token_scheme)] = None,
) -> AdminTeamCreated:
    """Generate a fresh team + token. The plaintext token is returned once — copy it now."""
    _authenticate_admin(x_admin_token)
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "name is required")

    # Mirror the existing auth contract: gateway compares plaintext token to
    # `teams.token_hash` (see _authenticate). The column name is legacy — values
    # are stored in plaintext today. If the project moves to bcrypt later this
    # is the one place to update alongside _authenticate.
    token = secrets.token_urlsafe(24)
    team_id = str(uuid.uuid4())
    async with get_pool().acquire() as db:
        try:
            await db.execute(
                """INSERT INTO teams (id, name, token_hash, email, is_active)
                   VALUES ($1, $2, $3, $4, true)""",
                team_id, name, token, body.email,
            )
        except asyncpg.UniqueViolationError:
            raise HTTPException(409, f"Team name '{name}' is already taken")

    return AdminTeamCreated(
        id=team_id,
        name=name,
        token=token,
        message="Save this token now — it cannot be retrieved later.",
    )


@app.patch(
    "/admin/teams/{team_id}",
    response_model=AdminOk,
    tags=["admin"],
    summary="Update team (rename / set email / activate / deactivate)",
    responses={
        401: {"description": "Missing or invalid X-Admin-Token"},
        404: {"description": "Team not found"},
        409: {"description": "Team name already taken"},
    },
)
async def admin_update_team(
    team_id: str,
    body: AdminTeamUpdate,
    x_admin_token: Annotated[str | None, Security(_admin_token_scheme)] = None,
) -> AdminOk:
    """Partial update. Use `is_active=false` to soft-disable a team (blocks new submissions, keeps history)."""
    _authenticate_admin(x_admin_token)
    fields: dict[str, Any] = {}
    if body.name is not None:
        fields["name"] = body.name.strip()
    if body.email is not None:
        fields["email"] = body.email
    if body.is_active is not None:
        fields["is_active"] = body.is_active
    if not fields:
        raise HTTPException(400, "Nothing to update")

    set_clause = ", ".join(f"{k} = ${i+2}" for i, k in enumerate(fields))
    values = list(fields.values())

    async with get_pool().acquire() as db:
        try:
            result = await db.execute(
                f"UPDATE teams SET {set_clause} WHERE id = $1", team_id, *values
            )
        except asyncpg.UniqueViolationError:
            raise HTTPException(409, "Team name already taken")
        if result.endswith(" 0"):
            raise HTTPException(404, "Team not found")
    return AdminOk(ok=True, detail=f"Updated team {team_id}.")


@app.delete(
    "/admin/teams/{team_id}",
    response_model=AdminOk,
    tags=["admin"],
    summary="Hard-delete a team and all their submissions/scores",
    responses={
        400: {"description": "Confirmation phrase missing or didn't match team name"},
        401: {"description": "Missing or invalid X-Admin-Token"},
        404: {"description": "Team not found"},
    },
)
async def admin_delete_team(
    team_id: str,
    confirm: Annotated[str, Query(description="Must equal the team's exact name. Prevents fat-finger deletes.")],
    x_admin_token: Annotated[str | None, Security(_admin_token_scheme)] = None,
) -> AdminOk:
    """
    Hard delete. Cascades scores → submissions → artifacts and refreshes the leaderboard.
    Prefer PATCH `is_active=false` unless you specifically want to erase history.
    """
    _authenticate_admin(x_admin_token)
    async with get_pool().acquire() as db:
        row = await db.fetchrow("SELECT name FROM teams WHERE id = $1", team_id)
        if not row:
            raise HTTPException(404, "Team not found")
        if confirm != row["name"]:
            raise HTTPException(
                400,
                f"Confirmation mismatch — pass ?confirm=<exact team name> to proceed.",
            )

        async with db.transaction():
            # Order matters: scores → submissions (artifacts cascade) → teams.
            await db.execute("DELETE FROM scores WHERE team_id = $1", team_id)
            await db.execute("DELETE FROM submissions WHERE team_id = $1", team_id)
            await db.execute("DELETE FROM teams WHERE id = $1", team_id)
        await _refresh_leaderboard(db)

    return AdminOk(ok=True, detail=f"Deleted team '{row['name']}' and all their history.")


@app.get(
    "/admin/submissions",
    response_model=list[AdminSubmissionRow],
    tags=["admin"],
    summary="List submissions across all teams (admin)",
    responses={401: {"description": "Missing or invalid X-Admin-Token"}},
)
async def admin_list_submissions(
    team_id: Annotated[str | None, Query(description="Filter by team UUID")] = None,
    scenario_id: Annotated[str | None, Query(description="Filter by scenario, matched via the scores table")] = None,
    status_filter: Annotated[str | None, Query(alias="status", description="Filter by submission status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    x_admin_token: Annotated[str | None, Security(_admin_token_scheme)] = None,
) -> list[AdminSubmissionRow]:
    """Most-recent submissions first. The `final_score` column is the best raw cost recorded against the filter scenario (or any scenario if no filter)."""
    _authenticate_admin(x_admin_token)
    # Build the WHERE incrementally so each filter becomes a positional $N.
    # When scenario_id is set we reuse its placeholder inside the correlated
    # subquery that computes the per-scenario best cost; that's why we track
    # `scenario_param_idx` instead of letting Python build the string opaquely.
    clauses: list[str] = []
    params: list[Any] = []
    scenario_param_idx: int | None = None

    if team_id:
        params.append(team_id)
        clauses.append(f"s.team_id = ${len(params)}")
    if status_filter:
        params.append(status_filter)
        clauses.append(f"s.status = ${len(params)}")
    if scenario_id:
        params.append(scenario_id)
        scenario_param_idx = len(params)
        clauses.append(
            f"EXISTS (SELECT 1 FROM scores sc2 "
            f"WHERE sc2.submission_id = s.id AND sc2.scenario_id = ${scenario_param_idx})"
        )

    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    limit_idx = len(params)

    # Best raw cost = lowest `final_score`. If filtering by scenario, restrict
    # the subquery to that scenario so the column matches the filter.
    score_filter = (
        f"AND sc.scenario_id = ${scenario_param_idx}" if scenario_param_idx else ""
    )

    query = f"""
        SELECT
            s.id, s.team_id, s.strategy_name, s.status, s.status_message,
            s.submitted_at, s.eval_finished_at,
            t.name AS team_name,
            (
                SELECT MIN(sc.final_score) FROM scores sc
                WHERE sc.submission_id = s.id {score_filter}
            ) AS final_score,
            (
                SELECT sc.scenario_id FROM scores sc
                WHERE sc.submission_id = s.id
                ORDER BY sc.scored_at DESC LIMIT 1
            ) AS scenario_id,
            (sa.submission_id IS NOT NULL) AS has_zip
        FROM submissions s
        JOIN teams t ON t.id = s.team_id
        LEFT JOIN submission_artifacts sa ON sa.submission_id = s.id
        {where_sql}
        ORDER BY s.submitted_at DESC
        LIMIT ${limit_idx}
    """
    async with get_pool().acquire() as db:
        rows = await db.fetch(query, *params)
        # Refresh the in-process baseline cache so the normalized score reflects
        # any organiser-edited baseline rows. _ensure_baselines is TTL-guarded
        # (~30 s) so it's cheap to call on every list request.
        await _ensure_baselines(db)

    def _norm(scenario_id: str | None, raw: Any) -> float | None:
        if scenario_id is None or raw is None:
            return None
        return _normalized_score(scenario_id, float(raw))

    return [
        AdminSubmissionRow(
            id=str(r["id"]),
            team_id=str(r["team_id"]),
            team_name=r["team_name"],
            strategy_name=r["strategy_name"],
            scenario_id=r["scenario_id"],
            status=r["status"],
            status_message=r["status_message"],
            submitted_at=str(r["submitted_at"]),
            eval_finished_at=str(r["eval_finished_at"]) if r["eval_finished_at"] else None,
            final_score=float(r["final_score"]) if r["final_score"] is not None else None,
            normalized_score=_norm(r["scenario_id"], r["final_score"]),
            has_zip=bool(r["has_zip"]),
        )
        for r in rows
    ]


@app.get(
    "/admin/submissions/{submission_id}/zip",
    tags=["admin"],
    summary="Download the raw submitted ZIP",
    responses={
        401: {"description": "Missing or invalid X-Admin-Token"},
        404: {"description": "Submission or artifact not found"},
    },
)
async def admin_get_submission_zip(
    submission_id: str,
    x_admin_token: Annotated[str | None, Security(_admin_token_scheme)] = None,
) -> Response:
    """Stream the original zip back. Useful for diffing against another team's submission or local reproduction."""
    _authenticate_admin(x_admin_token)
    async with get_pool().acquire() as db:
        row = await db.fetchrow(
            """SELECT sa.zip_data, s.strategy_name
               FROM submission_artifacts sa
               JOIN submissions s ON s.id = sa.submission_id
               WHERE sa.submission_id = $1""",
            submission_id,
        )
    if not row:
        raise HTTPException(404, "Submission ZIP not found")
    fname = (row["strategy_name"] or "submission").replace("/", "_")
    return Response(
        content=bytes(row["zip_data"]),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{fname}-{submission_id[:8]}.zip"'},
    )


@app.get(
    "/admin/submissions/{submission_id}/source",
    tags=["admin"],
    summary="Fetch the submitted controller source as plain text",
    responses={
        401: {"description": "Missing or invalid X-Admin-Token"},
        404: {"description": "Submission or controller file not found"},
    },
)
async def admin_get_submission_source(
    submission_id: str,
    x_admin_token: Annotated[str | None, Security(_admin_token_scheme)] = None,
) -> Response:
    """Returns the entrypoint .py (per metadata.json) inline. Used by the admin page's code viewer."""
    _authenticate_admin(x_admin_token)
    async with get_pool().acquire() as db:
        row = await db.fetchrow(
            """SELECT sa.zip_data, s.entrypoint
               FROM submission_artifacts sa
               JOIN submissions s ON s.id = sa.submission_id
               WHERE sa.submission_id = $1""",
            submission_id,
        )
    if not row:
        raise HTTPException(404, "Submission ZIP not found")

    entrypoint = row["entrypoint"] or "strategy.py"
    try:
        with zipfile.ZipFile(io.BytesIO(bytes(row["zip_data"]))) as zf:
            try:
                src = zf.read(entrypoint).decode("utf-8", errors="replace")
            except KeyError:
                raise HTTPException(404, f"Entrypoint '{entrypoint}' not found in ZIP")
    except zipfile.BadZipFile:
        raise HTTPException(500, "Stored ZIP is corrupted")

    return Response(content=src, media_type="text/plain; charset=utf-8")


@app.delete(
    "/admin/submissions/{submission_id}",
    response_model=AdminOk,
    tags=["admin"],
    summary="Delete a submission and refresh the leaderboard",
    responses={
        401: {"description": "Missing or invalid X-Admin-Token"},
        404: {"description": "Submission not found"},
    },
)
async def admin_delete_submission(
    submission_id: str,
    x_admin_token: Annotated[str | None, Security(_admin_token_scheme)] = None,
) -> AdminOk:
    """
    Delete one submission, its score rows, and its artifacts. Refreshes the leaderboard.

    Side effects that free the team to submit again:
    - Cooldown / daily-cap / in-flight checks recompute from `submissions` row counts.
    - Scenario cap is `count(submissions)` per (team, scenario) over non-free states
      (see `_enforce_scenario_cap`) — deleting the submission ROW is what drops the count
      and hands the attempt back. The scores row is removed too, but the cap no longer
      reads it, so a soft-delete that kept the submissions row would NOT free the attempt.
    - 24-hr duplicate guard scans `submissions.source_hash` within 24 h — gone with the row.
    """
    _authenticate_admin(x_admin_token)
    async with get_pool().acquire() as db:
        row = await db.fetchrow("SELECT id FROM submissions WHERE id = $1", submission_id)
        if not row:
            raise HTTPException(404, "Submission not found")
        async with db.transaction():
            # scores has no ON DELETE CASCADE; delete it first to clear the FK.
            await db.execute("DELETE FROM scores WHERE submission_id = $1", submission_id)
            # submission_artifacts + submission_eval_artifacts cascade automatically.
            await db.execute("DELETE FROM submissions WHERE id = $1", submission_id)
        await _refresh_leaderboard(db)
    return AdminOk(ok=True, detail=f"Deleted submission {submission_id} and refreshed leaderboard.")


@app.post(
    "/admin/leaderboard/refresh",
    response_model=AdminOk,
    tags=["admin"],
    summary="Force-refresh the leaderboard materialized view",
    responses={401: {"description": "Missing or invalid X-Admin-Token"}},
)
async def admin_refresh_leaderboard(
    x_admin_token: Annotated[str | None, Security(_admin_token_scheme)] = None,
) -> AdminOk:
    """Use this after any out-of-band DB tweak (e.g. updating `scenario_baselines`)."""
    _authenticate_admin(x_admin_token)
    async with get_pool().acquire() as db:
        await _refresh_leaderboard(db)
    return AdminOk(ok=True, detail="Leaderboard refreshed.")


@app.get(
    "/admin",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def admin_console() -> HTMLResponse:
    """Static admin console — keep the page logic out of any other origin.

    Held inline rather than mounted via StaticFiles so we don't need a separate
    Dockerfile COPY or volume mount; one self-contained HTML payload is shipped
    with the gateway binary itself.
    """
    return HTMLResponse(content=_ADMIN_HTML)


_ADMIN_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>WTH Admin</title>
<style>
  :root {
    --bg:#0f1419; --panel:#1a2129; --panel-2:#222b35;
    --fg:#e6e9ed; --muted:#9aa3ad; --line:#2c3540;
    --accent:#9fe870; --warn:#f4b740; --danger:#df5047; --ok:#3ec07a;
  }
  *{box-sizing:border-box}
  body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg);line-height:1.45}
  header{background:var(--panel);border-bottom:1px solid var(--line);padding:14px 22px;display:flex;align-items:center;gap:16px;flex-wrap:wrap}
  header h1{margin:0;font-size:18px;font-weight:700;letter-spacing:.02em}
  header .right{margin-left:auto;display:flex;gap:10px;align-items:center;flex-wrap:wrap}
  input,select,button,textarea{font:inherit;color:var(--fg);background:var(--panel-2);border:1px solid var(--line);border-radius:6px;padding:7px 10px}
  input:focus,select:focus,textarea:focus{outline:none;border-color:var(--accent)}
  button{cursor:pointer;background:var(--panel-2)}
  button.primary{background:var(--accent);color:#0a0f0c;border-color:var(--accent);font-weight:600}
  button.danger{background:transparent;color:var(--danger);border-color:var(--danger)}
  button.warn{background:transparent;color:var(--warn);border-color:var(--warn)}
  button:hover{filter:brightness(1.1)}
  nav{display:flex;gap:2px;background:var(--panel);padding:0 22px;border-bottom:1px solid var(--line)}
  nav button{border:0;background:transparent;color:var(--muted);padding:12px 14px;border-bottom:2px solid transparent;border-radius:0}
  nav button.active{color:var(--fg);border-bottom-color:var(--accent)}
  main{padding:22px;max-width:1400px;margin:0 auto}
  .panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:18px;margin-bottom:18px}
  .panel h2{margin:0 0 14px;font-size:15px;font-weight:600;color:var(--muted);text-transform:uppercase;letter-spacing:.06em}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}
  th{color:var(--muted);font-weight:600;font-size:11px;letter-spacing:.08em;text-transform:uppercase}
  tr:hover{background:var(--panel-2)}
  .row-actions{display:flex;gap:6px;flex-wrap:wrap}
  .row-actions button{padding:4px 8px;font-size:12px}
  .pill{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600}
  .pill.ok{background:rgba(62,192,122,.15);color:var(--ok)}
  .pill.warn{background:rgba(244,183,64,.15);color:var(--warn)}
  .pill.bad{background:rgba(223,80,71,.15);color:var(--danger)}
  .pill.mute{background:var(--panel-2);color:var(--muted)}
  .toast{position:fixed;right:22px;bottom:22px;max-width:380px;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px 14px;box-shadow:0 8px 24px rgba(0,0,0,.4)}
  .toast.ok{border-left:3px solid var(--ok)}
  .toast.err{border-left:3px solid var(--danger)}
  .form-row{display:flex;gap:10px;flex-wrap:wrap;align-items:end;margin-bottom:8px}
  .form-row label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted)}
  pre{background:#0a0f14;border:1px solid var(--line);border-radius:8px;padding:14px;overflow:auto;max-height:60vh;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12.5px;line-height:1.55;color:#d4d4d4}
  .modal-bg{position:fixed;inset:0;background:rgba(0,0,0,.55);display:flex;align-items:center;justify-content:center;padding:20px;z-index:10}
  .modal{background:var(--panel);border:1px solid var(--line);border-radius:12px;width:min(900px,100%);max-height:90vh;display:flex;flex-direction:column}
  .modal header{background:transparent;border:0;padding:16px 20px;border-bottom:1px solid var(--line)}
  .modal .body{padding:18px 20px;overflow:auto}
  .modal footer{padding:14px 20px;border-top:1px solid var(--line);display:flex;justify-content:flex-end;gap:10px}
  code.mono{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;color:var(--accent);user-select:all}
  .muted{color:var(--muted)}
  .empty{color:var(--muted);text-align:center;padding:30px;font-style:italic}
</style>
</head>
<body>
<header>
  <h1>Watt The Hack — Admin</h1>
  <div class="right">
    <input id="token" type="password" placeholder="X-Admin-Token" size="34" />
    <button id="save-token">Save token</button>
    <button id="refresh-all">Reload</button>
  </div>
</header>
<nav>
  <button data-tab="teams" class="active">Teams</button>
  <button data-tab="submissions">Submissions</button>
  <button data-tab="leaderboard">Leaderboard</button>
</nav>

<main>
  <section id="tab-teams">
    <div class="panel">
      <h2>Create team</h2>
      <div class="form-row">
        <label>Team name <input id="new-team-name" placeholder="e.g. Watt Watchers" /></label>
        <label>Email (optional) <input id="new-team-email" placeholder="team@example.com" /></label>
        <button class="primary" id="create-team-btn">Create team</button>
      </div>
      <div class="muted" style="font-size:12px">The plaintext token is shown once on success — copy it before closing the dialog.</div>
    </div>

    <div class="panel">
      <h2>Teams</h2>
      <table id="teams-table">
        <thead><tr>
          <th>Name</th><th>Email</th><th>Status</th><th>Submissions</th><th>Scores</th>
          <th>Leaderboard pts</th><th>Created</th><th>Actions</th>
        </tr></thead>
        <tbody><tr><td class="empty" colspan="8">Loading…</td></tr></tbody>
      </table>
    </div>
  </section>

  <section id="tab-submissions" hidden>
    <div class="panel">
      <h2>Filter submissions</h2>
      <div class="form-row">
        <label>Team ID <input id="filter-team" placeholder="(any)" /></label>
        <label>Scenario <input id="filter-scenario" placeholder="(any)" /></label>
        <label>Status <input id="filter-status" placeholder="(any) e.g. COMPLETED" /></label>
        <button id="apply-filter">Apply</button>
        <button id="clear-filter">Clear</button>
      </div>
    </div>
    <div class="panel">
      <h2>Submissions</h2>
      <table id="subs-table">
        <thead><tr>
          <th>Submitted</th><th>Team</th><th>Strategy</th><th>Scenario</th>
          <th>Status</th><th>Raw cost</th><th>Points</th><th>Actions</th>
        </tr></thead>
        <tbody><tr><td class="empty" colspan="8">Loading…</td></tr></tbody>
      </table>
    </div>
  </section>

  <section id="tab-leaderboard" hidden>
    <div class="panel">
      <h2>Live leaderboard</h2>
      <div class="form-row">
        <button class="primary" id="refresh-lb">Force refresh</button>
        <span class="muted" style="font-size:12px">Re-runs <code class="mono">REFRESH MATERIALIZED VIEW</code> + notifies SSE clients.</span>
      </div>
      <table id="lb-table">
        <thead><tr>
          <th>Rank</th><th>Team</th><th>Final score</th><th>Scored at</th>
        </tr></thead>
        <tbody><tr><td class="empty" colspan="4">Loading…</td></tr></tbody>
      </table>
    </div>
  </section>
</main>

<div id="modal-root"></div>
<div id="toast-root"></div>

<script>
const $ = (sel, root=document) => root.querySelector(sel);
const $$ = (sel, root=document) => Array.from(root.querySelectorAll(sel));

// ── Token handling ──────────────────────────────────────────────────────────
const TOKEN_KEY = "wth_admin_token";
$("#token").value = localStorage.getItem(TOKEN_KEY) || "";
$("#save-token").onclick = () => {
  localStorage.setItem(TOKEN_KEY, $("#token").value.trim());
  toast("Token saved (browser localStorage).", "ok");
  reloadAll();
};

function adminToken() {
  return $("#token").value.trim() || localStorage.getItem(TOKEN_KEY) || "";
}

async function api(path, opts={}) {
  const headers = Object.assign({"X-Admin-Token": adminToken()}, opts.headers || {});
  if (opts.body && !(opts.body instanceof FormData) && typeof opts.body !== "string") {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(opts.body);
  }
  const res = await fetch(path, Object.assign({}, opts, {headers}));
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch {}
    throw new Error(`${res.status}: ${detail}`);
  }
  const ct = res.headers.get("Content-Type") || "";
  if (ct.includes("application/json")) return res.json();
  if (ct.startsWith("text/")) return res.text();
  return res.blob();
}

// ── Toasts ──────────────────────────────────────────────────────────────────
function toast(msg, kind="ok") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  $("#toast-root").appendChild(el);
  setTimeout(() => el.remove(), 4500);
}

// ── Modal ───────────────────────────────────────────────────────────────────
function modal({title, body, footer}) {
  const bg = document.createElement("div");
  bg.className = "modal-bg";
  bg.innerHTML = `
    <div class="modal">
      <header><strong>${title}</strong></header>
      <div class="body"></div>
      <footer></footer>
    </div>`;
  $(".body", bg).append(body);
  if (footer) $("footer", bg).append(...footer);
  bg.addEventListener("click", (e) => { if (e.target === bg) bg.remove(); });
  $("#modal-root").appendChild(bg);
  return bg;
}

// ── Tabs ────────────────────────────────────────────────────────────────────
$$("nav button").forEach(btn => btn.onclick = () => {
  $$("nav button").forEach(b => b.classList.toggle("active", b === btn));
  ["teams","submissions","leaderboard"].forEach(t => {
    $(`#tab-${t}`).hidden = (t !== btn.dataset.tab);
  });
  if (btn.dataset.tab === "submissions") loadSubmissions();
  if (btn.dataset.tab === "leaderboard") loadLeaderboard();
});

// ── Teams ───────────────────────────────────────────────────────────────────
function fmtScore(v) { return v == null ? "—" : Number(v).toFixed(1); }
function fmtDate(iso) {
  if (!iso) return "—";
  return new Date(iso).toLocaleString();
}

async function loadTeams() {
  const tbody = $("#teams-table tbody");
  tbody.innerHTML = `<tr><td class="empty" colspan="8">Loading…</td></tr>`;
  try {
    const teams = await api("/admin/teams");
    if (!teams.length) { tbody.innerHTML = `<tr><td class="empty" colspan="8">No teams yet.</td></tr>`; return; }
    tbody.innerHTML = "";
    for (const t of teams) {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td><div>${escapeHTML(t.name)}</div><div class="muted" style="font-size:11px"><code class="mono">${t.id}</code></div></td>
        <td>${escapeHTML(t.email || "—")}</td>
        <td>${t.is_active
              ? '<span class="pill ok">Active</span>'
              : '<span class="pill mute">Inactive</span>'}</td>
        <td>${t.submission_count}</td>
        <td>${t.score_count}</td>
        <td>${fmtScore(t.leaderboard_score)}</td>
        <td class="muted">${fmtDate(t.created_at)}</td>
        <td><div class="row-actions">
          ${t.is_active
            ? `<button class="warn" data-action="deactivate">Deactivate</button>`
            : `<button data-action="activate">Activate</button>`}
          <button data-action="rename">Rename</button>
          <button class="danger" data-action="delete">Delete</button>
        </div></td>`;
      tr.querySelector('[data-action="deactivate"]')?.addEventListener("click", () => setActive(t, false));
      tr.querySelector('[data-action="activate"]')?.addEventListener("click", () => setActive(t, true));
      tr.querySelector('[data-action="rename"]').onclick = () => renameTeam(t);
      tr.querySelector('[data-action="delete"]').onclick = () => deleteTeam(t);
      tbody.appendChild(tr);
    }
  } catch (err) {
    tbody.innerHTML = `<tr><td class="empty" colspan="8">${escapeHTML(err.message)}</td></tr>`;
  }
}

async function setActive(t, active) {
  try {
    await api(`/admin/teams/${t.id}`, {method:"PATCH", body:{is_active: active}});
    toast(`${active ? "Activated" : "Deactivated"} ${t.name}.`, "ok");
    loadTeams();
  } catch (err) { toast(err.message, "err"); }
}

async function renameTeam(t) {
  const name = prompt(`Rename ${t.name} to:`, t.name);
  if (!name || name === t.name) return;
  try {
    await api(`/admin/teams/${t.id}`, {method:"PATCH", body:{name}});
    toast(`Renamed.`, "ok");
    loadTeams();
  } catch (err) { toast(err.message, "err"); }
}

async function deleteTeam(t) {
  const phrase = prompt(
    `Type the team name to permanently delete "${t.name}" and ALL their submissions + scores:\n\n` +
    `(Prefer "Deactivate" unless you truly want to erase history.)`
  );
  if (phrase === null) return;
  if (phrase !== t.name) { toast(`Confirmation didn't match "${t.name}".`, "err"); return; }
  try {
    await api(`/admin/teams/${t.id}?confirm=${encodeURIComponent(t.name)}`, {method:"DELETE"});
    toast(`Deleted ${t.name}.`, "ok");
    loadTeams();
  } catch (err) { toast(err.message, "err"); }
}

$("#create-team-btn").onclick = async () => {
  const name = $("#new-team-name").value.trim();
  const email = $("#new-team-email").value.trim() || null;
  if (!name) { toast("Team name required.", "err"); return; }
  try {
    const created = await api("/admin/teams", {method:"POST", body:{name, email}});
    showCreatedToken(created);
    $("#new-team-name").value = "";
    $("#new-team-email").value = "";
    loadTeams();
  } catch (err) { toast(err.message, "err"); }
};

function showCreatedToken(created) {
  const body = document.createElement("div");
  body.innerHTML = `
    <p><strong>${escapeHTML(created.name)}</strong> was created. Copy the token now — it is not stored anywhere retrievable:</p>
    <pre style="user-select:all">${escapeHTML(created.token)}</pre>
    <p class="muted" style="font-size:12px">Team ID: <code class="mono">${created.id}</code></p>`;
  const closeBtn = document.createElement("button");
  closeBtn.className = "primary"; closeBtn.textContent = "I've copied it";
  const copyBtn = document.createElement("button");
  copyBtn.textContent = "Copy to clipboard";
  copyBtn.onclick = async () => {
    await navigator.clipboard.writeText(`Team ID: ${created.id}\nToken: ${created.token}`);
    toast("Copied.", "ok");
  };
  const m = modal({title:"Team token (shown once)", body, footer:[copyBtn, closeBtn]});
  closeBtn.onclick = () => m.remove();
}

// ── Submissions ─────────────────────────────────────────────────────────────
async function loadSubmissions() {
  const tbody = $("#subs-table tbody");
  tbody.innerHTML = `<tr><td class="empty" colspan="8">Loading…</td></tr>`;
  const params = new URLSearchParams();
  const tid = $("#filter-team").value.trim();
  const sc = $("#filter-scenario").value.trim();
  const st = $("#filter-status").value.trim();
  if (tid) params.set("team_id", tid);
  if (sc) params.set("scenario_id", sc);
  if (st) params.set("status", st);
  try {
    const rows = await api(`/admin/submissions?${params}`);
    if (!rows.length) { tbody.innerHTML = `<tr><td class="empty" colspan="8">No submissions match.</td></tr>`; return; }
    tbody.innerHTML = "";
    for (const r of rows) {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${fmtDate(r.submitted_at)}</td>
        <td><div>${escapeHTML(r.team_name)}</div><div class="muted" style="font-size:11px"><code class="mono">${r.team_id}</code></div></td>
        <td>${escapeHTML(r.strategy_name || "—")}</td>
        <td>${escapeHTML(r.scenario_id || "—")}</td>
        <td>${renderStatus(r.status)}${r.status_message ? `<div class="muted" style="font-size:11px">${escapeHTML(r.status_message)}</div>` : ""}</td>
        <td>${fmtScore(r.final_score)}</td>
        <td>${fmtScore(r.normalized_score)}</td>
        <td><div class="row-actions">
          <button data-action="view">View code</button>
          <button data-action="zip">Download .zip</button>
          <button class="danger" data-action="delete">Delete</button>
        </div></td>`;
      tr.querySelector('[data-action="view"]').onclick = () => viewSource(r);
      tr.querySelector('[data-action="zip"]').onclick = () => downloadZip(r);
      tr.querySelector('[data-action="delete"]').onclick = () => deleteSubmission(r);
      tbody.appendChild(tr);
    }
  } catch (err) {
    tbody.innerHTML = `<tr><td class="empty" colspan="8">${escapeHTML(err.message)}</td></tr>`;
  }
}

function renderStatus(s) {
  if (s === "COMPLETED") return '<span class="pill ok">COMPLETED</span>';
  if (["BUILD_FAILED","EVAL_FAILED","VALIDATION_FAILED","TIMEOUT","DISQUALIFIED"].includes(s))
    return `<span class="pill bad">${s}</span>`;
  if (["BUILDING","EVALUATING","BUILD_QUEUED","EVAL_QUEUED","SUBMITTED"].includes(s))
    return `<span class="pill warn">${s}</span>`;
  return `<span class="pill mute">${s}</span>`;
}

async function viewSource(r) {
  try {
    const src = await api(`/admin/submissions/${r.id}/source`);
    const body = document.createElement("div");
    body.innerHTML = `
      <p class="muted" style="font-size:12px">
        <strong>${escapeHTML(r.team_name)}</strong> · ${escapeHTML(r.strategy_name || "—")} ·
        scenario <code class="mono">${escapeHTML(r.scenario_id || "—")}</code>
      </p>
      <pre>${escapeHTML(src)}</pre>`;
    const dl = document.createElement("button");
    dl.textContent = "Download .zip"; dl.onclick = () => downloadZip(r);
    const close = document.createElement("button");
    close.className = "primary"; close.textContent = "Close";
    const m = modal({title: `Submission ${r.id.slice(0,8)}…`, body, footer:[dl, close]});
    close.onclick = () => m.remove();
  } catch (err) { toast(err.message, "err"); }
}

async function downloadZip(r) {
  try {
    const blob = await api(`/admin/submissions/${r.id}/zip`);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = `${(r.strategy_name||"submission")}-${r.id.slice(0,8)}.zip`;
    document.body.appendChild(a); a.click(); a.remove();
    URL.revokeObjectURL(url);
  } catch (err) { toast(err.message, "err"); }
}

async function deleteSubmission(r) {
  const ok = confirm(
    `Delete submission from ${r.team_name} (${r.strategy_name||"—"})?\n\n` +
    `This removes it from the leaderboard and frees the team to submit again.`
  );
  if (!ok) return;
  try {
    await api(`/admin/submissions/${r.id}`, {method:"DELETE"});
    toast(`Deleted submission. Leaderboard refreshed.`, "ok");
    loadSubmissions();
  } catch (err) { toast(err.message, "err"); }
}

$("#apply-filter").onclick = loadSubmissions;
$("#clear-filter").onclick = () => {
  ["filter-team","filter-scenario","filter-status"].forEach(id => $("#" + id).value = "");
  loadSubmissions();
};

// ── Leaderboard ─────────────────────────────────────────────────────────────
async function loadLeaderboard() {
  const tbody = $("#lb-table tbody");
  tbody.innerHTML = `<tr><td class="empty" colspan="4">Loading…</td></tr>`;
  try {
    const rows = await fetch("/leaderboard").then(r => r.json());
    if (!rows.length) { tbody.innerHTML = `<tr><td class="empty" colspan="4">Empty.</td></tr>`; return; }
    tbody.innerHTML = "";
    for (const r of rows) {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${r.rank}</td>
        <td>${escapeHTML(r.team_name)}</td>
        <td>${fmtScore(r.final_score)}</td>
        <td class="muted">${fmtDate(r.scored_at)}</td>`;
      tbody.appendChild(tr);
    }
  } catch (err) {
    tbody.innerHTML = `<tr><td class="empty" colspan="4">${escapeHTML(err.message)}</td></tr>`;
  }
}

$("#refresh-lb").onclick = async () => {
  try {
    await api("/admin/leaderboard/refresh", {method:"POST"});
    toast("Leaderboard refreshed.", "ok");
    loadLeaderboard();
  } catch (err) { toast(err.message, "err"); }
};

// ── Helpers ─────────────────────────────────────────────────────────────────
function escapeHTML(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
}
function reloadAll() {
  loadTeams();
  if (!$("#tab-submissions").hidden) loadSubmissions();
  if (!$("#tab-leaderboard").hidden) loadLeaderboard();
}
$("#refresh-all").onclick = reloadAll;

// Initial load.
loadTeams();
</script>
</body>
</html>
"""
