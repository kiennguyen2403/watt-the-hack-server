#!/usr/bin/env bash
# =============================================================================
# aws-deploy.sh — Deploy Watt-The-Hack eval platform to AWS EKS
#
# What this creates:
#   - EKS cluster (managed node group, 3× m5.xlarge)
#   - ECR repositories for platform and base images
#   - EBS CSI driver (PersistentVolumes for postgres and rabbitmq)
#   - AWS Load Balancer Controller (for the gateway Ingress)
#   - All platform Kubernetes manifests
#   - Prometheus + Grafana monitoring stack
#
# Prerequisites:
#   aws CLI (configured with a profile that has EKS/ECR/IAM permissions)
#   eksctl  >= 0.180
#   kubectl >= 1.29
#   helm    >= 3.14
#   docker  (for building images)
#
# Usage:
#   ./scripts/aws-deploy.sh          # full deploy
#   ./scripts/aws-deploy.sh images   # rebuild + push images only
#   ./scripts/aws-deploy.sh manifests # re-apply k8s manifests only
#   ./scripts/aws-deploy.sh destroy   # tear down everything (destructive!)
# =============================================================================
set -euo pipefail

# =============================================================================
# ── CONFIGURE THESE BEFORE RUNNING ───────────────────────────────────────────
# =============================================================================
AWS_REGION="${AWS_REGION:-ap-southeast-2}"       # AWS region
AWS_PROFILE="${AWS_PROFILE:-default}"            # AWS CLI profile
CLUSTER_NAME="${CLUSTER_NAME:-watt-hack-eval}"   # EKS cluster name
NODE_TYPE="${NODE_TYPE:-m5.xlarge}"              # EC2 instance type
NODE_COUNT="${NODE_COUNT:-3}"                    # Number of worker nodes
DOMAIN="${DOMAIN:-eval.yourdomain.com}"          # Your domain for the ingress
# =============================================================================

# ── Colours ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; NC='\033[0m'
info()    { echo -e "${BLUE}[INFO]${NC} $*"; }
success() { echo -e "${GREEN}[OK]${NC}   $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC} $*"; }
die()     { echo -e "${RED}[ERR]${NC}  $*" >&2; exit 1; }

# ── Sanity checks ─────────────────────────────────────────────────────────────
for cmd in aws eksctl kubectl helm docker; do
  command -v "$cmd" &>/dev/null || die "Required tool not found: $cmd"
done

[[ -f "docker/platform.Dockerfile" ]] || die "Run from the repo root directory."

export AWS_DEFAULT_REGION="$AWS_REGION"
export AWS_PROFILE="$AWS_PROFILE"

AWS_ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
ECR_REGISTRY="${AWS_ACCOUNT}.dkr.ecr.${AWS_REGION}.amazonaws.com"

info "AWS Account : $AWS_ACCOUNT"
info "Region      : $AWS_REGION"
info "ECR Registry: $ECR_REGISTRY"
info "Cluster     : $CLUSTER_NAME"
echo ""

CMD="${1:-deploy}"

# =============================================================================
# destroy — tear down everything
# =============================================================================
if [[ "$CMD" == "destroy" ]]; then
  warn "This will DELETE the EKS cluster '$CLUSTER_NAME' and all resources."
  read -rp "Type the cluster name to confirm: " CONFIRM
  [[ "$CONFIRM" == "$CLUSTER_NAME" ]] || die "Confirmation did not match."
  eksctl delete cluster --name "$CLUSTER_NAME" --region "$AWS_REGION" --wait
  success "Cluster deleted."
  exit 0
fi

# =============================================================================
# _ecr_push — create ECR repo if needed and push an image
# =============================================================================
_ecr_login() {
  aws ecr get-login-password --region "$AWS_REGION" \
    | docker login --username AWS --password-stdin "$ECR_REGISTRY"
}

_ecr_ensure_repo() {
  local repo=$1
  aws ecr describe-repositories --repository-names "$repo" --region "$AWS_REGION" &>/dev/null \
    || aws ecr create-repository --repository-name "$repo" --region "$AWS_REGION" \
         --image-scanning-configuration scanOnPush=true \
         --encryption-configuration encryptionType=AES256 \
         --output text &>/dev/null
}

