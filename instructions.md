# Admin Server Ops — GKE on GCP

Practical playbook for keeping the admin evaluation server running on GKE. Every command is a single line — paste and run in PowerShell.

> **Full cross-repo pipeline** (sync engine, push scenarios to admin + mlai-backend, baselines, then this image flow): [`deploy-pipeline.md`](../../Watt-The-Hack/docs/development/deploy-pipeline.md)

> **Shell notes (Windows PowerShell 5.1):**
> - No `&&` chaining. Each step below is a separate command.
> - Bash scripts (`.sh`) are invoked via `bash scripts/foo.sh` — Git Bash handles them.

> **Setup variables to fill in once.** Set these PowerShell session vars at the top of your terminal so the rest of the commands work as-is:
>
> ```
> $env:PROJECT_ID="watt-the-hack-497202"; $env:REGION="australia-southeast2"; $env:CLUSTER="<your-cluster>"; $env:REPO="wth"
> ```
>
> Get cluster name from GCP console → Kubernetes Engine → Clusters. These vars only live for the current PowerShell session.

---

## 0. One-time setup (do this once per machine)

Authenticate gcloud, point kubectl at your cluster, configure Docker to push to Artifact Registry. Run each line separately:

```
gcloud auth login
```

```
gcloud config set project $env:PROJECT_ID
```

```
gcloud container clusters get-credentials $env:CLUSTER --region $env:REGION --project $env:PROJECT_ID
```

```
gcloud auth configure-docker "$($env:REGION)-docker.pkg.dev"
```

Configure Docker Desktop to allow HTTP pushes to `localhost:5000` (the in-cluster registry, accessed via port-forward). Docker Desktop → Settings → Docker Engine → add `"insecure-registries": ["localhost:5000"]` to the JSON, then Apply & Restart.

Sanity checks:

```
kubectl get nodes
```

```
gcloud artifacts repositories list --location=$env:REGION
```

---

## 1. One-time cluster setup (do this once per cluster)

Install nginx-ingress controller (required — your gateway is unreachable without it). Run each line separately:

```
helm repo add ingress-nginx https://kubernetes.github.io/ingress-nginx
```

```
helm repo update
```

```
helm upgrade --install ingress-nginx ingress-nginx/ingress-nginx --namespace ingress-nginx --create-namespace --set controller.service.type=LoadBalancer
```

Wait ~2 min for GCP to provision a LoadBalancer, then grab the public IP:

```
kubectl get svc -n ingress-nginx ingress-nginx-controller
```

Point your DNS A record at the `EXTERNAL-IP`, or use it directly with the `Host: eval.yourdomain.com` header.

Apply the platform manifests:

```
kubectl apply -f infra/k8s/00-namespaces.yaml -f infra/k8s/01-rbac.yaml -f infra/k8s/03-configmaps.yaml -f infra/k8s/04-network-policies.yaml -f infra/k8s/05-storage.yaml -f infra/k8s/06-databases.yaml -f infra/k8s/07-registry.yaml -f infra/k8s/08-platform.yaml -f infra/k8s/09-autoscaling.yaml
```

Set the LLM API key (only needed for agentic scenarios). This sends the key directly to the cluster's encrypted database. **Key name must be `OPENAI_API_KEY` (uppercase, underscore-separated)** — the eval worker references it by that exact name in `_eval_env`. Add `ANTHROPIC_API_KEY` the same way if you need Anthropic egress.

```
kubectl create secret generic llm-api-secret --namespace eval-jobs --from-literal=OPENAI_API_KEY="sk-proj-YOUR-REAL-KEY"
```

```
kubectl get secret llm-api-secret -n eval-jobs
```

---

## 2. Engine / scenario / runtime update flow (DO THIS when you change the engine, `scenarios/`, OR `eval_platform/runtime/run.py`)

### Image topology (read this first)

There are **three** images and **two** registries. Confusing them is the #1 source of "I deployed but nothing changed":

| Image | Built from | Lives in | Read by |
|---|---|---|---|
| `competition/python-cpu:2026` | `docker/base.Dockerfile` | **in-cluster registry** `registry.eval-platform.svc.cluster.local:5000` | Kaniko (as `FROM` base) |
| `competition/python-env-cpu:<sha256(requirements.txt)[:16]>` | Kaniko inside cluster | **Artifact Registry** `australia-southeast2-docker.pkg.dev/.../wth` | eval-jobs (the actual eval container) |
| `eval-platform:latest` | `docker/platform.Dockerfile` | Artifact Registry | gateway, build-worker, eval-worker, init containers |

Engine changes go into the **base image**. Kaniko then builds **env images** FROM it, one per unique `requirements.txt`. Env images are aggressively cached by content hash — if the cache still has an env image built from the OLD base, no rebuild happens and the new engine never lands. **You must bust the cache** (see Step 4).

The configmap variable `BASE_IMAGE_CPU` points at the in-cluster registry — not Artifact Registry. Pushing only to AR does nothing. You must also copy/push the base image into the in-cluster registry.

`BASE_IMAGE_CPU` is read by **build-worker** (which launches Kaniko Jobs), not eval-worker.

