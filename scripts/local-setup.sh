#!/usr/bin/env bash
# =============================================================================
# local-setup.sh — One-command local dev environment setup using minikube
#
# What this does:
#   1. Start minikube with adequate resources
#   2. Apply all Kubernetes manifests in order
#   3. Build platform + base images inside minikube's Docker daemon
#   4. Push the base CPU image to the in-cluster registry
#   5. Fix registry DNS on the minikube node (required for image pulls in eval-jobs)
#   6. Install Prometheus + Grafana monitoring stack
#   7. Create a test team and run a smoke-test submission
#
# Prerequisites: minikube, kubectl, helm, docker
# =============================================================================
set -euo pipefail

# ── Colours ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
info()    { echo -e "${BLUE}[INFO]${NC} $*"; }
success() { echo -e "${GREEN}[OK]${NC}   $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC} $*"; }
die()     { echo -e "${RED}[ERR]${NC}  $*" >&2; exit 1; }

# ── Config (override via env vars) ────────────────────────────────────────────
MINIKUBE_CPUS="${MINIKUBE_CPUS:-4}"
MINIKUBE_MEMORY="${MINIKUBE_MEMORY:-7168}"    # MB — fits in a 8 GB Docker Desktop
MINIKUBE_DISK="${MINIKUBE_DISK:-60g}"
# Monitoring requires ~2 GB extra RAM; set SKIP_MONITORING=false to enable it (needs 12 GB Docker Desktop)
SKIP_MONITORING="${SKIP_MONITORING:-true}"
SKIP_SMOKE_TEST="${SKIP_SMOKE_TEST:-false}"

# ── Sanity checks ─────────────────────────────────────────────────────────────
for cmd in minikube kubectl helm docker python3; do
  command -v "$cmd" &>/dev/null || die "Required tool not found: $cmd"
done

# Must run from repo root
[[ -f "docker/platform.Dockerfile" ]] || die "Run this script from the repo root directory."

info "Starting Watt-The-Hack local setup..."
echo ""

# =============================================================================
# 1. Start minikube
# =============================================================================
info "Step 1/7 — Starting minikube (cpus=$MINIKUBE_CPUS mem=${MINIKUBE_MEMORY}MB disk=$MINIKUBE_DISK)"

if minikube status 2>/dev/null | grep -q "Running"; then
  warn "minikube is already running — skipping start"
else
  minikube start \
    --cpus="$MINIKUBE_CPUS" \
    --memory="$MINIKUBE_MEMORY" \
    --disk-size="$MINIKUBE_DISK" \
    --insecure-registry="10.0.0.0/8"
fi

minikube addons enable metrics-server 2>/dev/null || true
success "minikube running: $(minikube ip)"
echo ""

# =============================================================================
# 2. Apply Kubernetes manifests
# =============================================================================
info "Step 2/7 — Applying Kubernetes manifests"

MANIFESTS=(
  infra/k8s/00-namespaces.yaml
  infra/k8s/01-rbac.yaml
  infra/k8s/02-secrets.yaml
  infra/k8s/03-configmaps.yaml
  infra/k8s/04-network-policies.yaml
  infra/k8s/05-storage.yaml
  infra/k8s/06-databases.yaml
  infra/k8s/07-registry.yaml
  infra/k8s/08-platform.yaml
)

for manifest in "${MANIFESTS[@]}"; do
  # --server-side avoids the VolumeClaimTemplates immutability error on StatefulSet re-applies
  kubectl apply --server-side --force-conflicts -f "$manifest" 2>&1 | sed 's/^/  /' || \
    warn "  kubectl apply returned non-zero for $manifest — continuing (will be caught by pod-readiness check)"
done
success "All manifests applied"
echo ""

# =============================================================================
# 3. Build images inside minikube's Docker daemon
# =============================================================================
info "Step 3/7 — Building Docker images inside minikube"

eval $(minikube docker-env --shell bash)

info "  Building eval-platform:latest (gateway + workers)"
docker build -f docker/platform.Dockerfile -t eval-platform:latest . 2>&1 | tail -3 | sed 's/^/  /'

info "  Building competition/python-cpu:2026 (base eval image)"
docker build -f docker/base.Dockerfile -t competition/python-cpu:2026 . 2>&1 | tail -3 | sed 's/^/  /'

# Unset minikube docker env so subsequent docker commands go to local daemon
eval $(minikube docker-env --unset --shell bash)
success "Images built"
echo ""

# =============================================================================
# 4. Wait for registry, then push base image
# =============================================================================
info "Step 4/7 — Waiting for in-cluster registry"

kubectl wait --for=condition=ready pod -l app=registry \
  -n eval-platform --timeout=120s 2>&1 | sed 's/^/  /'

REGISTRY_IP=$(kubectl get svc registry -n eval-platform -o jsonpath='{.spec.clusterIP}')
info "  Registry ClusterIP: $REGISTRY_IP"

# Re-enter minikube docker env to push from inside minikube
eval $(minikube docker-env --shell bash)

info "  Tagging and pushing competition/python-cpu:2026 → ${REGISTRY_IP}:5000"
docker tag competition/python-cpu:2026 "${REGISTRY_IP}:5000/competition/python-cpu:2026"
docker push "${REGISTRY_IP}:5000/competition/python-cpu:2026" \
  2>&1 | grep -v "^[a-f0-9]\{12\}" | sed 's/^/  /'

