# Watt The Hack — Deploy Pipeline

Single checklist for pushing **engine**, **scenarios**, **controller templates (frontend)**, and **scoring baselines** from the private `Watt-The-Hack` repo to everywhere they need to live, then rebuilding the GKE evaluation image.

> **Shell:** Windows PowerShell 5.1 — one command per line, no `&&`. Bash scripts: `bash scripts/foo.sh`.
>
> **GCP detail (ingress, rollback, troubleshooting):** still in [`Watt-The-Hack-Admin/instructions.md`](../../../Submission-Pipeline/Watt-The-Hack-Admin/instructions.md). This doc is the **cross-repo** flow that `instructions.md` does not fully cover (scenario git pushes, mlai-backend, baselines).

---

## What goes where

| Artifact | Source of truth | Consumed by |
|---|---|---|
| `watt_the_hack/` engine | `Watt-The-Hack/` | Public engine repo → admin `engine-public-copy/` → **base Docker image** |
| `scenarios/` (full tree, incl. judging) | `Watt-The-Hack/scenarios/` | **Admin base image** (`COPY scenarios`) |
| `scenarios/` (no `judging/`) | `Watt-The-Hack/scenarios/` | **mlai-backend** playground API only |
| Scoring baselines | `scripts/update_scoring_baselines.py` | Scenario JSONs + admin `03-configmaps.yaml` + live Postgres `scenario_baselines` table |
| Code-tab templates | `playtester/reference_controllers/*/template.py` → `scripts/sync_templates.py` | `frontend/lib/controller-templates.ts` → **Vercel** (`watt-the-hack.vercel.app`) on git push |
| Public scenarios: tutorial pool + `duck_curve` only | `sync_engine.sh` → `Watt-The-Hack-Engine-Public/watt_the_hack/scenarios/` | Colab + local `python -m watt_the_hack.playtest` (never the other synthetic sandbox scenarios, never judging) |

**Judging eval** always uses scenarios baked into the **admin base image**, not the public engine package.

---

## Repo paths (adjust if yours differ)

`sync_engine.sh` defaults to siblings of `Watt-The-Hack/`:

| Variable | Default | Your layout |
|---|---|---|
| `ENGINE_REPO` | `../Watt-The-Hack-Engine-Public` | `../Watt-The-Hack-Engine-Public` |
| `ADMIN_REPO` | `../Watt-The-Hack-Admin` | Set to `Submission-Pipeline/Watt-The-Hack-Admin` |
| `MLAI_BACKEND_REPO` | `../mlai-backend` | `../mlai-backend` or `Submission-Pipeline/mlai-backend` |

Example before syncing (PowerShell, current session only):

```powershell
$env:ADMIN_REPO="c:\Users\aaron\GitHub\Uni\MLAI\Submission-Pipeline\Watt-The-Hack-Admin"
$env:MLAI_BACKEND_REPO="c:\Users\aaron\GitHub\Uni\MLAI\Submission-Pipeline\mlai-backend"
```

---

## Master checklist

Use this every time you ship engine/scenario/baseline changes.

### A — Local validation (`Watt-The-Hack/`)

- [ ] Playtest controllers: `python -m watt_the_hack.playtest <controller.py> --scenario <id>`
- [ ] For judging: `--scenario duck_curve_judging` (etc.) — ids are in `scenarios/judging/*.json`
- [ ] Backend tests: `python -m pytest tests/ -q`

### B — Baselines (only if naive/optimal reference costs changed)

- [ ] Edit `BASELINES` in `scripts/update_scoring_baselines.py`
- [ ] Run `python scripts/update_scoring_baselines.py`
- [ ] Commit updated scenario JSONs in `Watt-The-Hack/`
- [ ] Commit updated `infra/k8s/03-configmaps.yaml` in admin repo (script writes there if path exists)
- [ ] After deploy: upsert live Postgres rows (§ Baselines below) + refresh leaderboard

### C — Sync engine + copy scenarios locally

- [ ] From `Watt-The-Hack/`: `bash scripts/sync_engine.sh "your message"`
- [ ] Confirms: engine pushed to **Watt-The-Hack-Engine-Public**; full `scenarios/` → admin; **tutorial/synthetic/training only** → mlai-backend; `engine-public-copy` fast-forwarded

### D — Sync frontend templates (if any `template.py` changed)

- [ ] `python scripts/sync_templates.py` (regenerates `frontend/lib/controller-templates.ts`)
- [ ] `npx tsc --noEmit` from `frontend/` (optional but recommended before push)
- [ ] Commit `frontend/lib/controller-templates.ts` in `Watt-The-Hack/` and push `master` (Vercel auto-deploys)