### Step 1 — sync from `Watt-The-Hack/` (engine + local scenario copy)

From inside `Watt-The-Hack/` (main repo):

```
bash scripts/sync_engine.sh "describe your change"
```

This copies `watt_the_hack/` to the public engine repo, runs tests, commits, and pushes. It also copies `scenarios/` into your local admin and mlai-backend checkouts and fast-forwards `engine-public-copy/`.

**You must still git-commit and push `scenarios/` in this admin repo and in mlai-backend** before building the image below. See `deploy-pipeline.md` §2–§3.

### Step 2 — build the base image and push to Artifact Registry

From inside `Watt-The-Hack-Admin/` (with committed `scenarios/` and up-to-date `engine-public-copy/`):

```
docker build -f docker/base.Dockerfile --build-arg ENGINE_VERSION=0.2.4 -t "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" .
```

The Dockerfile installs the engine from **PyPI** (`pip install "watt-the-hack==<ENGINE_VERSION>"`; the default is the `ARG ENGINE_VERSION` in the Dockerfile, overridden by `--build-arg` in `deploy.ps1`). `engine-public-copy/` and `sync_engine.sh` are **no longer used for the engine**. To ship a new engine: publish it to PyPI (a push to the public repo's `main` auto-publishes via `publish.yml`), then bump `ENGINE_VERSION` in `docker/base.Dockerfile` **and** `deploy.ps1` and run `deploy.ps1`.

Smoke-test the built image before pushing:

```
docker run --rm --entrypoint python "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" -c "from watt_the_hack.simulation.boot import boot_scenario, scenario_steps; from watt_the_hack.simulation.strategy import resolve_strategy_from_path; print('engine imports ok')"
```

```
docker push "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026"
```

> The tag is fixed at `:2026` (the YAML hardcodes it). No SHA-based tags — just overwrite the existing one.
>
> If the build fails with `fatal: could not read Username for 'https://github.com'`, the engine repo URL in `docker/base.Dockerfile` is wrong. The correct URL is `Watt-The-Hack-Engine-Public.git` (NOT `Watt-The-Hack-Public-Engine.git` — words easy to swap).

### Step 3 — copy the base image into the in-cluster registry

Kaniko pulls FROM `registry.eval-platform.svc.cluster.local:5000`, which is only reachable inside the cluster. Two ways to update it:

**Option A (recommended, no laptop port-forward):** Use the in-cluster `crane` Job to copy AR → in-cluster registry. The Job reads its GCP token from a Kubernetes Secret (`crane-gcp-token` in `eval-platform`). The YAML never carries a credential; you only refresh the Secret.

Create or refresh the Secret (the gcloud access token has a 1 h TTL, so re-run this before every deploy):

```
kubectl create secret generic crane-gcp-token --namespace eval-platform --from-literal=token=(gcloud auth print-access-token) --dry-run=client -o yaml | kubectl apply -f -
```

Then:

```
kubectl delete job copy-base-image -n eval-platform --ignore-not-found
```

```
kubectl apply -f infra/k8s/copy-base.yaml
```

```
kubectl wait --for=condition=complete job/copy-base-image -n eval-platform --timeout=300s
```

**Option B (port-forward + docker push, laptop):** Slower but no token surgery.

```
kubectl port-forward svc/registry 5000:5000 -n eval-platform
```

In a second terminal:

```
docker tag "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" localhost:5000/competition/python-cpu:2026
```

```
docker push localhost:5000/competition/python-cpu:2026
```

Requires `localhost:5000` in Docker Desktop's insecure-registries (see §0). Kill the port-forward when done.

### Step 4 — bust the env-image cache (critical — easy to forget)

The build worker keys env images by `sha256(requirements.txt)[:16]`. If a previous submission already produced that env image, Kaniko is skipped and the eval reuses the OLD env (built FROM the old base). You must delete every cached env tag and the old Kaniko build Jobs so Kaniko rebuilds against the new base:

```
gcloud artifacts docker tags list "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu" --format="value(tag)" | ForEach-Object { gcloud artifacts docker tags delete "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu:$_" --quiet }
```

```
kubectl delete job -n eval-jobs -l "app=build-job,variant=cpu" --ignore-not-found
```

(Repeat with `python-env-cuda` if you have GPU submissions.)

### Step 5 — restart the build-worker so it re-reads the configmap

Only needed if you also changed the configmap. Harmless either way:

```
kubectl rollout restart deployment/build-worker -n eval-platform
```

```
kubectl rollout status deployment/build-worker -n eval-platform
```

That's it. Submit a test job and confirm it goes `BUILDING → EVALUATING → COMPLETED` — see §3.

### Step 6 (separate) — Update eval-platform image

Only needed if you change the gateway, build-worker, or eval-worker code in `eval_platform/` (NOT engine, NOT `eval_platform/runtime/run.py` — those live in the base image):

```
docker build -f docker/platform.Dockerfile -t "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/eval-platform:latest" .
```

```
docker push "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/eval-platform:latest"
```

```
kubectl rollout restart deployment/eval-gateway deployment/build-worker deployment/eval-worker -n eval-platform
```

---

## 3. Verify what's running

Check the live ingress IP:

```
$env:INGRESS_IP = (kubectl get svc -n ingress-nginx ingress-nginx-controller -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
```

```
echo $env:INGRESS_IP
```

Gateway health:

```
curl.exe -H "Host: eval.yourdomain.com" "http://$($env:INGRESS_IP)/health"
```

Submit a test job (see `../Watt-The-Hack-Playtesting/submit.py` for a working PowerShell-friendly example using team `00000000-0000-0000-0000-000000000001` / token `test-token-123`).

Recent eval jobs:

```
kubectl get jobs -n eval-jobs --sort-by=.metadata.creationTimestamp
```

Tail worker logs:

```
kubectl logs -n eval-platform deployment/build-worker --tail=100 -f
```

```
kubectl logs -n eval-platform deployment/eval-worker --tail=100 -f
```

Check the engine version baked into the live base image:

```
kubectl run engine-check --rm -it --restart=Never --image="$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" --command -- python -c "from watt_the_hack.engine.engine import Engine; e = Engine(); print('inverter_kw=', e.config.max_inverter_kw, 'fcas_rate=', e.config.fcas_revenue_per_kw_per_hour)"
```

---

## 4. Rollback (if a deploy breaks scoring)

The tag is fixed at `:2026` so there's no per-build SHA to roll back to. Two options:

**Re-push from a known-good commit.** From `Watt-The-Hack-Admin/` checked out at the prior known-good commit, repeat §2 Steps 2–4 (rebuild base, copy into cluster, bust env cache). The `Watt-The-Hack-Engine-Public` repo also needs to be checked out at the matching prior commit before the base build runs — see its git log.

**Pin to a previous image digest.** If the prior base image is still in Artifact Registry (it usually is — pushes don't delete the prior digest, just the tag):

```
gcloud artifacts docker images list "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu" --include-tags --sort-by="~UPDATE_TIME" --limit=5
```

Pick the second-most-recent digest, then retag:

```
gcloud artifacts docker tags add "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu@sha256:<digest>" "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026"
```

Then re-run §2 Steps 3–5 (copy into cluster, bust env cache, restart build-worker). In-flight eval Jobs finish on whatever image they started with.

---

## 5. Common issues

**Ingress has no `ADDRESS`.** nginx-ingress controller not installed, or the GCP LoadBalancer hasn't provisioned yet. Re-run the helm command in §1, then:

```
kubectl describe svc -n ingress-nginx ingress-nginx-controller
```

Look for quota errors at the bottom.

**Submission stuck in `BUILDING`.** Kaniko Job failed inside `eval-jobs` namespace.

```
kubectl get jobs -n eval-jobs --selector=app=build-job
```

```
kubectl logs -n eval-jobs job/<JOB_NAME> -c kaniko
```

Most common: bad `requirements.txt` from participant (error message goes back to them via the gateway).

**Submission reaches `EVALUATING` then fails immediately with `EVAL_FAILED: 'class_name'`.** The deployed base image has stale `run.py` that uses `meta["class_name"]` bracket access and crashes when the submission provides `function_name` instead. Re-run §2 Steps 2–4 (the bracket-access bug was fixed in `_load_strategy_entrypoint`; bust the env cache to force Kaniko to rebuild against the new base).

**Submission stuck `EVALUATING` indefinitely.** Eval Pod stuck in init or pulling image.

```
kubectl get pods -n eval-jobs
```

```
kubectl describe pod -n eval-jobs <eval-pod-name>
```

`ImagePullBackOff` on the env image means Kaniko's destination push failed silently — check the build worker logs.

**Eval pod errors with `ModuleNotFoundError: No module named 'watt_the_hack'`.** Base image was built before the engine repo had the latest sync. Re-run §2 Step 1 (sync_engine.sh), then Steps 2–4.

**Docker build fails on `pip install git+https://github.com/...Engine-Public.git`** with `could not read Username`. Engine URL in `base.Dockerfile` is wrong (words swapped — should be `Engine-Public`, not `Public-Engine`).

**`kubectl exec postgres-0 -- psql -U eval_platform` fails with role does not exist.** The user is `eval`, not `eval_platform`. Full command:

```
kubectl exec postgres-0 -n eval-platform -- psql -U eval -d evaldb -c "SELECT id, name FROM teams;"
```

**LLM call returns `connection refused`.** Submission flagged `llm_required=false` — eval pod has zero-egress NetworkPolicy. Re-submit with `llm_required=true`.

**API key not found in pod.**

```
kubectl get secret llm-api-secret -n eval-jobs -o jsonpath='{.data}'
```

If empty, re-run the `kubectl create secret` command in §1.

**Want to inspect a finished eval pod's logs but the pod is gone.** `ttl_seconds_after_finished=3600` on Jobs — they're cleaned up after 1 h. If you need longer retention, increase the TTL in the eval job spec inside `eval_worker.py`. For active investigation, set `kubectl get jobs -n eval-jobs -w` immediately after submitting and grab logs while the pod is alive.
