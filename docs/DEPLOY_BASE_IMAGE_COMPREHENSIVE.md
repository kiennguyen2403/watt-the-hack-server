# Comprehensive Base Image Deployment Guide

## Overview

This guide walks through the complete process of building and deploying a new base image to the GKE evaluation cluster. This is required whenever you update:
- Engine code (`watt_the_hack/`)
- Scenario definitions (`scenarios/`)
- Runtime code (`eval_platform/runtime/run.py`)

## Architecture Overview

The deployment uses three Docker images across two registries:

| Image | Purpose | Built from | Lives in | Used by |
|---|---|---|---|---|
| `competition/python-cpu:2026` | **Base image** — Python + engine + scenarios | `docker/base.Dockerfile` | **In-cluster registry** `registry.eval-platform.svc.cluster.local:5000` | Kaniko (as FROM layer) |
| `competition/python-env-cpu:<sha256>` | **Environment image** — base + user deps + submission code | Kaniko job | **Artifact Registry** (GCP) | eval-jobs pods |
| `eval-platform:latest` | **Platform image** — gateway, workers | `docker/platform.Dockerfile` | **Artifact Registry** (GCP) | gateway, build-worker, eval-worker |

**Key insight:** The base image lives in the *in-cluster* registry (fast, local). Env images live in Artifact Registry (external, pushed by Kaniko). If you only push to Artifact Registry, the cluster never sees it.

---

## Phase 1: Setup (One-time per session)

### 1.1 Set Environment Variables

These variables configure your GCP project, region, and artifact repository. They're session-scoped (lost when you close PowerShell).

```powershell
$env:REGION = "australia-southeast2"
$env:PROJECT_ID = "watt-the-hack-497202"
$env:REPO = "wth"
```

**What each variable means:**
- `REGION`: GCP region where your Artifact Registry lives
- `PROJECT_ID`: GCP project ID (found in GCP Console)
- `REPO`: Name of your Artifact Registry repository

**Why needed:** The Docker build and push commands construct full image paths like:
```
australia-southeast2-docker.pkg.dev/watt-the-hack-497202/wth/competition/python-cpu:2026
```

---

## Phase 2: Build (Local)

### 2.1 Build the Base Image Locally

```powershell
docker build -f docker/base.Dockerfile -t "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" .
```

**What this does:**
1. Reads `docker/base.Dockerfile` in the current directory
2. Executes all `RUN`, `COPY`, `ADD` commands
3. Installs Python, engine code (`pip install watt-the-hack` from PyPI), and all scenarios (from `scenarios/`)
4. Tags the resulting image with the full Artifact Registry path
5. Stores it in your local Docker daemon

