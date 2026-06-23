# Agent Base Image Deployment — Commands Only

**Use this for automation/scripting.** For detailed explanations, see `DEPLOY_BASE_IMAGE_COMPREHENSIVE.md`.

---

## Configuration

```powershell
$env:REGION = "australia-southeast2"
$env:PROJECT_ID = "watt-the-hack-497202"
$env:REPO = "wth"
$env:DOMAIN = "eval.eliascorp.org"  # Your domain or IP
```

---

## Build & Push

```powershell
# Build locally
docker build -f docker/base.Dockerfile -t "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" .

# Smoke test (recommended)
docker run --rm --entrypoint python "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" -c "from watt_the_hack.simulation.boot import boot_scenario; print('ok')"

# Push to Artifact Registry
docker push "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026"
```

---

## Copy to In-Cluster Registry & Deploy

```powershell
# Refresh GCP token (valid for ~1 hour)
$token = gcloud auth print-access-token
kubectl create secret generic crane-gcp-token --namespace eval-platform --from-literal=token=$token --dry-run=client -o yaml | kubectl apply -f -

# Delete old copy job
kubectl delete job copy-base-image -n eval-platform --ignore-not-found

# Start new copy job
kubectl apply -f infra/k8s/copy-base.yaml

# Wait for completion (timeout 5 min)
kubectl wait --for=condition=complete job/copy-base-image -n eval-platform --timeout=300s
```

---

## Bust Kaniko Cache & Restart

```powershell
# Delete old env-cpu tags
gcloud artifacts docker tags list "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu" --format="value(tag)" | ForEach-Object { gcloud artifacts docker tags delete "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu:$_" --quiet }

# Delete stale build jobs
kubectl delete job -n eval-jobs -l "app=build-job,variant=cpu" --ignore-not-found

# Restart build-worker
kubectl rollout restart deployment/build-worker -n eval-platform

# Wait for rollout
kubectl rollout status deployment/build-worker -n eval-platform
```

---

## Verify

```powershell
# Health check
$ip = kubectl get svc -n ingress-nginx ingress-nginx-controller -o jsonpath="{.status.loadBalancer.ingress[0].ip}"
curl -H "Host: $($env:DOMAIN)" http://$ip/health

# Build worker logs
kubectl logs -n eval-platform deployment/build-worker --tail=20

# Optional: test with real submission
# Upload test.zip to http://$env:DOMAIN/submit
```

---

## One-Shot Complete (Copy-Paste)

Run this in one PowerShell session to go from code to deployed:

```powershell
# Config
$env:REGION = "australia-southeast2"
$env:PROJECT_ID = "watt-the-hack-497202"
$env:REPO = "wth"
$env:DOMAIN = "eval.eliascorp.org"

# Build & push
docker build -f docker/base.Dockerfile -t "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" .
docker push "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026"

# Copy to cluster
$token = gcloud auth print-access-token
kubectl create secret generic crane-gcp-token --namespace eval-platform --from-literal=token=$token --dry-run=client -o yaml | kubectl apply -f -
kubectl delete job copy-base-image -n eval-platform --ignore-not-found
kubectl apply -f infra/k8s/copy-base.yaml
kubectl wait --for=condition=complete job/copy-base-image -n eval-platform --timeout=300s

# Bust cache & restart
gcloud artifacts docker tags list "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu" --format="value(tag)" | ForEach-Object { gcloud artifacts docker tags delete "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu:$_" --quiet }
kubectl delete job -n eval-jobs -l "app=build-job,variant=cpu" --ignore-not-found
kubectl rollout restart deployment/build-worker -n eval-platform
kubectl rollout status deployment/build-worker -n eval-platform

# Verify
$ip = kubectl get svc -n ingress-nginx ingress-nginx-controller -o jsonpath="{.status.loadBalancer.ingress[0].ip}"
curl -H "Host: $($env:DOMAIN)" http://$ip/health
Write-Host "Deployment complete. Cluster is ready."
```

---

## Exit Codes

All commands should exit with code `0` on success. If any fails, check `DEPLOY_BASE_IMAGE_COMPREHENSIVE.md` § Troubleshooting.

```powershell
# Check exit code after each command
if ($LASTEXITCODE -ne 0) { Write-Host "FAILED: $($LASTEXITCODE)" }
```

---

## Common Issues Quick Fixes

| Issue | Command |
|-------|---------|
| Copy job timeout | Refresh token: `$token = gcloud auth print-access-token; kubectl create secret generic crane-gcp-token ...` |
| Stale engine in evals | Run "Bust Kaniko Cache & Restart" section above |
| Gateway unreachable | Get IP: `kubectl get svc -n ingress-nginx ingress-nginx-controller` |
| Build worker unhealthy | `kubectl logs -n eval-platform deployment/build-worker` |

See full troubleshooting in `DEPLOY_BASE_IMAGE_COMPREHENSIVE.md`.