# =============================================================================
# images — build and push Docker images to ECR
# =============================================================================
build_and_push_images() {
  info "Building and pushing images to ECR"
  _ecr_login

  # Platform image (gateway + workers)
  _ecr_ensure_repo "eval-platform"
  PLATFORM_IMG="${ECR_REGISTRY}/eval-platform:latest"
  info "  Building eval-platform..."
  docker build -f docker/platform.Dockerfile -t "$PLATFORM_IMG" . \
    2>&1 | tail -3 | sed 's/^/  /'
  docker push "$PLATFORM_IMG" 2>&1 | grep -v "^[a-f0-9]\{12\}" | sed 's/^/  /'
  success "  eval-platform pushed"

  # Base CPU image (eval runtime + numpy/torch)
  _ecr_ensure_repo "competition/python-cpu"
  BASE_CPU_IMG="${ECR_REGISTRY}/competition/python-cpu:2026"
  info "  Building competition/python-cpu:2026 (this may take 10-15 min)..."
  docker build -f docker/base.Dockerfile -t "$BASE_CPU_IMG" . \
    2>&1 | tail -3 | sed 's/^/  /'
  docker push "$BASE_CPU_IMG" 2>&1 | grep -v "^[a-f0-9]\{12\}" | sed 's/^/  /'
  success "  competition/python-cpu:2026 pushed"

  echo ""
  success "All images pushed to ECR"
  echo "  Platform : $PLATFORM_IMG"
  echo "  Base CPU : $BASE_CPU_IMG"
}

if [[ "$CMD" == "images" ]]; then
  build_and_push_images
  exit 0
fi

# =============================================================================
# deploy — full deployment
# =============================================================================

# ── Step 1: EKS cluster ──────────────────────────────────────────────────────
info "Step 1/8 — Creating EKS cluster (this takes ~15 min)"

if eksctl get cluster --name "$CLUSTER_NAME" --region "$AWS_REGION" &>/dev/null; then
  warn "Cluster '$CLUSTER_NAME' already exists — skipping creation"
else
  cat <<EOF | eksctl create cluster -f -
apiVersion: eksctl.io/v1alpha5
kind: ClusterConfig

metadata:
  name: $CLUSTER_NAME
  region: $AWS_REGION
  version: "1.30"

iam:
  withOIDC: true   # required for IRSA (pod-level IAM roles)

addons:
  - name: vpc-cni
  - name: coredns
  - name: kube-proxy
  - name: aws-ebs-csi-driver   # PersistentVolumes on EBS

managedNodeGroups:
  - name: workers
    instanceType: $NODE_TYPE
    minSize: 2
    desiredCapacity: $NODE_COUNT
    maxSize: 8
    volumeSize: 100
    volumeType: gp3
    iam:
      attachPolicyARNs:
        - arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy
        - arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly
        - arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy
    tags:
      project: watt-hack-eval
      environment: production
EOF
fi

aws eks update-kubeconfig --name "$CLUSTER_NAME" --region "$AWS_REGION"
success "Cluster ready, kubeconfig updated"
echo ""

# ── Step 2: Build and push images ────────────────────────────────────────────
info "Step 2/8 — Building and pushing images to ECR"
build_and_push_images
echo ""

# ── Step 3: AWS Load Balancer Controller ────────────────────────────────────
info "Step 3/8 — Installing AWS Load Balancer Controller"

# Create IAM service account for the controller
eksctl create iamserviceaccount \
  --cluster="$CLUSTER_NAME" \
  --namespace=kube-system \
  --name=aws-load-balancer-controller \
  --attach-policy-arn="arn:aws:iam::aws:policy/ElasticLoadBalancingFullAccess" \
  --override-existing-serviceaccounts \
  --approve \
  --region "$AWS_REGION" 2>&1 | tail -5

VPC_ID=$(aws eks describe-cluster --name "$CLUSTER_NAME" --region "$AWS_REGION" \
  --query "cluster.resourcesVpcConfig.vpcId" --output text)

helm repo add eks https://aws.github.io/eks-charts 2>/dev/null || true
helm repo update eks 2>&1 | tail -1

helm upgrade --install aws-load-balancer-controller eks/aws-load-balancer-controller \
  -n kube-system \
  --set clusterName="$CLUSTER_NAME" \
  --set serviceAccount.create=false \
  --set serviceAccount.name=aws-load-balancer-controller \
  --set region="$AWS_REGION" \
  --set vpcId="$VPC_ID" \
  --wait 2>&1 | tail -5

success "AWS Load Balancer Controller installed"
echo ""

# ── Step 4: StorageClass for EBS ─────────────────────────────────────────────
info "Step 4/8 — Configuring EBS StorageClass"

