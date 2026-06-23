# Eval Platform — Code Reference & Flow

---

## Module Map

```
eval_platform/
├── config.py                  # All env-var config — single source of truth
├── infra.py                   # Shared clients: DB pool, MQ publish
├── api/
│   └── gateway.py             # FastAPI app — all HTTP endpoints
├── workers/
│   ├── build_worker.py        # Kaniko build orchestration
│   ├── eval_worker.py         # K8s Job orchestration + scoring
└── runtime/
    └── run.py                 # Eval container entrypoint (baked into base image)
```

---

## `config.py`

Reads every configurable value from environment variables at import time. All
other modules import from here — `os.environ` is never called elsewhere.

```python
SCENARIO_IDS    = [s.strip() for s in _env("SCENARIO_IDS", "duck_curve").split(",") if s.strip()]
```

**Key groups:**

| Group | Variables |
|---|---|
| Connectivity | `DATABASE_URL`, `RABBITMQ_URL` |
| Images | `REGISTRY_HOST`, `BASE_IMAGE_CPU`, `BASE_IMAGE_CUDA`, `PLATFORM_IMAGE`, `KANIKO_IMAGE`, `KANIKO_SERVICE_ACCOUNT`, `REGISTRY_INSECURE` |
| Kubernetes | `K8S_NAMESPACE` (`eval-jobs`), `EVAL_TIMEOUT` (900 s), `BUILD_TIMEOUT` (600 s) |
| Evaluation | `SCENARIO_IDS` (list) |
| Auth | `ADMIN_TOKEN` |
| Throttle | `SUBMISSION_COOLDOWN_S` (300), `MAX_DAILY_SUBMISSIONS` (10), `MAX_INFLIGHT_SUBMISSIONS` (2), `MAX_ZIP_BYTES` (100 MB) |
| Queues | `QUEUE_BUILD`, `QUEUE_EVALUATE`, `QUEUE_CLEANUP`, `EXCHANGE_NAME`, `DLX_NAME` |

`REGISTRY_INSECURE=true` is the local default (HTTP registry). Set `false` for
AWS ECR (HTTPS + IRSA). `KANIKO_SERVICE_ACCOUNT` is empty locally (no token
mounted); set to `"kaniko-sa"` for AWS IRSA push auth.

---

## `infra.py`

Shared infrastructure helpers imported by the gateway and all workers.

### Asyncpg connection pool (gateway only)

```python
async def init_pool(min_size=2, max_size=10) -> None   # call once at startup
def get_pool() -> asyncpg.Pool                          # returns the shared pool
```

The gateway calls `init_pool()` during the FastAPI startup event. All request
handlers then call `async with get_pool().acquire() as db:` — the connection is
returned to the pool the moment the `async with` block exits, not held during
SSE sleep intervals.

Workers use a single persistent connection instead (`get_db()` returns
`asyncpg.connect()`). Workers are long-running single-message consumers —
a persistent connection is simpler and correct there.

### RabbitMQ

```python
async def publish(queue, payload, *, channel) -> None
async def setup_mq_topology(channel) -> None
```

`publish` sends a durable JSON message to the `eval.direct` exchange with the
queue name as the routing key. `setup_mq_topology` declares all exchanges,
queues, and dead-letter bindings — idempotent, called at startup by both the
gateway and workers.

**Topology:**

```
eval.direct  (DIRECT, durable)
  → submission.build       (DLX: eval.dlx → submission.build.dead)
  → submission.evaluate    (DLX: eval.dlx → submission.evaluate.dead)
  → submission.cleanup

eval.dlx  (DIRECT, durable)
  → submission.build.dead
  → submission.evaluate.dead
```

---

## `api/gateway.py`

FastAPI application. Entry point: `uvicorn eval_platform.api.gateway:app`.

### Startup

```python
@app.on_event("startup")
async def _startup():
    await init_pool()           # asyncpg pool min=2 max=10
    # pre-declare MQ topology (best-effort, non-fatal on failure)
```

### Pydantic models

| Model | Used by |
|---|---|
| `SubmissionCreated` | `POST /submissions` response |
| `SubmissionStatus` | `GET /submissions/{id}` response |
| `ScenarioScoreResponse` | nested in `ScoreResponse` — one per scenario |
| `ScoreResponse` | `GET /submissions/{id}/score` — aggregated + per-scenario |
| `LeaderboardEntry` | `GET /leaderboard` |
| `RetryResponse` | `POST /submissions/{id}/retry` |