eval $(minikube docker-env --unset --shell bash)
success "Base image pushed to in-cluster registry"
echo ""

# =============================================================================
# 5. Fix registry DNS for eval-jobs pods
# =============================================================================
info "Step 5/7 — Configuring registry DNS on minikube node"

# Eval-jobs pods use the Docker daemon on the minikube node which resolves via
# /etc/hosts (not cluster CoreDNS). Add the registry ClusterIP so image pulls work.
if ! minikube ssh "grep -q 'registry.eval-platform.svc.cluster.local' /etc/hosts" 2>/dev/null; then
  minikube ssh "echo '${REGISTRY_IP} registry.eval-platform.svc.cluster.local' | sudo tee -a /etc/hosts"
  success "Registry DNS entry added to minikube /etc/hosts"
else
  warn "Registry DNS entry already present in /etc/hosts — skipping"
fi
echo ""

# =============================================================================
# 6. Wait for all platform pods
# =============================================================================
info "Step 6/7 — Waiting for platform pods to be ready (up to 3 min)"

# Wait for kubectl API server to be reachable (can timeout briefly after heavy docker build)
for i in {1..12}; do
  kubectl cluster-info &>/dev/null && break
  warn "kubectl API not ready yet — retrying in 5s ($i/12)"
  sleep 5
done
kubectl cluster-info &>/dev/null || die "kubectl cannot reach the API server"

kubectl wait --for=condition=ready pod postgres-0  -n eval-platform --timeout=300s
kubectl wait --for=condition=ready pod rabbitmq-0  -n eval-platform --timeout=300s
kubectl wait --for=condition=ready pod -l app=eval-gateway  -n eval-platform --timeout=180s
kubectl wait --for=condition=ready pod -l app=build-worker  -n eval-platform --timeout=180s
kubectl wait --for=condition=ready pod -l app=eval-worker   -n eval-platform --timeout=180s

# =============================================================================
# 6b. Install monitoring (optional)
# =============================================================================
if [[ "$SKIP_MONITORING" != "true" ]]; then
  info "  Installing Prometheus + Grafana..."
  helm repo add prometheus-community https://prometheus-community.github.io/helm-charts 2>/dev/null || true
  helm repo update prometheus-community 2>&1 | tail -1

  helm upgrade --install kube-prometheus prometheus-community/kube-prometheus-stack \
    -n monitoring --create-namespace \
    -f infra/monitoring/values-kube-prometheus.yaml \
    --timeout 8m \
    --wait \
    2>&1 | tail -3 || warn "Monitoring install timed out — continuing (run 'helm upgrade --install' manually if needed)"

  kubectl apply --server-side --force-conflicts -f infra/monitoring/dashboard-configmap.yaml 2>&1 || true
  kubectl apply --server-side --force-conflicts -f infra/k8s/09-monitoring.yaml 2>&1 || true
  success "Monitoring installed"
fi
echo ""

success "Step 6/7 — All pods ready"
echo ""

# =============================================================================
# 7. Smoke test
# =============================================================================
if [[ "$SKIP_SMOKE_TEST" != "true" ]]; then
  info "Step 7/7 — Running smoke test"

  # Create a test team
  TEAM_TOKEN="local-test-token-$(date +%s)"
  TEAM_NAME="local-smoke-test"
  TEAM_ID=$(kubectl exec -n eval-platform postgres-0 -- psql -U eval -d evaldb -qt -c \
    "INSERT INTO teams (name, token_hash, email) VALUES ('$TEAM_NAME', '$TEAM_TOKEN', 'smoke@test.local')
     ON CONFLICT (name) DO UPDATE SET token_hash = EXCLUDED.token_hash
     RETURNING id;" 2>/dev/null | tr -d '[:space:]')
  if [[ -z "$TEAM_ID" ]]; then
    warn "Could not create test team — skipping smoke test"
  else
    # Start port-forward for the test
    kubectl port-forward svc/eval-gateway 8000:80 -n eval-platform &>/tmp/pf-smoke.log &
    PF_PID=$!
    until curl -s -o/dev/null -w "%{http_code}" http://localhost:8000/health | grep -q 200; do true; done

    # Run the test script
    TEAM_ID="$TEAM_ID" TEAM_TOKEN="$TEAM_TOKEN" python3 tests/fixtures/submit_test.py
    kill $PF_PID 2>/dev/null || true
  fi
fi

# =============================================================================
# Done
# =============================================================================
echo ""
echo -e "${GREEN}════════════════════════════════════════════════${NC}"
echo -e "${GREEN}  Watt-The-Hack local environment is ready!     ${NC}"
echo -e "${GREEN}════════════════════════════════════════════════${NC}"
echo ""
echo "  Run:  ./scripts/ops.sh dashboards"
echo ""
echo "  Dashboards will be available at:"
echo "    Grafana         http://localhost:3000   (admin / watt-grafana-2026)"
echo "    Prometheus      http://localhost:9090"
echo "    RabbitMQ        http://localhost:15672  (eval / devpassword)"
echo "    Gateway Swagger http://localhost:8000/docs"
echo ""
echo "  Add a team:"
echo "    kubectl exec -it -n eval-platform postgres-0 -- psql -U eval -d evaldb"
echo "    INSERT INTO teams (name, token_hash, email)"
echo "      VALUES ('team-name', 'their-token', 'team@email.com');"
echo ""
