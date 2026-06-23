# Eval Platform — Monitoring

---

## Stack

| Component | Purpose |
|---|---|
| **Prometheus** | Scrapes metrics from the gateway and RabbitMQ every 15 s |
| **Grafana** | Pre-built operator dashboard; auto-loads from ConfigMap |
| **kube-state-metrics** | Pod lifecycle metrics (restarts, status) for workers and eval Jobs |
| **node-exporter** | Node-level CPU / memory / disk metrics |

Alertmanager is **disabled** — not needed for a hackathon.

Monitoring is **opt-in** at setup time:

```bash
SKIP_MONITORING=false ./scripts/local-setup.sh
```

Requires ≥ 12 GB Docker Desktop RAM. The default skips it.

---

## Accessing Dashboards

Port-forward everything with one command:

```bash
./scripts/ops.sh dashboards
```

| Dashboard | URL | Credentials |
|---|---|---|
| Grafana | http://localhost:3000 | `admin` / `watt-grafana-2026` |
| Prometheus | http://localhost:9090 | — |
| RabbitMQ Management | http://localhost:15672 | `eval` / `devpassword` |
| Gateway Swagger | http://localhost:8000/docs | — |

The eval-platform dashboard is at **Grafana → Dashboards → eval-platform → Eval Platform — Operator Dashboard**.

---

## Grafana Dashboard

Defined in `infra/monitoring/dashboard-configmap.yaml`. Applied as a ConfigMap
with label `grafana_dashboard: "1"` — Grafana's sidecar picks it up automatically
from any namespace. Dashboard UID: `eval-platform-ops`. Refresh interval: 15 s.
Default time range: last 1 hour.

### Panels

#### System Health (top row)

| Panel | Metric | What to watch |
|---|---|---|
| **Gateway Up** | `up{job="eval-gateway"}` | Green = UP, Red = DOWN |
| **Build Worker Restarts (1h)** | `kube_pod_container_status_restarts_total` | Yellow ≥ 1, Red ≥ 3 |
| **Eval Worker Restarts (1h)** | `kube_pod_container_status_restarts_total` | Yellow ≥ 1, Red ≥ 3 |
| **Active Eval Jobs** | `kube_job_status_active{namespace="eval-jobs"}` | Yellow ≥ 2, Red ≥ 5 |
| **Gateway RPS** | `sum(rate(eval_http_requests_total[1m]))` | Requests per second |
| **Submissions Received (1h)** | `increase(eval_submissions_received_total[1h])` | Total accepted submissions |

#### Submission Pipeline

| Panel | What it shows |
|---|---|
| **Submissions by Status (pie chart)** | Current count per status (`BUILDING`, `EVALUATING`, `COMPLETED`, etc.) — live snapshot from `eval_submissions_by_status` gauge |
| **Submissions Received / min** | Rate of accepted vs rejected submissions over time |

#### Gateway Performance

| Panel | Metric | Detail |
|---|---|---|
| **Request Latency (p50 / p95)** | `histogram_quantile` on `eval_http_duration_seconds_bucket` | Broken out per path — use this to spot slow endpoints |
| **HTTP Status Codes** | `eval_http_requests_total` by `status_code` | Spike in 4xx = client errors; 5xx = platform errors |

#### Pod Resources

| Panel | Metric |
|---|---|
| **CPU Usage** | `container_cpu_usage_seconds_total` — per pod in `eval-platform` namespace |
| **Memory Usage** | `container_memory_working_set_bytes` — per pod in `eval-platform` namespace |

#### RabbitMQ Queues

| Panel | Metric | What to watch |
|---|---|---|
| **Queue Depth** | `rabbitmq_queue_messages` | Growing `submission.build` or `submission.evaluate` depth means workers can't keep up |
| **Queue Consumers** | `rabbitmq_queue_consumers` | Should be ≥ 1 per queue at all times — 0 means a worker is down |

---

## Prometheus Metrics (Gateway)

Exposed at `GET /metrics`. Scraped every 15 s by the ServiceMonitor.

| Metric | Type | Labels | Description |
|---|---|---|---|
| `eval_http_requests_total` | Counter | `method`, `path`, `status_code` | Every HTTP request |
| `eval_http_duration_seconds` | Histogram | `method`, `path` | Request latency (buckets: 10ms–10s) |
| `eval_submissions_received_total` | Counter | — | Submissions accepted into the pipeline |
| `eval_submissions_rejected_total` | Counter | `reason` | Rejected at any throttle or validation layer |
| `eval_submissions_by_status` | Gauge | `status` | Current count per lifecycle status — refreshed on every `/metrics` scrape |

### Useful PromQL queries