### Auth helpers

```python
async def _authenticate(db, x_team_token, team_id)
    # constant-time compare via hmac.compare_digest
    # raises 401/403

async def _authenticate_owner(db, submission_id, x_team_token)
    # verifies caller owns the submission — raises 401/403/404
    # returns the full submission row on success

def _authenticate_admin(x_admin_token)
    # compares against config.ADMIN_TOKEN — raises 401
```

Production note: replace `hmac.compare_digest` with `bcrypt.checkpw` and store
bcrypt hashes in the `token_hash` column instead of raw tokens.

### Throttle helper

```python
async def _enforce_throttle(db, team_id)
```

Three checks in order, all raising HTTP 429 with a `Retry-After` header:

1. **Cooldown** — `submitted_at` of last submission vs `SUBMISSION_COOLDOWN_S`
2. **Daily cap** — count of submissions today (UTC midnight reset) vs `MAX_DAILY_SUBMISSIONS`
3. **In-flight cap** — count of non-terminal submissions vs `MAX_INFLIGHT_SUBMISSIONS`

### ZIP validation

```python
def _validate_zip(data: bytes) -> dict
```

Checks: valid ZIP, contains `strategy.py` + `requirements.txt` + `metadata.json`,
`metadata.json` parses as JSON with `strategy_name` + `entrypoint` plus **either** `class_name`
(class-based strategy with a `.step(state)` method) **or** `function_name` (plain function
taking `state` and returning an action dict). `requirements.txt` ≤ 64 KB. Returns parsed metadata dict.

### Endpoints

#### `POST /submissions`

Ten steps applied in order — cheapest first to avoid wasted work:

```
1. Streaming size check     (1 MB chunks, reject > MAX_ZIP_BYTES before full read)
2. ZIP structure + metadata validation
3. Hash computation         sha256(ZIP), sha256(requirements.txt), sha256(entrypoint file)
4. DB: authenticate team token
5. DB: enforce throttle (cooldown → daily → in-flight)
6. DB: duplicate source guard (same sha256 within 24 h → 409)
7. DB: INSERT submissions row (status=SUBMITTED, persists hashes + metadata)
8. DB: INSERT submission ZIP bytes into `submission_artifacts`
9. MQ: publish to submission.build
   → status auto-transitions to BUILD_QUEUED in the response
```

Response: `202 Accepted` with `submission_id`.

#### `GET /submissions/{id}`

Returns the current row from `submissions`. No status polling — caller must
poll this endpoint or use the SSE stream.

#### `GET /submissions/{id}/score`

Fetches all `scores` rows for the submission (one per scenario), computes
normalised points for the top-level `final_score`/`normalized_score`, keeps raw
cost in `raw_cost`, and returns the full `ScoreResponse` including a
`scenarios` list. Returns 404 if no scores exist yet.

#### `GET /submissions/{id}/stream`

SSE stream. Token passed as `?token=` (browser `EventSource` cannot set headers).

```
connect → verify ownership
loop every 3 s:
    acquire DB connection
    fetch submission row
    emit  event: status  {submission_id, status, status_message, eval_finished_at}
    release DB connection
    if terminal:
        if COMPLETED:
            fetch all score rows
            emit  event: score  {final_score, raw_cost, normalized_score, cost_breakdown, component_scores, scenarios, ...}
        close stream
    sleep 3 s   ← DB connection NOT held during sleep
```

Connection is acquired and released inside the poll loop. This is the key
detail — without `async with pool.acquire()` *inside* the loop, the connection
would be held open for the entire lifetime of the SSE stream.

#### `GET /leaderboard/stream`

SSE stream using PostgreSQL LISTEN/NOTIFY. Uses a dedicated `asyncpg.connect()`
(not the pool) because LISTEN requires the connection to remain open.

```
connect → LISTEN leaderboard_updated
emit event: leaderboard   (initial snapshot)
loop:
    wait for NOTIFY (timeout 15 s)
    on NOTIFY → emit event: leaderboard
    on timeout → emit ": keepalive\n\n"   (prevents proxy timeout)
finally:
    UNLISTEN, close connection
```

#### `POST /submissions/{id}/retry`

Admin-only. Accepts `?phase=build|eval`. Re-queues a submission from
`BUILD_FAILED`, `EVAL_FAILED`, or `TIMEOUT`. Increments the attempt counter
before publishing. `EVAL_QUEUED` is the status set for eval retries — it does
not appear in the normal happy path.