kubectl apply -f - <<EOF
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: ebs-gp3
  annotations:
    storageclass.kubernetes.io/is-default-class: "true"
provisioner: ebs.csi.aws.com
parameters:
  type: gp3
  encrypted: "true"
volumeBindingMode: WaitForFirstConsumer
reclaimPolicy: Retain
EOF

# Remove default annotation from gp2 if it exists
kubectl patch storageclass gp2 -p \
  '{"metadata":{"annotations":{"storageclass.kubernetes.io/is-default-class":"false"}}}' \
  2>/dev/null || true

success "gp3 StorageClass set as default"
echo ""

# ── Step 5: Patch manifests for ECR and apply ────────────────────────────────
info "Step 5/8 — Applying Kubernetes manifests (AWS-patched)"

# Apply namespaces, RBAC, network policies first
kubectl apply --server-side --force-conflicts -f infra/k8s/00-namespaces.yaml
kubectl apply --server-side --force-conflicts -f infra/k8s/01-rbac.yaml
kubectl apply --server-side --force-conflicts -f infra/k8s/04-network-policies.yaml
kubectl apply --server-side --force-conflicts -f infra/k8s/05-storage.yaml

# Secrets — warn if still using dev passwords
if grep -q "devpassword" infra/k8s/02-secrets.yaml 2>/dev/null; then
  warn "⚠️  02-secrets.yaml still contains DEV passwords!"
  warn "   Update them before continuing. See docs/infrastructure/getting-started.md"
  read -rp "Continue anyway? (y/N) " CONT
  [[ "$CONT" == "y" ]] || die "Aborted. Update secrets first."
fi
kubectl apply --server-side --force-conflicts -f infra/k8s/02-secrets.yaml

# Patch configmap to use ECR and AWS-specific Kaniko settings
KANIKO_IMG="gcr.io/kaniko-project/executor:v1.23.0"
kubectl apply --server-side --force-conflicts -f infra/k8s/03-configmaps.yaml
kubectl patch configmap eval-platform-config -n eval-platform --type merge -p "{
  \"data\": {
    \"REGISTRY_HOST\":          \"${ECR_REGISTRY}\",
    \"BASE_IMAGE_CPU\":         \"${ECR_REGISTRY}/competition/python-cpu:2026\",
    \"BASE_IMAGE_CUDA\":        \"${ECR_REGISTRY}/competition/python-cuda:2026\",
    \"KANIKO_IMAGE\":           \"${KANIKO_IMG}\",
    \"KANIKO_SERVICE_ACCOUNT\": \"kaniko-sa\",
    \"REGISTRY_INSECURE\":      \"false\"
  }
}"

# Apply databases and services
kubectl apply --server-side --force-conflicts -f infra/k8s/06-databases.yaml
kubectl apply --server-side --force-conflicts -f infra/k8s/07-registry.yaml

# Patch platform image to use ECR
PLATFORM_ECR="${ECR_REGISTRY}/eval-platform:latest"
sed "s|image: eval-platform:latest|image: ${PLATFORM_ECR}|g" \
  infra/k8s/08-platform.yaml | \
  sed "s|imagePullPolicy: IfNotPresent|imagePullPolicy: Always|g" | \
  sed "s|host: eval.yourdomain.com|host: ${DOMAIN}|g" | \
  kubectl apply --server-side --force-conflicts -f -

success "Manifests applied"
echo ""

# ── Step 6: Kaniko IRSA (IAM role for ECR push) ──────────────────────────────
info "Step 6/8 — Granting Kaniko pods ECR push access (IRSA)"

# Create an ECR push policy
POLICY_DOC=$(cat <<EOF
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": [
      "ecr:GetAuthorizationToken",
      "ecr:BatchCheckLayerAvailability",
      "ecr:InitiateLayerUpload",
      "ecr:UploadLayerPart",
      "ecr:CompleteLayerUpload",
      "ecr:PutImage",
      "ecr:BatchGetImage"
    ],
    "Resource": "*"
  }]
}
EOF
)

POLICY_ARN=$(aws iam list-policies --query \
  "Policies[?PolicyName=='WattHackECRPush'].Arn" --output text)

if [[ -z "$POLICY_ARN" ]]; then
  POLICY_ARN=$(aws iam create-policy \
    --policy-name WattHackECRPush \
    --policy-document "$POLICY_DOC" \
    --query "Policy.Arn" --output text)
fi