### E — Git push scenarios (sync does **not** do this for you)

- [ ] **Admin:** commit + push `scenarios/` in `Watt-The-Hack-Admin`
- [ ] **mlai-backend:** commit + push `scenarios/` in `mlai-backend`
- [ ] **Engine public** (sandbox release only): if you added in-package scenarios, tag + bump `requirements-engine.txt` — see § Released scenarios

### F — Rebuild admin evaluation base image (engine, scenarios, or `eval_platform/runtime/run.py`)

- [ ] § Rebuild base image below (Artifact Registry → in-cluster registry → bust Kaniko cache)
- [ ] Submit a test ZIP; confirm `BUILDING → EVALUATING → COMPLETED`

### G — Live leaderboard baselines (if step B ran)

- [ ] Upsert `scenario_baselines` in cluster Postgres
- [ ] `REFRESH MATERIALIZED VIEW` (admin UI or API)

---

## Does `instructions.md` already cover this?

| Step | In `Watt-The-Hack-Admin/instructions.md`? |
|---|---|
| `sync_engine.sh` | §2 Step 1 — engine push only |
| Commit/push admin `scenarios/` | **No** |
| Commit/push mlai-backend `scenarios/` | **No** |
| `update_scoring_baselines.py` | **No** |
| Live Postgres baseline upsert | **No** (init SQL only runs on empty DB) |
| Docker build / AR push / crane copy / Kaniko bust | §2 Steps 2–5 — yes (see § below; doc had stale `ENGINE_REF` — fixed in instructions) |
| mlai-backend deploy | **No** |
| `sync_templates.py` → frontend | **No** |

Use **this file** for the full pipeline; use **`instructions.md`** for GCP one-time setup, verification, rollback, and troubleshooting.

---

## 1. Sync engine and scenarios

From `Watt-The-Hack/`:

```powershell
bash scripts/sync_engine.sh "describe your change"
```

What it does:

1. Copies `watt_the_hack/` → `Watt-The-Hack-Engine-Public`, runs tests, commits, **pushes** public repo.
2. Copies entire `scenarios/` → `$ADMIN_REPO/scenarios` (local only).
3. Copies entire `scenarios/` → `$MLAI_BACKEND_REPO/scenarios` (local only).
4. `git pull` on `$ADMIN_REPO/engine-public-copy` (required before base image build).

What it does **not** do: commit or push admin/mlai-backend scenario folders.

**Safety:** `sync_engine.sh` always replaces the mirror's `watt_the_hack/scenarios/` with a fixed allow-list (tutorial pool + `duck_curve`) — any other JSON placed there is removed on the next sync. Never put judging JSONs in the public repo; the history was wiped 2026-06-04 to purge a prior leak.

---

## 2. Push scenarios — admin server

Judging and sandbox JSONs for **ZIP evaluation** ship inside the admin **base image**. The cluster does not read scenarios from your laptop at runtime.

```powershell
cd c:\Users\aaron\GitHub\Uni\MLAI\Submission-Pipeline\Watt-The-Hack-Admin
git status scenarios/
git add scenarios/
git commit -m "Sync scenarios from Watt-The-Hack"
git push
```

Then rebuild the base image (§6). Skipping push + rebuild is the main reason “I synced but judging didn’t change.”

---

## 3. Push scenarios — mlai-backend (playground / API)

The MLAI site backend serves **sandbox scenarios only** from its `scenarios/` tree (`tutorial/`, `synthetic/`, `training/`). **`judging/` must not be present** — held-out variants live only on the admin eval image. `sync_engine.sh` copies those pools only (not the full `scenarios/` tree).

```powershell
cd c:\Users\aaron\GitHub\Uni\MLAI\Submission-Pipeline\mlai-backend
git status scenarios/
git add scenarios/
git commit -m "Sync scenarios from Watt-The-Hack"
git push origin main
```

Deploy (triggers Docker rebuild on the droplet):

```powershell
bash deploy.sh
```

Or rely on GitHub Actions if `deploy.yml` runs on push to `main`.

**Unlock list** (which scenarios appear) is **not** in git — change `WattTheHackSettings` in Django admin: https://api.mlai.au/admin

---

## 4. Sync controller templates to frontend

The in-browser **Code** tab loads starter controllers from `frontend/lib/controller-templates.ts`. That file is **auto-generated** — do not edit it by hand.

Sources (mapped in `scripts/sync_templates.py`):