### Prometheus metrics

Collected via middleware on every request:

| Metric | Type | Labels |
|---|---|---|
| `eval_http_requests_total` | Counter | `method`, `path`, `status_code` |
| `eval_http_duration_seconds` | Histogram | `method`, `path` |
| `eval_submissions_received_total` | Counter | — |
| `eval_submissions_rejected_total` | Counter | `reason` |
| `eval_submissions_by_status` | Gauge | `status` |

`GET /metrics` refreshes the by-status gauge from DB before returning the
Prometheus text format.

---

## `workers/build_worker.py`

Long-running process consuming `submission.build`. One instance, `prefetch=2`.

### Startup

```python
db = await get_db()       # single persistent asyncpg connection
mq = await aio_pika.connect_robust(...)
ch = await mq.channel()
ch.set_qos(prefetch_count=2)
setup_mq_topology(ch)
queue.consume(_handle_build)
await asyncio.Future()    # run forever
```

### `_handle_build(message, db, mq_channel)`

```
1. Parse payload:  submission_id, team_id, requirements_hash, gpu_required
2. UPDATE status='BUILDING'
3. Derive:  tag = requirements_hash[:16]
            variant = "cuda" | "cpu"
            image_name = competition/python-env-{variant}
            env_image  = {REGISTRY_HOST}/{image_name}:{tag}
4. Registry cache check:  HEAD /v2/{image_name}/manifests/{tag}
   Hit  → skip to step 6
   Miss → create Kaniko Job, poll until succeeded
5. Kaniko Job:
   - init container (prepare-context):
       loads ZIP bytes from Postgres
       extracts requirements.txt
       writes Dockerfile:
           FROM {base_image}
           COPY requirements.txt /tmp/requirements.txt
           RUN pip install --no-cache-dir -r /tmp/requirements.txt
   - main container (kaniko):
       builds image from /workspace/Dockerfile
       pushes to {env_image}
       polls every 10 s until Job.status.succeeded or .failed
6. UPDATE status='BUILT', image_ref={env_image}
7. For each scenario_id in config.SCENARIO_IDS:
       publish submission.evaluate {submission_id, team_id, image_ref,
                                    gpu_required, scenario_id}
8. UPDATE submissions SET scenarios_total = len(SCENARIO_IDS)
On any exception:
   UPDATE status='BUILD_FAILED', status_message=str(exc)
   raise  → NACK → DLX
```

### `_image_exists(registry, name, tag)`

Makes a HEAD request to `http://{registry}/v2/{name}/manifests/{tag}`. Returns
`True` if the registry responds with 2xx, `False` on 404, `False` on any
connection error. Used as the cache check — avoids running Kaniko if the env
image already exists from a prior submission with the same `requirements.txt`.

### Kaniko Job structure

```
Pod (eval-jobs namespace)
└── initContainers
    └── prepare-context  (eval-platform image)
          loads ZIP from Postgres → /workspace/requirements.txt
          writes /workspace/Dockerfile
└── containers
    └── kaniko  (gcr.io/kaniko-project/executor:v1.23.0)
          --dockerfile=/workspace/Dockerfile
          --context=dir:///workspace
          --destination={REGISTRY_HOST}/competition/python-env-{cpu|cuda}:{tag}
          [--insecure flags if REGISTRY_INSECURE=true]
```

Resources: kaniko gets 500m–2 CPU, 1–4 GiB RAM. `ttl_seconds_after_finished=3600`.

---

## `workers/eval_worker.py`

Long-running process consuming `submission.evaluate`. One instance, `prefetch=4`.

### Startup

Same pattern as build worker: single persistent DB connection, `prefetch=4`.

### `_handle_eval(message, db)`