```promql
# Submission acceptance rate (per minute)
rate(eval_submissions_received_total[2m]) * 60

# Rejection breakdown
sum by (reason) (rate(eval_submissions_rejected_total[2m]))

# p95 latency on POST /submissions
histogram_quantile(0.95,
  sum(rate(eval_http_duration_seconds_bucket{path="/submissions"}[2m])) by (le)
)

# Error rate (5xx)
sum(rate(eval_http_requests_total{status_code=~"5.."}[2m]))
  / sum(rate(eval_http_requests_total[2m]))

# Active eval Jobs in eval-jobs namespace
kube_job_status_active{namespace="eval-jobs"}

# Worker restarts in the last hour
increase(kube_pod_container_status_restarts_total{
  namespace="eval-platform",
  container=~"build-worker|eval-worker"
}[1h])
```

---

## Scrape Targets

Defined in `infra/k8s/09-monitoring.yaml`. Applied after the kube-prometheus-stack.

### Gateway — ServiceMonitor

```yaml
# Scrapes eval-gateway Service, port "http", path /metrics, every 15 s
selector:
  matchLabels:
    app: eval-gateway
```

The gateway `/metrics` endpoint refreshes `eval_submissions_by_status` from the
DB on every scrape — so the gauge is always current without a push mechanism.

### RabbitMQ — ServiceMonitor

RabbitMQ exposes its Prometheus plugin on port `15692` (separate from the
management UI on `15672`). A dedicated `rabbitmq-prometheus` Service selects
the RabbitMQ pod and exposes that port. The ServiceMonitor scrapes it every 15 s.

Key RabbitMQ metrics available:

| Metric | Description |
|---|---|
| `rabbitmq_queue_messages` | Total messages in queue (ready + unacked) |
| `rabbitmq_queue_messages_ready` | Messages waiting to be delivered |
| `rabbitmq_queue_messages_unacknowledged` | Messages delivered but not yet acked |
| `rabbitmq_queue_consumers` | Number of active consumers |
| `rabbitmq_connections` | Open AMQP connections |

### Workers — no HTTP metrics

Workers (`build_worker.py`, `eval_worker.py`) don't expose an HTTP server.
Their health is tracked indirectly via kube-state-metrics:

- `kube_pod_container_status_restarts_total` — crash/restart count
- `kube_pod_status_phase` — Running / Pending / Failed
- `kube_job_status_active` / `kube_job_status_succeeded` / `kube_job_status_failed` — eval Job outcomes in `eval-jobs` namespace

---

## Deployment

### Install (first time)

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
helm upgrade --install kube-prometheus prometheus-community/kube-prometheus-stack \
  -n monitoring --create-namespace \
  -f infra/monitoring/values-kube-prometheus.yaml

# Apply ServiceMonitors + RabbitMQ scrape target
kubectl apply -f infra/k8s/09-monitoring.yaml

# Apply Grafana dashboard
kubectl apply -f infra/monitoring/dashboard-configmap.yaml
```

### Upgrade

```bash
helm upgrade kube-prometheus prometheus-community/kube-prometheus-stack \
  -n monitoring \
  -f infra/monitoring/values-kube-prometheus.yaml
```

### Key Helm values (`infra/monitoring/values-kube-prometheus.yaml`)

| Setting | Value | Reason |
|---|---|---|
| `grafana.adminPassword` | `watt-grafana-2026` | Change before public deployment |
| `grafana.persistence.enabled` | `false` | Dashboards loaded from ConfigMap — no PVC needed |
| `grafana.sidecar.dashboards.searchNamespace` | `ALL` | Picks up the ConfigMap from `eval-platform` namespace |
| `prometheus.prometheusSpec.retention` | `3d` | Hackathon runs for days, not months |
| `prometheus.prometheusSpec.storageSpec` | `{}` | In-memory only — no PVC. Data lost on restart |
| `serviceMonitorSelectorNilUsesHelmValues` | `false` | Allows ServiceMonitors in any namespace |
| `alertmanager.enabled` | `false` | Not needed for a hackathon |
| `nodeExporter.enabled` | `true` | Node CPU/memory/disk visible in Grafana |
| `kubeStateMetrics.enabled` | `true` | Pod and Job lifecycle metrics |

---

## What to Watch During the Event

| Symptom | Where to look |
|---|---|
| Submissions not progressing | Queue Depth panel — is `submission.build` growing? Queue Consumers — is build-worker connected? |
| High `EVAL_FAILED` rate | Submissions by Status pie — filter `eval_submissions_rejected_total{reason="eval_failed"}`. Check eval worker logs: `./scripts/ops.sh logs` |
| Slow gateway | p95 latency panel — which path is slow? Check DB pool exhaustion (all 10 connections held) |
| Worker crash-looping | Build/Eval Worker Restarts panel turning red. `kubectl describe pod -n eval-platform <pod>` for the exit reason |
| Eval Jobs stuck | Active Eval Jobs panel — high count sustained. `kubectl get jobs -n eval-jobs` to identify stuck jobs; `./scripts/ops.sh debug <submission-id>` |
| Dead-letter queue growing | RabbitMQ Management UI → Queues → `submission.build.dead` or `submission.evaluate.dead` — messages here mean repeated failures |
