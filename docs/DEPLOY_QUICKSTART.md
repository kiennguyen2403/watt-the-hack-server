# Base Image Deployment — Quick Start

**Quickest reference for deploying a new base image to GKE.**

Working directory: `Watt-The-Hack-Admin/`

---

## When to Use This

Deploy a new base image whenever you've:
- [ ] Updated engine code (`watt_the_hack/`) via `sync_engine.sh` from main repo
- [ ] Updated scenarios (committed + pushed in this repo and mlai-backend)
- [ ] Updated runtime (`eval_platform/runtime/run.py`)
- [ ] And you want eval jobs to use the new code immediately

---

## Prerequisites

1. **gcloud CLI:** `gcloud auth login` (one time)
2. **Docker:** Running and authenticated to GCP: `gcloud auth configure-docker australia-southeast2-docker.pkg.dev`
3. **kubectl:** Connected to cluster: `kubectl get nodes` (should show nodes)
4. **Environment:** Set once per session:
   ```powershell
   $env:REGION = "australia-southeast2"
   $env:PROJECT_ID = "watt-the-hack-497202"
   $env:REPO = "wth"
   ```

---

## Steps (5 min + build time)

### 1️⃣ Build & Push (Local Docker)
```powershell
# Build
docker build -f docker/base.Dockerfile -t "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" .

# Push
docker push "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026"
```
⏱️ ~10 min build + 1 min push

### 2️⃣ Copy to Cluster & Deploy
```powershell
$token = gcloud auth print-access-token
kubectl create secret generic crane-gcp-token --namespace eval-platform --from-literal=token=$token --dry-run=client -o yaml | kubectl apply -f -

kubectl delete job copy-base-image -n eval-platform --ignore-not-found
kubectl apply -f infra/k8s/copy-base.yaml
kubectl wait --for=condition=complete job/copy-base-image -n eval-platform --timeout=300s
```
⏱️ ~2 min

### 3️⃣ Bust Cache & Restart
```powershell
gcloud artifacts docker tags list "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu" --format="value(tag)" | ForEach-Object { gcloud artifacts docker tags delete "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu:$_" --quiet }

kubectl delete job -n eval-jobs -l "app=build-job,variant=cpu" --ignore-not-found

kubectl rollout restart deployment/build-worker -n eval-platform
kubectl rollout status deployment/build-worker -n eval-platform
```
⏱️ ~1 min

### 4️⃣ Verify
```powershell
$ip = kubectl get svc -n ingress-nginx ingress-nginx-controller -o jsonpath="{.status.loadBalancer.ingress[0].ip}"
curl -H "Host: eval.eliascorp.org" http://$ip/health
```
Should return `200 OK`.

---

## Gotchas

⚠️ **Token expires after ~1 hour** — If copy job times out, refresh token and retry step 2.

⚠️ **Must bust cache** — If you skip step 3, eval pods will use the OLD base image.

⚠️ **Domain/IP** — Replace `eval.eliascorp.org` with your actual domain or use the LoadBalancer IP.

---

## Need More Detail?

- **Full explanation of each step:** [`DEPLOY_BASE_IMAGE_COMPREHENSIVE.md`](DEPLOY_BASE_IMAGE_COMPREHENSIVE.md)
- **Agent automation:** [`AGENT_DEPLOY_BASE_IMAGE.md`](AGENT_DEPLOY_BASE_IMAGE.md)
- **Troubleshooting:** See comprehensive guide § Troubleshooting
- **GCP/ingress/network details:** `instructions.md` (existing)

---

## Success Criteria

- ✅ Build exits with code 0
- ✅ Push completes without errors
- ✅ Copy job condition complete within 5 min
- ✅ Health endpoint returns 200 OK
- ✅ Build-worker logs show "consuming submission.build"
- ✅ Submit test ZIP → evaluates with new code