```
1. Parse payload:  submission_id, scenario_id, image_ref, zip_storage_key,
                   gpu_required, estimated_vram_mb
2. UPDATE status='EVALUATING' WHERE status != 'EVALUATING'
   (idempotent: N concurrent eval handlers for the same submission don't conflict)
3. UPDATE eval_attempts = eval_attempts + 1  → use as attempt counter for job name
4. Build Job spec:  _build_eval_job(...)
   job_name = eval-{sid[:8]}-{sha256(scenario_id)[:6]}-{attempt}
5. batch_v1.create_namespaced_job(...)
6. UPDATE k8s_eval_job_name = job_name
7. Poll loop (every 10 s, deadline = EVAL_TIMEOUT + 60 s):
   - job.status.succeeded → break
   - job.status.failed    → raise
   - neither              → sleep 10
   - past deadline        → UPDATE status='TIMEOUT', return
8. _collect_and_score(db, submission_id, scenario_id)
9. If all scenarios complete:
   UPDATE status='COMPLETED', eval_finished_at, result_storage_key, log_storage_key
   REFRESH MATERIALIZED VIEW CONCURRENTLY leaderboard + NOTIFY leaderboard_updated
   (must run after COMPLETED — the view filters on that status)
On any exception:
   UPDATE status='EVAL_FAILED', status_message=str(exc)
   raise  → NACK → DLX
```

### `_build_eval_job(submission_id, scenario_id, image_ref, ...)`

Builds the K8s Job spec. Key security properties enforced here:

| Property | Value |
|---|---|
| `automount_service_account_token` | `False` |
| `restart_policy` | `Never` |
| eval container `read_only_root_filesystem` | `True` |
| eval container user | `10001` (non-root) |
| eval container capabilities | `drop: ALL` |
| eval container storage credentials | **not injected** |
| eval container network | blocked by NetworkPolicy |

**Pod structure:**

```
initContainers:
  fetch-submission     (eval-platform image)
    loads ZIP bytes from Postgres using DATABASE_URL
    extracts to /workspace (emptyDir, 512 Mi)

containers:
  eval                 (competition/python-env-{cpu|cuda}:{hash})
    env: SUBMISSION_ID, SCENARIO_ID, EVAL_TIMEOUT_S, PYTHONPATH=/opt
    mounts: /workspace (read-only), /tmp (scratch emptyDir 1 Gi)
    NO storage credentials
```

**Volumes:**

| Name | Type | Size | Mount |
|---|---|---|---|
| `workspace` | emptyDir | 512 Mi | `/workspace` — code injection |
| `scratch` | emptyDir | 1 Gi | `/tmp` — result + log output |

### `_collect_and_score(db, submission_id, scenario_id)`

After the Job succeeds:

```
1. Copy /tmp/eval/result.json and /tmp/eval/eval.log from the completed pod
2. Store result/log artifacts in Postgres
3. INSERT INTO scores (...) SELECT ... FROM submissions WHERE id=$1
   ON CONFLICT (submission_id, scenario_id) DO UPDATE SET final_score, scored_at
4. Check: COUNT(score rows) >= submissions.scenarios_total → return all_done
5. Return (result_key, log_key, all_done)

Leaderboard refresh is **not** done here — it runs in `_handle_eval` after
`status='COMPLETED'` because the materialized view excludes non-COMPLETED rows.
```

The `ON CONFLICT DO UPDATE` makes re-scoring idempotent. The completion check
is a joined aggregate query — the last scenario to finish triggers the
leaderboard refresh and NOTIFY.

---

## `runtime/run.py`

Baked into `competition/python-cpu:2026`. Runs **inside the isolated eval
container** — this is platform code that participants cannot modify.

```
env (injected by K8s Job spec):
  SUBMISSION_ID, SCENARIO_ID, EVAL_TIMEOUT_S
  PYTHONPATH=/opt

paths:
  /workspace/strategy.py      participant code (read-only mount)
  /workspace/metadata.json    entrypoint + (class_name OR function_name)
  /tmp/eval/result.json       output (emptyDir)
  /tmp/eval/eval.log          output (emptyDir)
```

### Execution flow

```
1. mkdir /tmp/eval
2. signal.alarm(EVAL_TIMEOUT)          ← hard cutoff via SIGALRM
3. find_scenario_by_id(SCENARIO_ID)    ← looks in baked image scenarios
4. load_scenario(path)                 ← returns (spec, initial_state)
5. Engine(config=SimulationConfig(**overrides))
6. load metadata.json from /workspace
7. _load_strategy_entrypoint(entrypoint, class_name, function_name)
     - if class_name set:  importlib loads the class, returns it
     - if function_name set: wraps the function in a FunctionWrapper with .step(state) → func(state)
     - error if neither provided
8. _run_backtest(strategy_cls, engine, initial_state)
   - instantiate strategy
   - for each timestep:
       action = strategy.step(state)   ← participant code runs here
       if action not dict or raises: use do-nothing fallback
       state, outputs = engine.step(state, action)
       metrics.update(state, outputs)
   - metrics.summary() → final_score + component scores
   - aggregate cost_breakdown across all steps
9. Write result.json + eval.log to /tmp/eval
10. sys.exit(0)    → Job.status.succeeded
    sys.exit(1)    → Job.status.failed (EVAL_FAILED)
    sys.exit(2)    → timeout via SIGALRM (K8s kills via active_deadline_seconds)
```