| Scenario id | Source file |
|---|---|
| `duck_curve` | `playtester/reference_controllers/1_duck_curve/template.py` |
| `frequency_frenzy` | `playtester/reference_controllers/2_frequency_frenzy/template.py` |
| `ai_grid_shock` | `playtester/reference_controllers/3_ai_grid_shock/template.py` |
| `operators_mandate` | `playtester/reference_controllers/4_operators_mandate/template.py` |
| `cybersecurity_sandbox` | `playtester/reference_controllers/5_cyber_security/template.py` |

Plus `do_nothing` from `playtester/baseline_controllers/do_nothing_controller.py` (every scenario).

Whenever you change any of those `template.py` files (or add a new scenario template), run:

```powershell
cd c:\Users\aaron\GitHub\Uni\MLAI\Watt-The-Hack
python scripts/sync_templates.py
```

```powershell
cd frontend
npx tsc --noEmit
```

Commit and push the generated file (same repo as the frontend — Vercel deploys on push to `master`):

```powershell
cd c:\Users\aaron\GitHub\Uni\MLAI\Watt-The-Hack
git add frontend/lib/controller-templates.ts
git commit -m "Sync controller templates from playtester"
git push
```

**New scenario:** add an entry to `SCENARIO_MAP` in `scripts/sync_templates.py`, add `playtester/reference_controllers/<folder>/template.py`, then run the commands above.

**Not covered by `sync_engine.sh`.** Template sync is a separate step — easy to forget after editing playtester templates.

---

## 5. Sync scoring baselines

When naive/optimal reference controllers change costs materially:

### 5.1 Update source files

1. Edit `BASELINES` in `Watt-The-Hack/scripts/update_scoring_baselines.py`.
2. Run from repo root:

```powershell
cd c:\Users\aaron\GitHub\Uni\MLAI\Watt-The-Hack
python scripts/update_scoring_baselines.py
```

This updates:

- `scenarios/synthetic/*.json` and `scenarios/judging/*.json` (`scoring.baselines` fields)
- `Watt-The-Hack-Admin/infra/k8s/03-configmaps.yaml` — only if admin repo is at `../Watt-The-Hack-Admin` relative to `Watt-The-Hack`. If not found, copy SQL from the script output into the configmap manually.

3. Commit in **Watt-The-Hack** (scenario JSONs) and **admin** (`03-configmaps.yaml`).

4. Run §1–§3 again so admin image and mlai-backend get new JSONs, then §6 base image rebuild.

### 5.2 Live cluster (existing Postgres — required for leaderboard)

Init scripts in `03-configmaps.yaml` run **only on an empty database**. For a running cluster, upsert each changed row:

```powershell
kubectl exec postgres-0 -n eval-platform -- psql -U eval -d evaldb -c "INSERT INTO scenario_baselines (scenario_id, naive_cost, optimal_cost) VALUES ('duck_curve_judging', 973333.85, 849541.32) ON CONFLICT (scenario_id) DO UPDATE SET naive_cost = EXCLUDED.naive_cost, optimal_cost = EXCLUDED.optimal_cost, updated_at = now();"
```

Repeat per scenario id, or batch several `VALUES` clauses in one statement.

Refresh the leaderboard (pick one):

- Admin UI button that runs `REFRESH MATERIALIZED VIEW`, or
- Admin API `admin_refresh_leaderboard` (see gateway), or

```powershell
kubectl exec postgres-0 -n eval-platform -- psql -U eval -d evaldb -c "REFRESH MATERIALIZED VIEW CONCURRENTLY leaderboard;"
```

Re-scoring old submissions does **not** happen automatically — only new normalizations use the updated moat.

---

## 6. Rebuild and deploy admin base image

Do this after **any** change to: `watt_the_hack/`, `scenarios/`, or `eval_platform/runtime/run.py` in the admin repo.

The image bakes in:

- `engine-public-copy/` → `pip install` (must be current — `sync_engine.sh` pulls it)
- `scenarios/` → `/opt/scenarios`
- `eval_platform/` runtime

### 6.0 Session variables (once per terminal)

```powershell
$env:PROJECT_ID="watt-the-hack-497202"
$env:REGION="australia-southeast2"
$env:CLUSTER="<your-gke-cluster-name>"
$env:REPO="wth"
```

```powershell
gcloud config set project $env:PROJECT_ID
```

```powershell
gcloud container clusters get-credentials $env:CLUSTER --region $env:REGION --project $env:PROJECT_ID
```

### 6.1 Ensure engine copy is fresh

After `sync_engine.sh`, verify:

```powershell
cd c:\Users\aaron\GitHub\Uni\MLAI\Submission-Pipeline\Watt-The-Hack-Admin\engine-public-copy
git pull origin main
```

### 6.2 Build and push to Artifact Registry

From `Watt-The-Hack-Admin/`:

```powershell
cd c:\Users\aaron\GitHub\Uni\MLAI\Submission-Pipeline\Watt-The-Hack-Admin
```

```powershell
docker build -f docker/base.Dockerfile -t "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" .
```

Smoke test:

```powershell
docker run --rm --entrypoint python "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" -c "from watt_the_hack.simulation.boot import boot_scenario; print('ok')"
```

```powershell
docker push "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026"
```

### 6.3 Copy base image into in-cluster registry (Kaniko reads this)

Refresh GCP token (≈1 h TTL):

```powershell
kubectl create secret generic crane-gcp-token --namespace eval-platform --from-literal=token=(gcloud auth print-access-token) --dry-run=client -o yaml | kubectl apply -f -
```

```powershell
kubectl delete job copy-base-image -n eval-platform --ignore-not-found
```

```powershell
kubectl apply -f infra/k8s/copy-base.yaml
```

```powershell
kubectl wait --for=condition=complete job/copy-base-image -n eval-platform --timeout=300s
```

### 6.4 Bust Kaniko env-image cache (do not skip)

Otherwise eval pods reuse env layers built from the **old** base:

```powershell
gcloud artifacts docker tags list "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu" --format="value(tag)" | ForEach-Object { gcloud artifacts docker tags delete "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu:$_" --quiet }
```

```powershell
kubectl delete job -n eval-jobs -l "app=build-job,variant=cpu" --ignore-not-found
```

### 6.5 Restart build-worker

```powershell
kubectl rollout restart deployment/build-worker -n eval-platform
```

```powershell
kubectl rollout status deployment/build-worker -n eval-platform
```

### 6.6 Verify

See `instructions.md` §3 (health curl, test submission, `kubectl logs`).

---

## 7. Released scenarios (public engine + Colab only)

Separate from judging deploy. Via pip, participants get **only** the tutorial
pool + `duck_curve`; the other synthetic sandbox scenarios are served solely by
the authenticated mlai.au sandbox, and judging JSONs never leave the admin base
image. (The public repo history was wiped 2026-06-04 to purge leaked judging
JSONs — keep the public scenario surface minimal.)

1. Add/update the scenario under `Watt-The-Hack/scenarios/` (source of truth).
2. `bash scripts/sync_engine.sh "msg"` — bundles `tutorial/*` + `duck_curve.json`
   into the mirror (see its scenario-bundling allow-list), runs tests, pushes.
3. Tag the public repo (`v0.2.1`, etc.) and push the tag.
4. Bump `mlai-backend/requirements-engine.txt` to that tag.
5. Commit, push, `bash deploy.sh`.

To expose more public scenarios, widen the allow-list in `sync_engine.sh`.

---

## 8. Platform image only (gateway / workers code)

Not needed for engine or scenario JSON changes. See `instructions.md` §2 Step 6 (`docker/platform.Dockerfile` + rollout gateway/build-worker/eval-worker).

---

## Quick reference — “I changed X, what do I run?”

| Change | Minimum steps |
|---|---|
| Scenario JSON only | `sync_engine.sh` → push admin `scenarios/` → push mlai-backend `scenarios/` → §6 base image → `deploy.sh` for mlai |
| `template.py` only | `sync_templates.py` → commit `controller-templates.ts` → push `Watt-The-Hack` (Vercel) |
| Engine code only | `sync_engine.sh` → §6 base image |
| Baselines only | `update_scoring_baselines.py` → commit all repos → sync + pushes → §6 → Postgres upsert + refresh leaderboard |
| `eval_platform/runtime/run.py` | Commit admin → §6 base image (bust cache) |
| Unlock scenario on website | Django admin `WattTheHackSettings` only |

---

## Related docs

| File | Purpose |
|---|---|
| [`Submission-Pipeline/Watt-The-Hack-Admin/instructions.md`](../../../Submission-Pipeline/Watt-The-Hack-Admin/instructions.md) | GKE setup, image topology, rollback, troubleshooting |
| [`playtester/local-playtesting.md`](../../playtester/local-playtesting.md) | Local controller testing |
| [`thursday_before_event.md`](../../thursday_before_event.md) | Pre-event checklist (partial overlap) |
| [`ARCHITECTURE.md`](../../ARCHITECTURE.md) | Three-repo layout |
