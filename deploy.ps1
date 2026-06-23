$ErrorActionPreference = 'Stop'

$env:PROJECT_ID="watt-the-hack-497202"
$env:REGION="australia-southeast2"
$env:CLUSTER="wth-cluster"
$env:REPO="wth"
$engineVersion="0.2.8"   # PyPI version of watt-the-hack baked into the base image (engine code only)
$baseImage="$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026"
$envCpuImage="$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-env-cpu"

Write-Host "Authenticating to GKE..."
gcloud container clusters get-credentials $env:CLUSTER --region $env:REGION --project $env:PROJECT_ID

Write-Host "Configuring Docker..."
gcloud auth configure-docker "$($env:REGION)-docker.pkg.dev" --quiet

Write-Host "Building Base Image (engine watt-the-hack==$engineVersion from PyPI)..."
docker build -f docker/base.Dockerfile --build-arg ENGINE_VERSION=$engineVersion -t $baseImage .

Write-Host "Smoke-testing Base Image..."
docker run --rm --entrypoint python $baseImage -c "from watt_the_hack.simulation.boot import boot_scenario, scenario_steps; from watt_the_hack.simulation.strategy import resolve_strategy_from_path; print('engine imports ok')"

Write-Host "Pushing Base Image..."
docker push $baseImage

Write-Host "Copying Base Image to In-Cluster Registry..."
$token = (gcloud auth print-access-token)
kubectl create secret generic crane-gcp-token --namespace eval-platform --from-literal=token=$token --dry-run=client -o yaml | kubectl apply -f -
kubectl delete job copy-base-image -n eval-platform --ignore-not-found
kubectl apply -f infra/k8s/copy-base.yaml
kubectl wait --for=condition=complete job/copy-base-image -n eval-platform --timeout=300s

Write-Host "Busting Env Cache..."
$tags = gcloud artifacts docker tags list $envCpuImage --format="value(tag)"
foreach ($tag in $tags) {
    if (-not [string]::IsNullOrWhiteSpace($tag)) {
        Write-Host "Deleting env image tag $tag"
        gcloud artifacts docker tags delete "$($envCpuImage):$tag" --quiet
    }
}
kubectl delete job -n eval-jobs -l "app=build-job,variant=cpu" --ignore-not-found

Write-Host "Restarting build worker..."
kubectl rollout restart deployment/build-worker -n eval-platform
kubectl rollout status deployment/build-worker -n eval-platform --timeout=120s

Write-Host "Done!"