`result.json` shape:

```json
{
  "submission_id":    "...",
  "scenario_id":      "duck_curve",
  "final_score":      1368.88,
  "cost_breakdown":   { "fcas_revenue": 0, "import_tariff": 12.5, ... },
  "cost_score":       0.0,
  "renewable_score":  0.0,
  "stability_score":  61.3,
  "reliability_score": 100.0,
  "renewable_ratio":  0.72,
  "unmet_demand_kwh": 0.0,
  "grid_stability_sum": 42.1,
  "steps_completed":  288,
  "error":            null
}
```

---

## Full Submission Flow

```
Participant
    │  POST /submissions  (ZIP + team_id + X-Team-Token)
    ▼
Gateway (api/gateway.py)
    size check → ZIP validation → auth → throttle → duplicate guard
    DB INSERT:  submissions + submission_artifacts.zip_data
    MQ publish: submission.build {submission_id, requirements_hash, ...}
    → responds 202 {submission_id, status="BUILD_QUEUED"}

    ──────────────────────────────────────
Build Worker (workers/build_worker.py)
    DB UPDATE: status=BUILDING
    Registry HEAD: competition/python-env-cpu:{hash[:16]}
    ┌─ Cache hit  → skip
    └─ Cache miss → Kaniko Job
                    init: load ZIP from Postgres → extract requirements.txt → write Dockerfile
                    kaniko: pip install → push competition/python-env-cpu:{tag}
    DB UPDATE: status=BUILT, image_ref
    For each scenario in SCENARIO_IDS:
        MQ publish: submission.evaluate {submission_id, scenario_id, image_ref, ...}
    DB UPDATE: scenarios_total = len(SCENARIO_IDS)

    ──────────────────────────────────────
Eval Worker (workers/eval_worker.py)   ← one message per scenario, concurrent
    DB UPDATE: status=EVALUATING  (WHERE status != 'EVALUATING' — idempotent)
    Create K8s Job in eval-jobs:
        init: fetch-submission  → load ZIP from Postgres → /workspace
        container: eval         → run.py → /tmp/eval/result.json
    Poll Job until succeeded / failed / timeout
    _collect_and_score:
        kubectl logs: parse sentinel-delimited result + eval log
        DB INSERT: submission_eval_artifacts
        DB INSERT scores (ON CONFLICT DO UPDATE)
        COUNT(scores) >= scenarios_total? → all_done
    If all_done:
        DB UPDATE: status=COMPLETED, eval_finished_at
        REFRESH MATERIALIZED VIEW leaderboard + NOTIFY leaderboard_updated

    ──────────────────────────────────────
Leaderboard SSE (api/gateway.py)
    PostgreSQL NOTIFY leaderboard_updated
    → push event: leaderboard to all connected clients

Submission SSE (api/gateway.py)
    polls DB every 3 s
    → push event: status
    on COMPLETED → push event: score (aggregated + per-scenario)
    close stream
```

### Status transitions

```
SUBMITTED
    └── BUILD_QUEUED        (gateway publishes to MQ)
        └── BUILDING        (build worker picks up message)
            ├── BUILD_FAILED  (terminal)
            └── BUILT
                └── EVALUATING      (eval worker picks up first scenario)
                    ├── EVAL_FAILED   (terminal)
                    ├── TIMEOUT       (terminal)
                    └── COMPLETED     (terminal — all N scenarios scored)

Admin retry only:
    BUILD_FAILED / EVAL_FAILED / TIMEOUT
        → BUILD_QUEUED  (phase=build)
        → EVAL_QUEUED   (phase=eval)  ← only state not in happy path
```

---

## Database Schema

Managed entirely through `infra/k8s/03-configmaps.yaml` (run at first Postgres boot).

### `teams`

