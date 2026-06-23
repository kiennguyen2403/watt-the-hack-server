# Base Image Deployment — Documentation Index

Navigation guide for deploying engine/scenario changes to production GKE cluster.

---

## Which Doc Should I Read?

### 🚀 **I just want to deploy now** → [`DEPLOY_QUICKSTART.md`](DEPLOY_QUICKSTART.md)
- 5 steps, minimal explanations
- Copy-paste commands for the most common workflow
- ~15 minutes end-to-end (including build time)

### 📚 **I want to understand what each command does** → [`DEPLOY_BASE_IMAGE_COMPREHENSIVE.md`](DEPLOY_BASE_IMAGE_COMPREHENSIVE.md)
- Complete architecture overview
- Detailed breakdown of every phase
- Troubleshooting section
- Why each step matters
- Best for learning or debugging

### 🤖 **I'm building an agent/script** → [`AGENT_DEPLOY_BASE_IMAGE.md`](AGENT_DEPLOY_BASE_IMAGE.md)
- Just the commands, structured for automation
- One-shot complete deployment script
- Exit codes and error handling
- For CI/CD or scheduled deploys

### 📖 **I need general GCP/Kubernetes setup** → [`instructions.md`](../instructions.md)
- One-time machine setup (gcloud, kubectl, Docker)
- One-time cluster setup (ingress, namespaces)
- GCP-specific details (LLM keys, storage)
- Network troubleshooting

### 🔄 **I'm doing the full cross-repo sync** → [`deploy-pipeline.md`](deploy-pipeline.md)
- Syncing engine from main `Watt-The-Hack/` repo
- Updating scenarios in admin + mlai-backend
- Updating baselines
- Syncing frontend templates
- **Then** use [`DEPLOY_QUICKSTART.md`](DEPLOY_QUICKSTART.md) for the final image build step

---

## Workflow by Scenario

### Scenario A: I changed engine/scenarios and want to deploy

**Step 1 (if in `Watt-The-Hack/` repo):**
```bash
bash scripts/sync_engine.sh "describe your change"
```
Then commit + push `scenarios/` in admin and mlai-backend repos.

**Step 2:** From `Watt-The-Hack-Admin/`:
- Read: [`DEPLOY_QUICKSTART.md`](DEPLOY_QUICKSTART.md)
- Or use: [`AGENT_DEPLOY_BASE_IMAGE.md`](AGENT_DEPLOY_BASE_IMAGE.md)

### Scenario B: Something is broken, I need to understand what happened

- Read: [`DEPLOY_BASE_IMAGE_COMPREHENSIVE.md`](DEPLOY_BASE_IMAGE_COMPREHENSIVE.md) § Troubleshooting
- Or check cluster: `kubectl logs -n eval-platform deployment/build-worker`

### Scenario C: I'm setting up a new machine

- Read: [`instructions.md`](../instructions.md) § 0. One-time setup

### Scenario D: I want to automate deployments

- Use: [`AGENT_DEPLOY_BASE_IMAGE.md`](AGENT_DEPLOY_BASE_IMAGE.md)
- Recommended: Set as scheduled job or CI/CD step with error handling

---

## Key Concepts (Quick Ref)

| Term | Meaning |
|------|---------|
| **Base image** | `python-cpu:2026` — Python + engine + scenarios. Lives in in-cluster registry. |
| **Env image** | Per-submission image (base + user code). Built by Kaniko, stored in Artifact Registry. |
| **Kaniko** | Tool that builds Docker images inside Kubernetes. Caches aggressively. |
| **Artifact Registry** | GCP's managed Docker registry (`australia-southeast2-docker.pkg.dev/...`). |
| **In-cluster registry** | Local registry inside the cluster (`registry.eval-platform.svc.cluster.local:5000`). Fast, used by Kaniko. |
| **Bust cache** | Delete old env image tags + stale build jobs so Kaniko rebuilds from scratch. |

---

## Architecture Diagram

```
┌─────────────────────────────────────────────────────────────────┐
│ Local Machine (docker)                                          │
├─────────────────────────────────────────────────────────────────┤
│ Build base image from Dockerfile                                │
│         ↓                                                        │
│ Tag: australia-southeast2-docker.pkg.dev/.../python-cpu:2026   │
│         ↓                                                        │
│ Push to Artifact Registry                                       │
└──────────────────────┬──────────────────────────────────────────┘
                       │
                       ↓
            ┌──────────────────────┐
            │ Artifact Registry    │
            │ (GCP external)       │
            └──────────┬───────────┘
                       │ crane copy job
                       ↓
            ┌──────────────────────────────┐
            │ In-Cluster Registry          │
            │ (localhost:5000)             │
            └──────────┬───────────────────┘
                       │ Kaniko reads base
                       ↓
            ┌──────────────────────────────┐
            │ Kaniko Build Jobs            │
            │ (per submission)             │
            └──────────┬───────────────────┘
                       │
                       ↓
            ┌──────────────────────────────┐
            │ Env images (base + deps)     │
            │ → Artifact Registry (push)   │
            └──────────┬───────────────────┘
                       │
                       ↓
            ┌──────────────────────────────┐
            │ Eval Pods                    │
            │ (pull env image + run)       │
            └──────────────────────────────┘
```

---

## Deployment Timing

| Phase | Time |
|-------|------|
| 1. Build base image | ~10 min (depends on Dockerfile complexity) |
| 2. Push to Artifact Registry | ~1 min |
| 3. Copy to in-cluster registry | ~1 min |
| 4. Bust cache + restart | ~1 min |
| **Total** | **~13 min** |

First submission after deploy will rebuild env image (~5 min).

---

## Related Docs

- [GCP Admin Ops (original instructions.md)](../instructions.md)
- [Cross-Repo Deploy Pipeline](deploy-pipeline.md)
- [Watt-The-Hack-Admin README](../README.md)

---

## Status Check Commands

```powershell
# Is cluster healthy?
kubectl get nodes

# Are evaluations running?
kubectl get pods -n eval-jobs

# Is build-worker ready?
kubectl logs -n eval-platform deployment/build-worker | tail -5

# Is gateway live?
$ip = kubectl get svc -n ingress-nginx ingress-nginx-controller -o jsonpath="{.status.loadBalancer.ingress[0].ip}"
curl -H "Host: eval.eliascorp.org" http://$ip/health
```

---

**Last updated:** 2026-06-03
**Tested on:** GKE, Windows PowerShell 5.1
