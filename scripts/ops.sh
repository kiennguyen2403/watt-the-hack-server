#!/usr/bin/env bash
# ops.sh — Start all platform UIs and tail logs in one command.
#
# Usage:
#   ./scripts/ops.sh          # open all dashboards
#   ./scripts/ops.sh logs     # tail all worker logs
#   ./scripts/ops.sh status   # quick pipeline status
#   ./scripts/ops.sh restart  # rolling restart all workers
#   ./scripts/ops.sh debug <submission-id>  # full debug dump for one submission
set -euo pipefail

NS=eval-platform

_pf() {
  local name=$1 svc=$2 local_port=$3 remote_port=$4 namespace=${5:-$NS}
  echo "  ▶ $name  →  http://localhost:$local_port"
  kubectl port-forward "svc/$svc" "$local_port:$remote_port" -n "$namespace" &>/tmp/pf-$name.log &
  echo $! > /tmp/pf-$name.pid
}

_kill_pf() {
  for f in /tmp/pf-*.pid; do
    [[ -f $f ]] && kill "$(cat $f)" 2>/dev/null && rm -f "$f"
  done
}

cmd=${1:-dashboards}

case "$cmd" in

# ── dashboards ────────────────────────────────────────────────────────────────
dashboards)
  echo "Starting port-forwards..."
  _kill_pf
  _pf gateway    eval-gateway  8000 80
  _pf grafana    grafana       3000 80   monitoring
  _pf prometheus prometheus-operated 9090 9090 monitoring
  _pf rabbitmq   rabbitmq      15672 15672
  sleep 1
  echo ""
  echo "Dashboards:"
  echo "  Grafana         http://localhost:3000   (admin / watt-grafana-2026)"
  echo "  Prometheus      http://localhost:9090"
  echo "  RabbitMQ Mgmt   http://localhost:15672  (eval / CHANGE_ME)"
  echo "  Gateway API     http://localhost:8000/docs"
  echo ""
  echo "Press Ctrl+C to stop all port-forwards."
  trap '_kill_pf; exit 0' INT TERM
  wait
  ;;

# ── logs ──────────────────────────────────────────────────────────────────────
logs)
  echo "Tailing logs from gateway, build-worker, eval-worker..."
  kubectl logs -n $NS -l 'app in (eval-gateway,build-worker,eval-worker)' \
    --all-containers --prefix -f 2>&1
  ;;

# ── status ────────────────────────────────────────────────────────────────────
status)
  echo "=== Pods ($NS) ==="
  kubectl get pods -n $NS
  echo ""
  echo "=== Active Jobs (eval-jobs) ==="
  kubectl get jobs -n eval-jobs --field-selector=status.active=1 2>/dev/null || \
    kubectl get jobs -n eval-jobs
  echo ""
  echo "=== Submission counts ==="
  kubectl exec -n $NS postgres-0 -- psql -U eval -d evaldb -c \
    "SELECT status, count(*) FROM submissions GROUP BY status ORDER BY count DESC;"
  echo ""
  echo "=== Last 5 submissions ==="
  kubectl exec -n $NS postgres-0 -- psql -U eval -d evaldb -c \
    "SELECT id, status, status_message, submitted_at FROM submissions ORDER BY submitted_at DESC LIMIT 5;"
  echo ""
  echo "=== RabbitMQ queues ==="
  kubectl exec -n $NS rabbitmq-0 -- rabbitmqctl list_queues name messages consumers 2>/dev/null || true
  ;;

# ── restart ───────────────────────────────────────────────────────────────────
restart)
  echo "Rolling restart of all workers and gateway..."
  kubectl rollout restart deployment/eval-gateway deployment/build-worker deployment/eval-worker -n $NS
  kubectl rollout status deployment/eval-gateway -n $NS --timeout=90s
  kubectl rollout status deployment/build-worker -n $NS --timeout=90s
  kubectl rollout status deployment/eval-worker  -n $NS --timeout=90s
  echo "All deployments restarted."
  ;;

# ── debug <submission-id> ─────────────────────────────────────────────────────
debug)
  SID=${2:?Usage: ops.sh debug <submission-id>}
  echo "=== DB record ==="
  kubectl exec -n $NS postgres-0 -- psql -U eval -d evaldb -c \
    "SELECT id, status, status_message, image_ref, k8s_eval_job_name, build_attempts, eval_attempts, submitted_at, eval_finished_at FROM submissions WHERE id='$SID';"
  echo ""
  echo "=== Score ==="
  kubectl exec -n $NS postgres-0 -- psql -U eval -d evaldb -c \
    "SELECT final_score, cost_score, renewable_score, stability_score, reliability_score, scenario_id, steps_completed, scored_at FROM scores WHERE submission_id='$SID';"
  echo ""
  # Find associated jobs
  BUILD_JOB=$(kubectl exec -n $NS postgres-0 -- psql -U eval -d evaldb -tAc \
    "SELECT k8s_build_job_name FROM submissions WHERE id='$SID';" 2>/dev/null | tr -d '[:space:]')
  EVAL_JOB=$(kubectl exec -n $NS postgres-0 -- psql -U eval -d evaldb -tAc \
    "SELECT k8s_eval_job_name FROM submissions WHERE id='$SID';" 2>/dev/null | tr -d '[:space:]')
  if [[ -n "$EVAL_JOB" ]]; then
    echo "=== Eval job pod logs ($EVAL_JOB) ==="
    POD=$(kubectl get pods -n eval-jobs -l "job-name=$EVAL_JOB" -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
    if [[ -n "$POD" ]]; then
      echo "-- fetch-submission init --"
      kubectl logs -n eval-jobs "$POD" -c fetch-submission 2>/dev/null || true
      echo "-- eval container --"
      kubectl logs -n eval-jobs "$POD" -c eval 2>/dev/null || true
    else
      echo "(pod not found — may have been cleaned up)"
    fi
  fi
  echo ""
  echo "=== Recent eval-worker log ==="
  kubectl logs -n $NS deployment/eval-worker --tail=30
  ;;

*)
  echo "Usage: $0 {dashboards|logs|status|restart|debug <id>}"
  exit 1
  ;;
esac