```sql
CREATE TABLE teams (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name        TEXT NOT NULL UNIQUE,
    token_hash  TEXT NOT NULL,
    email       TEXT,
    is_active   BOOLEAN NOT NULL DEFAULT true,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

`token_hash` stores the raw token in dev (or a bcrypt hash in production).
Auth uses `hmac.compare_digest` — replace with `bcrypt.checkpw` before the event.

### `submissions`

Key columns:

| Column | Type | Notes |
|---|---|---|
| `id` | UUID | primary key |
| `team_id` | UUID | FK → teams |
| `status` | TEXT | lifecycle state |
| `scenarios_total` | INT | set by build worker = `len(SCENARIO_IDS)` |
| `requirements_hash` | TEXT | `sha256(requirements.txt)` — Kaniko cache key |
| `source_hash` | TEXT | `sha256(entrypoint file)` — duplicate guard key |
| `image_ref` | TEXT | `{REGISTRY_HOST}/competition/python-env-cpu:{tag}` |
| `build_attempts` | INT | incremented per retry |
| `eval_attempts` | INT | incremented per scenario eval (not per retry) |

### `scores`

```sql
CREATE TABLE scores (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    submission_id    UUID REFERENCES submissions(id),
    team_id          UUID REFERENCES teams(id),
    scenario_id      TEXT NOT NULL,
    final_score      REAL NOT NULL,
    -- cost breakdown fields ...
    -- component score fields ...
    scored_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (submission_id, scenario_id)
);
```

The `UNIQUE (submission_id, scenario_id)` constraint enforces one score row per
scenario per submission. The eval worker's `ON CONFLICT DO UPDATE` makes
re-scoring idempotent.

### `leaderboard` (materialized view)

```sql
-- Best raw-cost submission per team/scenario, then normalized points.
WITH scenario_baselines(scenario_id, naive_cost, optimal_cost) AS (...),
best_per_scenario AS (
    SELECT DISTINCT ON (s.team_id, sc.scenario_id)
        s.team_id,
        sc.scenario_id,
        sc.final_score AS raw_cost,
        GREATEST(0.0, LEAST(
            COALESCE(100.0 * (b.naive_cost - sc.final_score)
                     / NULLIF(b.naive_cost - b.optimal_cost, 0), 0),
            150.0
        )) AS normalized_score
    FROM scores sc
    JOIN submissions s ON s.id = sc.submission_id
    LEFT JOIN scenario_baselines b ON b.scenario_id = sc.scenario_id
    WHERE s.status = 'COMPLETED'
    ORDER BY s.team_id, sc.scenario_id, sc.final_score ASC
),
team_totals AS (
    SELECT
        team_id,
        COALESCE(AVG(normalized_score) FILTER (WHERE scenario_id != 'gauntlet'), 0) * 0.5 +
        COALESCE(AVG(normalized_score) FILTER (WHERE scenario_id = 'gauntlet'), 0) * 0.5 AS final_score
    FROM best_per_scenario
    GROUP BY team_id
)
SELECT ROW_NUMBER() OVER (ORDER BY tt.final_score DESC NULLS LAST) AS rank,
       t.name AS team_name,
       tt.final_score
FROM team_totals tt
JOIN teams t ON t.id = tt.team_id
```

Refreshed with `REFRESH MATERIALIZED VIEW CONCURRENTLY leaderboard` by the eval
worker after each scenario completes. `CONCURRENTLY` means reads are not blocked
during refresh. A `UNIQUE INDEX` on `team_name` is required for concurrent refresh.

---

## Security Design

| Threat | Mitigation |
|---|---|
| Participant reads judging scenario data | Scenario files are baked into the eval base image used for the current event configuration |
| Participant exfiltrates training data or results | NetworkPolicy restricts eval-job egress; participant API access may be allowed for LLM-capable scenarios |
| Participant writes to cluster filesystem | `readOnlyRootFilesystem=true` on eval container; only `/tmp` writable (emptyDir) |
| Participant escalates privileges | `runAsNonRoot=true`, `runAsUser=10001`, `capabilities: drop ALL`, `allowPrivilegeEscalation: false` |
| Participant calls cluster APIs | `automountServiceAccountToken=false`, `enableServiceLinks=false` |
| Eval container writes forged artifacts | Eval runtime emits result/log payloads between sentinel markers; eval worker reads completed pod logs and stores parsed artifacts in Postgres |
| Token brute-force | `hmac.compare_digest` (constant-time), throttle enforced per team |
| ZIP bomb | Size checked in 1 MB streaming chunks before full read |
| Malicious ZIP entries (path traversal) | `zipfile.ZipFile.extractall` in Python 3.12+ rejects `../` entries |
