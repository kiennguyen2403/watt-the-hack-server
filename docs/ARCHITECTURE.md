# Strategy Evaluation Platform — Architecture & Infrastructure

> Production-ready backend for scoring participant strategy submissions in a Kubernetes-native, fully isolated evaluation pipeline.

---

## 1. System Architecture

```mermaid
flowchart TD
    subgraph Ingress["Participant Ingress"]
        P[Participant Browser / CLI]
    end

    subgraph API["API Layer"]
        GW[FastAPI Gateway\nauth · validation · rate-limit · SSE\nasyncpg connection pool]
    end

    subgraph MQ["Message Bus — RabbitMQ"]
        QB[submission.build]
        QE[submission.evaluate\none message per scenario]
        DLQ[Dead Letter Queues]
    end

    subgraph Workers["Trusted Python Workers"]
        BW[Build Worker\nregistry cache check → Kaniko on miss]
        EW[Evaluation Worker\nK8s Job per scenario · score · leaderboard]
    end

    subgraph K8s["Kubernetes — eval-jobs namespace"]
        IC1[init: fetch-submission\nload ZIP bytes from Postgres]
        EC[eval container\nenv image with baked-in deps\nruns backtest → /tmp/eval/result.json]
    end

    subgraph Storage["Persistence"]
        PG[PostgreSQL\nsubmissions · artifacts · scores · leaderboard view\nLISTEN/NOTIFY]
        REG[Internal Registry\nenv images keyed by requirements hash]
    end

    P -->|POST /submissions| GW
    GW -->|INSERT submission + ZIP bytes| PG
    GW -->|publish| QB

    QB --> BW
    BW -->|HEAD manifest — cache check| REG
    BW -->|Kaniko Job on cache miss → push env image| REG
    BW -->|UPDATE status=BUILT| PG
    BW -->|publish N messages one per scenario| QE

    QE --> EW
    EW -->|create Job per scenario| K8s
    IC1 -->|read ZIP bytes| PG
    EC -->|writes files and emits sentinel logs| K8s
    EW -->|poll Job until complete| K8s
    EW -->|read pod logs| K8s
    EW -->|INSERT artifacts + score row| PG
    EW -->|NOTIFY leaderboard_updated when all scenarios done| PG

    P -->|GET /submissions/:id/stream SSE| GW
    P -->|GET /leaderboard/stream SSE| GW
    GW -->|LISTEN leaderboard_updated| PG
```

---

## 2. Submission Lifecycle States

```
SUBMITTED → BUILD_QUEUED → BUILT → EVALUATING → COMPLETED

                                   ↑ one K8s Job per scenario runs concurrently;
                                     status stays EVALUATING until all N scores written

Failure states (terminal, from any active phase):
  BUILD_FAILED
  EVAL_FAILED
  TIMEOUT
  VALIDATION_FAILED
  DISQUALIFIED
```

`EVAL_QUEUED` is a valid state set only by the `/retry` admin endpoint — it does not appear in the normal happy path.

---

## 3. Key Design Decisions

| Decision | Detail |
|---|---|
| **Base image** | `competition/python-cpu:2026` (~600 MB) pre-installs `pydantic`, `openai`, `anthropic`, the `watt_the_hack` engine (pip-installed from PyPI: `watt-the-hack`), practice scenarios, and the `eval_platform.runtime` package. Participants bring their own ML libraries via `requirements.txt`. The runtime is baked in here so it cannot be tampered with by participant code. |
| **Two-registry split** | The base image lives in the **in-cluster registry** (`registry.eval-platform.svc.cluster.local:5000`, HTTP, PVC-backed) where Kaniko pulls from. Built env images and the `eval-platform` platform image live in **Artifact Registry**. Update flow: push base to AR → copy into in-cluster registry via the `copy-base.yaml` crane Job → bust env-image cache in AR. See `../instructions.md` §2. |
| **Kaniko env image cache** | On first submission with a given `requirements.txt`, Kaniko builds `competition/python-env-cpu:{sha256[:16]}` FROM the base image and pushes it to Artifact Registry. Subsequent submissions with the same deps reuse the cached image — build time drops from ~60s to ~0s. **When the base image changes, all env-image tags must be deleted** or submissions silently reuse stale env images built FROM the old base. |
| **No runtime pip install** | Deps are baked into the env image at build time. The eval pod has no network access and no writable root — there is no `install-deps` init container. |
| **Code injection via init container** | `fetch-submission` loads the participant ZIP bytes from Postgres and extracts them into a shared emptyDir (`/workspace`). The eval container mounts it read-only. |
| **Scenario source** | Scenarios are baked into the eval base image at `/opt/scenarios`. |
| **Multi-scenario judging** | `SCENARIO_IDS` (comma-separated) controls how many scenarios each submission is evaluated against. The build worker dispatches one `submission.evaluate` message per scenario. The leaderboard aggregates using **normalized scores** (capped at 150 per scenario), taking a 50/50 weighted average of the Phase 1 scenarios and the Gauntlet scenario. |
| **Artifact collection** | The eval worker waits for the Job to succeed, then reads pod logs and parses sentinel-delimited result/log payloads into Postgres. This avoids `kubectl cp` flakiness on completed pods. |
| **Eval pod network** | NetworkPolicy allows external egress for participant APIs and narrowly allows Postgres access for the DB-backed ZIP-fetch init container. The eval container itself receives no DB credentials. |
| **readOnlyRootFilesystem** | Eval container has no writable root. An emptyDir (`scratch`) is mounted at `/tmp` for result and log output. |
| **Connection pool** | Gateway uses an `asyncpg` pool (min 1, max 5 connections), acquired per-request and released immediately - not held across SSE stream sleep intervals. The build/eval workers likewise acquire a connection **per message** from the pool: a single shared connection is unsafe across concurrent handlers (prefetch>1) and raises `another operation is in progress`. |
| **Real-time updates via SSE + NOTIFY** | `GET /submissions/:id/stream` polls DB every 3s until a terminal state, then emits a final `score` event (with per-scenario breakdown). `GET /leaderboard/stream` listens on the `leaderboard_updated` PostgreSQL channel and pushes on every completed eval. |
| **Idempotency** | Queue messages carry `submission_id` + `scenario_id`. Job names include a sha256 prefix of the scenario ID. Workers atomically increment attempt counters. Score inserts use `ON CONFLICT (submission_id, scenario_id) DO UPDATE`. |
| **Throttling** | Cooldown window, daily cap, in-flight cap, and duplicate source guard enforced at the gateway before any DB writes. |