eksctl create iamserviceaccount \
  --cluster="$CLUSTER_NAME" \
  --namespace=eval-jobs \
  --name=kaniko-sa \
  --attach-policy-arn="$POLICY_ARN" \
  --override-existing-serviceaccounts \
  --approve \
  --region "$AWS_REGION" 2>&1 | tail -3

# Patch worker-sa in eval-platform to allow ECR pull via node role (already attached above)
success "Kaniko IAM access configured"
echo ""

# ── Step 7: Wait for pods ────────────────────────────────────────────────────
info "Step 7/8 — Waiting for platform pods (up to 5 min)"

kubectl wait --for=condition=ready pod postgres-0  -n eval-platform --timeout=300s
kubectl wait --for=condition=ready pod rabbitmq-0  -n eval-platform --timeout=300s
kubectl wait --for=condition=ready pod -l app=eval-gateway  -n eval-platform --timeout=180s
kubectl wait --for=condition=ready pod -l app=build-worker  -n eval-platform --timeout=180s
kubectl wait --for=condition=ready pod -l app=eval-worker   -n eval-platform --timeout=180s

success "All platform pods ready"
echo ""

# Scenarios are baked into the base image. Configure SCENARIO_IDS before the
# base-image build if you want multi-scenario judging.
echo ""

# ── Step 8: Monitoring ───────────────────────────────────────────────────────
info "Step 8/8 — Installing monitoring stack"

helm repo add prometheus-community https://prometheus-community.github.io/helm-charts 2>/dev/null || true
helm repo update prometheus-community 2>&1 | tail -1

# Use a storage-backed Grafana for production
cat > /tmp/grafana-aws-overrides.yaml <<EOF
grafana:
  adminPassword: "watt-grafana-2026"
  persistence:
    enabled: true
    storageClassName: ebs-gp3
    size: 10Gi
prometheus:
  prometheusSpec:
    retention: 14d
    storageSpec:
      volumeClaimTemplate:
        spec:
          storageClassName: ebs-gp3
          resources:
            requests:
              storage: 50Gi
EOF

helm upgrade --install kube-prometheus prometheus-community/kube-prometheus-stack \
  -n monitoring --create-namespace \
  -f infra/monitoring/values-kube-prometheus.yaml \
  -f /tmp/grafana-aws-overrides.yaml \
  --timeout 10m \
  --wait 2>&1 | tail -5

kubectl apply --server-side --force-conflicts -f infra/monitoring/dashboard-configmap.yaml
kubectl apply --server-side --force-conflicts -f infra/k8s/09-monitoring.yaml

success "Monitoring stack installed"
echo ""

# =============================================================================
# Done — print outputs
# =============================================================================
GATEWAY_LB=$(kubectl get ingress eval-gateway-ingress -n eval-platform \
  -o jsonpath='{.status.loadBalancer.ingress[0].hostname}' 2>/dev/null || echo "<pending>")
GRAFANA_SVC=$(kubectl get svc kube-prometheus-grafana -n monitoring \
  -o jsonpath='{.spec.clusterIP}' 2>/dev/null || echo "<unknown>")

echo ""
echo -e "${GREEN}════════════════════════════════════════════════════════${NC}"
echo -e "${GREEN}  Watt-The-Hack is deployed on AWS EKS!                 ${NC}"
echo -e "${GREEN}════════════════════════════════════════════════════════${NC}"
echo ""
echo "  Cluster    : $CLUSTER_NAME ($AWS_REGION)"
echo "  Platform   : $PLATFORM_ECR"
echo "  Base image : ${ECR_REGISTRY}/competition/python-cpu:2026"
echo ""
echo "  Gateway LB : $GATEWAY_LB"
echo "  → Once your DNS CNAME for '${DOMAIN}' points to the LB above,"
echo "    the API will be at: https://${DOMAIN}"
echo ""
echo "  Dashboards (use kubectl port-forward for internal UIs):"
echo "    ./scripts/ops.sh dashboards"
echo ""
echo "  Next steps:"
echo "    1. Point DNS: CNAME ${DOMAIN} → ${GATEWAY_LB}"
echo "    2. Update infra/k8s/02-secrets.yaml with real passwords and re-apply"
echo "    3. Add teams via psql (see docs/infrastructure/getting-started.md)"
echo "    4. Create judging scenario JSON files (one per SCENARIO_ID)"
echo "    5. Set JUDGING_SCENARIO_IDS + JUDGING_SCENARIO_<id>=path vars, re-run deploy"
echo ""
