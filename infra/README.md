# infra/

Kubernetes manifests for the **Watt-The-Hack Strategy Evaluation Platform**.

> **First time deploying or updating the engine?** Read [`../instructions.md`](../instructions.md) — it's the practical playbook for GKE setup, the engine update flow, and rollbacks. This README covers manifest layout only.

## Directory Layout

```
infra/
├── k8s/
│   ├── 00-namespaces.yaml        # eval-platform + eval-jobs namespaces
│   ├── 01-rbac.yaml              # ServiceAccounts, Roles, RoleBindings
│   ├── 02-secrets-template.yaml  # ⚠ Fill in and save as 02-secrets.yaml (gitignored)
│   ├── 03-configmaps.yaml        # Platform config, RabbitMQ topology, DB init scripts
│   ├── 04-network-policies.yaml  # Default-deny + per-service allowlists
│   ├── 05-storage.yaml           # PVCs, ResourceQuotas, LimitRanges
│   ├── 06-databases.yaml         # PostgreSQL + RabbitMQ StatefulSets
│   ├── 07-registry.yaml          # Container Registry
│   ├── 08-platform.yaml          # Gateway, Build Worker, Eval Worker, Ingress
│   └── 09-autoscaling.yaml       # KEDA ScaledObjects + PodDisruptionBudgets
├── initdb/
│   └── 02-schema.sql             # Copy from docs/eval-platform/02-schema.sql
└── README.md                     # This file
```

## Quick Start

```bash
# 1. Fill secrets
cp infra/k8s/02-secrets-template.yaml infra/k8s/02-secrets.yaml
# edit 02-secrets.yaml — replace all CHANGE_ME values

# 2. Apply in order
kubectl apply -f infra/k8s/00-namespaces.yaml
kubectl apply -f infra/k8s/01-rbac.yaml
kubectl apply -f infra/k8s/02-secrets.yaml   # your filled copy
kubectl apply -f infra/k8s/03-configmaps.yaml
kubectl apply -f infra/k8s/04-network-policies.yaml
kubectl apply -f infra/k8s/05-storage.yaml
kubectl apply -f infra/k8s/06-databases.yaml
kubectl apply -f infra/k8s/07-registry.yaml
kubectl apply -f infra/k8s/08-platform.yaml
kubectl apply -f infra/k8s/09-autoscaling.yaml
```

See [docs/eval-platform/deployment-guide.md](../docs/eval-platform/) for full instructions including GPU setup, dataset upload, smoke tests, and the ops runbook.

## Connecting to GKE

All `kubectl` commands talk to whichever cluster your local config is currently pointed at. Before running anything, make sure you're authenticated to the right GKE cluster:

```bash
# Check which cluster kubectl is pointed at
kubectl config current-context

# Connect to your GKE cluster (run once per machine, or after credentials expire)
gcloud container clusters get-credentials YOUR-CLUSTER-NAME \
  --region YOUR-REGION \
  --project YOUR-PROJECT-ID
```

After this, every `kubectl` command goes to GCP. The data lives in etcd inside the GKE cluster — Google manages and encrypts it. Nothing is saved to your local machine.

---

## LLM API Key (agentic scenarios)

Agentic scenarios inject `OPENAI_API_KEY` into eval pods at runtime. The key lives in a K8s Secret inside the cluster — it is never stored in a file, never committed to git, and never baked into a Docker image.

**Set the key (run once, or when rotating):**

```bash
kubectl create secret generic llm-api-secret \
  --namespace eval-jobs \
  --from-literal=openai-api-key="sk-proj-YOUR-REAL-KEY"
```

This sends the key directly from your terminal to the GKE cluster's encrypted database. Nothing touches disk.

**Verify it's there:**

```bash
kubectl get secret llm-api-secret -n eval-jobs
# Expected output: llm-api-secret   Opaque   1      ...
```

**Rotate the key (e.g. after the event):**

```bash
kubectl create secret generic llm-api-secret \
  --namespace eval-jobs \
  --from-literal=openai-api-key="sk-proj-NEW-KEY" \
  --dry-run=client -o yaml | kubectl apply -f -
```

**How it reaches participant code:**

```
kubectl create secret  →  etcd (GKE, encrypted at rest)
                               ↓  eval worker creates eval pod with allow_llm=True
                          K8s injects OPENAI_API_KEY as env var into pod
                               ↓
                    os.environ["OPENAI_API_KEY"]  ←  participant code reads this
```

The eval pod's NetworkPolicy (`eval-llm-egress`) allows outbound HTTPS so the API call can reach OpenAI. Standard eval pods have zero network egress.

**On the day:** Set a spend limit in the OpenAI dashboard before the event so a runaway submission can't blow the budget.

---

## Local Dev

```bash
docker compose -f docker-compose.dev.yaml up -d
# Then run gateway + workers on host — see deployment guide.
```