---

## 4. Kubernetes Job Structure

One Job is created per scenario per submission. Each Job's Pod looks like:

```
Pod
├── initContainers
│   ├── fetch-submission   (eval-platform image)
│   │     loads ZIP from Postgres, extracts to /workspace
└── containers
    ├── eval               (competition/python-env-{cpu|cuda}:{hash})
    │     image built by Kaniko with participant's pip deps pre-installed
    │     env: SUBMISSION_ID, SCENARIO_ID, EVAL_TIMEOUT_S
    │     reads: /workspace (read-only)
    │     writes: /tmp/eval/result.json, /tmp/eval/eval.log
```

**Shared volumes:**

| Volume | Mount | Purpose |
|---|---|---|
| `workspace` (emptyDir 512Mi) | `/workspace` | Participant code — init writes, eval reads read-only |
| `scratch` (emptyDir 1Gi) | `/tmp` | Result + log output (read-only root filesystem workaround) |

---

## 5. Security & Isolation Model

Executing arbitrary, untrusted participant code is the primary security risk. We employ a defence-in-depth strategy combining Kubernetes isolation with an audit-based exfiltration policy.

### 5.1 Audit-Based Egress (Permissive Network)

**Design Decision:** Eval pods are granted outbound internet access (e.g., to reach OpenAI, PyPI) but are strictly blocked from internal cluster access. 

**Rationale:** Building complex proxy infrastructure (e.g., an Nginx whitelist) introduces significant maintenance overhead and limits participants' ability to pull arbitrary dependencies or interact with diverse external APIs. Instead, we embrace a permissive egress model and mitigate exfiltration risks via post-submission manual code audits for winning teams. 

**Implementation:**
- The `eval-permissive-egress` NetworkPolicy allows `0.0.0.0/0` but explicitly blocks internal IP blocks (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`).
- This prevents eval pods from attacking RabbitMQ or the Kubernetes control plane; Postgres access is narrowly allowed for the ZIP-fetch init container, but the participant eval container receives no DB credentials.

### 5.2 Container Hardening

Even with permissive external egress, the container itself is locked down to prevent cluster escalation:

- **Non-root Execution:** Eval containers run as `User 10001`.
- **Read-Only Root Filesystem:** Prevents malicious modifications to the base OS and python environment.
- **Dropped Capabilities:** `drop: ["ALL"]` prevents the container from acquiring elevated kernel privileges.
- **No Service Account Tokens:** `automountServiceAccountToken: false` prevents the pod from communicating with the Kubernetes API server.

### 5.3 Credential Isolation

Participant code **never** has access to infrastructure credentials:

- The `fetch-submission` init container receives `DATABASE_URL` to load the participant ZIP into an `emptyDir` (`/workspace`). The main eval container **does not** receive that environment variable.
- Result collection is performed from sentinel-delimited pod logs driven by the `eval_worker`; artifacts are stored in Postgres.

---

## 6. API Endpoints

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/health` | — | Liveness probe |
| `POST` | `/submissions` | Team token | Upload submission ZIP |
| `GET` | `/submissions/{id}` | Team token | Poll submission status |
| `GET` | `/submissions/{id}/stream` | `?token=` query param | SSE: live status → final score event |
| `GET` | `/submissions/{id}/logs` | Team token | Return eval log from Postgres |
| `GET` | `/submissions/{id}/score` | Team token | Aggregated score + per-scenario breakdown |
| `GET` | `/leaderboard` | — | Ranked leaderboard snapshot (using normalized 50/50 weighted scoring) |
| `GET` | `/leaderboard/stream` | — | SSE: live leaderboard via LISTEN/NOTIFY |
| `POST` | `/submissions/{id}/retry` | Admin token | Re-queue a failed submission |

---

## 7. Throttle & Protection Layers (POST /submissions)

Applied in order, cheapest checks first:

1. **Size check** — streaming read, rejects before full upload if ZIP > 100 MB
2. **ZIP validation** — must contain `strategy.py`, `requirements.txt`, `metadata.json`
3. **Authentication** — `X-Team-Token` verified against DB (constant-time compare)
4. **Cooldown window** — minimum gap between consecutive submissions per team (default 5 min)
5. **Scenario cap** — maximum submissions per scenario (2 for normal, 1 for gauntlet)
6. **Daily cap** — max submissions per team per UTC calendar day (default 10)
7. **In-flight cap** — max non-terminal submissions at once (default 2)
8. **Duplicate guard** — identical `sha256(strategy.py)` rejected within 24 h