**Why it's called "base":**
- Contains only what every submission needs (Python 3.11, engine, scenarios)
- Does NOT contain user code (that's added by Kaniko per submission)
- Used as the `FROM` layer by Kaniko when building env images

**Build time:** ~5-10 minutes (depends on internet/disk speed)

**Common failure:** `fatal: could not read Username for 'https://github.com'`
- Cause: `docker/base.Dockerfile` has wrong engine repo URL
- Fix: Check the URL — should be `Watt-The-Hack-Engine-Public.git` (not `Watt-The-Hack-Public-Engine.git`)

### 2.2 Smoke Test (Optional but Recommended)

```powershell
docker run --rm --entrypoint python "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" -c "from watt_the_hack.simulation.boot import boot_scenario; print('ok')"
```

**What this does:**
1. Starts a new container from the image you just built
2. Runs the Python command: import the scenario boot module
3. Prints "ok" if successful, otherwise shows an import error
4. Automatically deletes the container when done (`--rm`)

**Why test:**
- Catches missing dependencies, syntax errors, or broken imports *before* deployment
- Takes 10-15 seconds — much faster than discovering the error in production

**Expected output:**
```
ok
```

If you see an error like `ModuleNotFoundError`, the Dockerfile is missing a dependency or the `engine-public-copy/` checkout is stale.

---

## Phase 3: Push to Artifact Registry

### 3.1 Push the Image

```powershell
docker push "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026"
```

**What this does:**
1. Compresses and uploads each layer of your local image to GCP Artifact Registry
2. Registers the tag `:2026` pointing to this image
3. Makes it available for the next step (copying into cluster)

**Push time:** ~30-60 seconds (depends on layer sizes and internet)

**Why push to Artifact Registry:**
- Artifact Registry is GCP's managed Docker registry
- Has finer auth controls than Docker Hub
- The crane tool (next step) reads from here with GCP credentials

**Note:** The tag is fixed at `:2026` — you're overwriting the previous version. If you need to keep old versions, add a unique suffix (but then update `BASE_IMAGE_CPU` in `03-configmaps.yaml`).

---

## Phase 4: Copy to In-Cluster Registry

The in-cluster registry (`localhost:5000` when port-forwarded, or `registry.eval-platform.svc.cluster.local:5000` from inside the cluster) is where Kaniko reads the base image. This step copies from Artifact Registry to the in-cluster registry.

### 4.1 Refresh GCP Authentication Token

```powershell
$token = gcloud auth print-access-token
kubectl create secret generic crane-gcp-token --namespace eval-platform --from-literal=token=$token --dry-run=client -o yaml | kubectl apply -f -
```

**What this does:**
1. `gcloud auth print-access-token`: Gets a fresh GCP access token from your local gcloud credentials
2. `kubectl create secret`: Creates/updates a Kubernetes secret named `crane-gcp-token` in the `eval-platform` namespace
3. The secret stores the token with key `token` (used by the crane copy job)

**Why refresh:**
- GCP tokens expire after ~1 hour
- If the token in the secret is stale, the copy job fails with `UNAUTHORIZED: authentication failed`
- The previous copy job might have taken 60+ minutes, expiring the token

**One-liner alternative:**
```powershell
kubectl create secret generic crane-gcp-token --namespace eval-platform --from-literal="token=$(gcloud auth print-access-token)" --dry-run=client -o yaml | kubectl apply -f -
```

### 4.2 Delete Old Copy Job (Cleanup)

```powershell
kubectl delete job copy-base-image -n eval-platform --ignore-not-found
```

**What this does:**
1. Finds the `copy-base-image` job in the `eval-platform` namespace
2. Deletes it (if it exists; `--ignore-not-found` doesn't error if it doesn't)
3. Prevents multiple concurrent copy jobs from conflicting

**Why needed:**
- If a previous copy job failed, it's still in the cluster
- Running a new job while the old one exists can cause confusion
- Safe to run even if no old job exists

### 4.3 Apply New Copy Job

```powershell
kubectl apply -f infra/k8s/copy-base.yaml
```

**What this does:**
1. Reads the Kubernetes Job definition from `infra/k8s/copy-base.yaml`
2. Creates a pod that runs the `crane` tool (Google's image copier)
3. The crane command: login to Artifact Registry, then copy the image into the in-cluster registry
4. Pod runs until the copy completes or fails

**Job definition (in `copy-base.yaml`):**
```yaml
command:
  - sh
  - -c
  - |
    crane auth login australia-southeast2-docker.pkg.dev -u $CRANE_USERNAME -p $CRANE_PASSWORD && \
    crane copy --insecure australia-southeast2-docker.pkg.dev/watt-the-hack-497202/wth/competition/python-cpu:2026 \
               registry.eval-platform.svc.cluster.local:5000/competition/python-cpu:2026
```

The `--insecure` flag allows HTTP (not HTTPS) to the in-cluster registry.

### 4.4 Wait for Copy Job to Complete

```powershell
kubectl wait --for=condition=complete job/copy-base-image -n eval-platform --timeout=300s
```

**What this does:**
1. Polls the job status every second
2. Waits until the job reaches `condition=complete` (success) or `Failed`
3. Times out after 300 seconds (5 minutes) if still running

**Exit code:**
- `0`: Job completed successfully
- `1`: Job failed or timeout exceeded

**Typical time:** 30-120 seconds (depends on image size and network)

**If it times out:**
```powershell
kubectl describe job copy-base-image -n eval-platform
kubectl logs -n eval-platform -l job-name=copy-base-image
```

---

## Phase 5: Bust Kaniko Cache

When you build a new base image, Kaniko still has cached layers from the old base. If you don't clear the cache, Kaniko rebuilds submission images with the OLD base. This phase forces cache invalidation.

### 5.1 Delete Old Env Image Tags

```powershell
gcloud artifacts docker tags list "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu" --format="value(tag)" | ForEach-Object { gcloud artifacts docker tags delete "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu:$_" --quiet }
```

**What this does:**
1. Lists all tags of the `python-env-cpu` image in Artifact Registry
2. Deletes each tag (this removes references but keeps layer data in storage)

**Why:**
- Kaniko caches based on layer content hash
- If an old `python-env-cpu:abc123` tag exists (built from old base), Kaniko might reuse it
- Deleting the tag forces Kaniko to rebuild from scratch

**Safety:** Just deletes tags, not actual layer data (GCP keeps layers for 30 days by default)

### 5.2 Delete Stale Build Jobs

```powershell
kubectl delete job -n eval-jobs -l "app=build-job,variant=cpu" --ignore-not-found
```

**What this does:**
1. Finds all jobs in the `eval-jobs` namespace with labels `app=build-job` and `variant=cpu`
2. Deletes them (these are Kaniko jobs that ran before the cache bust)
3. Prevents stale pods from interfering

**Why:**
- Each build job is a Kaniko pod with its own local cache
- Old pods might be pending or completed; deleting them clears their cache
- Next submission will spin up fresh build pods

---

## Phase 6: Restart Build Worker

### 6.1 Restart the Deployment

```powershell
kubectl rollout restart deployment/build-worker -n eval-platform
```

**What this does:**
1. Tells Kubernetes to restart all pods in the `build-worker` deployment
2. Kubernetes terminates old pods and spins up new ones
3. New pods get fresh env vars and connection state

**Why:**
- Build worker caches config (including `BASE_IMAGE_CPU`)
- After copying the new base image, build-worker needs to know about it
- Restarting ensures it reads the fresh configmap

### 6.2 Monitor Rollout

```powershell
kubectl rollout status deployment/build-worker -n eval-platform
```

**What this does:**
1. Polls the rollout status
2. Waits until all pods are ready
3. Returns when finished (or timeout)

**Expected output:**
```
deployment "build-worker" successfully rolled out
```

**Typical time:** 10-30 seconds

---

## Phase 7: Verify

### 7.1 Check Gateway Health

```powershell
$ip = kubectl get svc -n ingress-nginx ingress-nginx-controller -o jsonpath="{.status.loadBalancer.ingress[0].ip}"
curl -H "Host: eval.eliascorp.org" http://$ip/health
```

**What this does:**
1. Gets the external IP of the ingress LoadBalancer
2. Hits the `/health` endpoint with the correct `Host` header
3. Should return `200 OK` with a JSON payload

**Expected response:**
```json
{"status": "ok"}
```

### 7.2 Check Build Worker Logs

```powershell
kubectl logs -n eval-platform deployment/build-worker --tail=20
```

**What this does:**
1. Fetches the last 20 lines of build-worker logs
2. Shows current status (should say "consuming submission.build")

**Expected output:**
```
2026-06-03 08:02:42,631 INFO [__main__] Build worker starting…
2026-06-03 08:02:42,783 INFO [eval_platform.infra] DB pool ready (min=1 max=5)
2026-06-03 08:02:42,840 INFO [__main__] Build worker consuming submission.build (prefetch=2)
```

### 7.3 Optional: Test with Real Submission

1. Go to `eval.eliascorp.org` (or your domain)
2. Upload a test ZIP file
3. Wait for build + evaluation
4. Check logs: `kubectl logs -n eval-jobs -f` to see eval pod

---

## Troubleshooting

### Build failed with import error

**Symptom:** `docker build` fails or smoke test shows `ModuleNotFoundError`

**Cause:** `engine-public-copy/` is stale or missing dependencies

**Fix:**
```powershell
# From Watt-The-Hack repo
bash scripts/sync_engine.sh "rebuild"
# Then rebuild base image
```

### Copy job timed out with UNAUTHORIZED

**Symptom:** `kubectl logs` shows `UNAUTHORIZED: authentication failed`

**Cause:** GCP token expired (> 1 hour old)

**Fix:** Refresh token and retry:
```powershell
$token = gcloud auth print-access-token
kubectl create secret generic crane-gcp-token --namespace eval-platform --from-literal=token=$token --dry-run=client -o yaml | kubectl apply -f -

kubectl delete job copy-base-image -n eval-platform --ignore-not-found
kubectl apply -f infra/k8s/copy-base.yaml
kubectl wait --for=condition=complete job/copy-base-image -n eval-platform --timeout=300s
```

### Submissions still use old engine

**Symptom:** New code not reflected in eval results

**Cause:** Kaniko cache not busted

**Fix:** Run Phase 5 again:
```powershell
gcloud artifacts docker tags list "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu" --format="value(tag)" | ForEach-Object { gcloud artifacts docker tags delete "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu:$_" --quiet }

kubectl delete job -n eval-jobs -l "app=build-job,variant=cpu" --ignore-not-found

kubectl rollout restart deployment/build-worker -n eval-platform
kubectl rollout status deployment/build-worker -n eval-platform
```

### Build pod stuck or pending

**Symptom:** `kubectl get pods -n eval-jobs` shows pods in `Pending` or `Unknown`

**Fix:**
```powershell
# Check events
kubectl describe pod <pod-name> -n eval-jobs

# Force restart
kubectl delete pod <pod-name> -n eval-jobs
```

---

## Complete Checklist (Copy-Paste Ready)

```powershell
# ───────────────────────────────────────────────────────────────────
# Phase 1: Setup
# ───────────────────────────────────────────────────────────────────
$env:REGION = "australia-southeast2"
$env:PROJECT_ID = "watt-the-hack-497202"
$env:REPO = "wth"

# ───────────────────────────────────────────────────────────────────
# Phase 2: Build
# ───────────────────────────────────────────────────────────────────
docker build -f docker/base.Dockerfile -t "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" .

# Smoke test
docker run --rm --entrypoint python "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" -c "from watt_the_hack.simulation.boot import boot_scenario; print('ok')"

# ───────────────────────────────────────────────────────────────────
# Phase 3: Push to Artifact Registry
# ───────────────────────────────────────────────────────────────────
docker push "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026"

# ───────────────────────────────────────────────────────────────────
# Phase 4: Copy to In-Cluster Registry
# ───────────────────────────────────────────────────────────────────
$token = gcloud auth print-access-token
kubectl create secret generic crane-gcp-token --namespace eval-platform --from-literal=token=$token --dry-run=client -o yaml | kubectl apply -f -

kubectl delete job copy-base-image -n eval-platform --ignore-not-found

kubectl apply -f infra/k8s/copy-base.yaml

kubectl wait --for=condition=complete job/copy-base-image -n eval-platform --timeout=300s

# ───────────────────────────────────────────────────────────────────
# Phase 5: Bust Kaniko Cache
# ───────────────────────────────────────────────────────────────────
gcloud artifacts docker tags list "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu" --format="value(tag)" | ForEach-Object { gcloud artifacts docker tags delete "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu:$_" --quiet }

kubectl delete job -n eval-jobs -l "app=build-job,variant=cpu" --ignore-not-found

# ───────────────────────────────────────────────────────────────────
# Phase 6: Restart Build Worker
# ───────────────────────────────────────────────────────────────────
kubectl rollout restart deployment/build-worker -n eval-platform

kubectl rollout status deployment/build-worker -n eval-platform

# ───────────────────────────────────────────────────────────────────
# Phase 7: Verify
# ───────────────────────────────────────────────────────────────────
$ip = kubectl get svc -n ingress-nginx ingress-nginx-controller -o jsonpath="{.status.loadBalancer.ingress[0].ip}"
curl -H "Host: eval.eliascorp.org" http://$ip/health

kubectl logs -n eval-platform deployment/build-worker --tail=20
```

---

## Quick Reference

| Action | Command |
|--------|---------|
| Build | `docker build -f docker/base.Dockerfile -t ... .` |
| Test | `docker run --rm --entrypoint python ... -c "from watt_the_hack.simulation.boot import boot_scenario; print('ok')"` |
| Push | `docker push ...` |
| Refresh token | `$token = gcloud auth print-access-token; kubectl create secret generic crane-gcp-token ... --from-literal=token=$token ...` |
| Start copy | `kubectl apply -f infra/k8s/copy-base.yaml` |
| Wait for copy | `kubectl wait --for=condition=complete job/copy-base-image -n eval-platform --timeout=300s` |
| Bust cache | `gcloud artifacts docker tags list ... \| ForEach-Object { gcloud artifacts docker tags delete ... }` |
| Delete jobs | `kubectl delete job -n eval-jobs -l "app=build-job,variant=cpu" --ignore-not-found` |
| Restart worker | `kubectl rollout restart deployment/build-worker -n eval-platform` |
| Check health | `curl -H "Host: eval.eliascorp.org" http://$ip/health` |
