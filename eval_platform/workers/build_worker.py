"""
Build Worker
============
Run as: python -m eval_platform.workers.build_worker

Consumes submission.build messages. Responsibilities:
  1. Derive env_hash = sha256(requirements.txt) from the message payload
  2. Check internal registry: does competition/python-env-{cpu|cuda}:{env_hash[:16]} exist?
  3. Cache hit  → skip build, mark BUILT immediately
  4. Cache miss → spawn Kaniko Job to build and push the env image, then mark BUILT
  5. Publish submission.evaluate with the env image reference

Env images are immutable and keyed by requirements hash. Identical dependency
sets across submissions always reuse the same image — Kaniko never runs twice
for the same hash.
"""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, timezone

import aio_pika
import asyncpg
from kubernetes import client as k8s_client, config as k8s_config
from kubernetes.client.rest import ApiException

from eval_platform import config
from eval_platform.infra import get_pool, init_pool, publish, setup_mq_topology

log = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def setup_k8s_config():
    try:
        k8s_config.load_incluster_config()
    except k8s_config.ConfigException:
        k8s_config.load_kube_config()

    c = k8s_client.Configuration.get_default_copy()
    if c.api_key and 'authorization' in c.api_key:
        c.api_key['BearerToken'] = c.api_key.get('authorization')
    k8s_client.Configuration.set_default(c)

def _load_k8s() -> tuple[k8s_client.BatchV1Api, k8s_client.CoreV1Api]:
    return k8s_client.BatchV1Api(), k8s_client.CoreV1Api()


class KanikoBuildError(RuntimeError):
    """Kaniko Job failed. Carries the Kaniko pod log (best-effort) for the DB.

    `pod_log` is the full Kaniko stdout — usually a `pip install` traceback or
    a registry-auth error. Participants need to see this to fix their
    requirements.txt; previously only the opaque "Kaniko Job X failed" string
    reached the DB.
    """

    def __init__(self, summary: str, pod_log: str = "") -> None:
        super().__init__(summary)
        self.pod_log = pod_log


def _fetch_kaniko_log(core_v1: k8s_client.CoreV1Api, job_name: str) -> str:
    """Best-effort fetch of the Kaniko container's log via its pod.

    Returns "" if the pod is gone, was never created, or the API errors —
    failure surfacing must never hide the original Kaniko exception.
    """
    try:
        pods = core_v1.list_namespaced_pod(
            namespace=config.K8S_NAMESPACE,
            label_selector=f"job-name={job_name}",
            limit=1,
        )
        if not pods.items:
            return ""
        pod_name = pods.items[0].metadata.name
        return core_v1.read_namespaced_pod_log(
            name=pod_name, namespace=config.K8S_NAMESPACE, container="kaniko",
        ) or ""
    except Exception as exc:  # noqa: BLE001 — diagnostic path, swallow + log
        log.warning("Could not fetch Kaniko log for %s: %s", job_name, exc)
        return ""


def _image_exists(registry: str, name: str, tag: str) -> bool:
    """HEAD the registry manifest endpoint — True if image tag exists."""
    url = f"http://{registry}/v2/{name}/manifests/{tag}"
    req = urllib.request.Request(url, method="HEAD")
    req.add_header("Accept", "application/vnd.docker.distribution.manifest.v2+json")
    try:
        urllib.request.urlopen(req, timeout=5)
        return True
    except urllib.error.HTTPError as exc:
        return exc.code != 404
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Kaniko Job builder
# ---------------------------------------------------------------------------

def _kaniko_job(submission_id: str, env_hash: str, gpu: bool) -> k8s_client.V1Job:
    tag = env_hash[:16]
    variant = "cuda" if gpu else "cpu"
    job_name = f"env-build-{tag}-{variant}"
    base_image = config.BASE_IMAGE_CUDA if gpu else config.BASE_IMAGE_CPU
    image_name = f"competition/python-env-{variant}"
    destination = f"{config.REGISTRY_HOST}/{image_name}:{tag}"

    # Runs in the init container: loads ZIP bytes from Postgres, extracts
    # requirements.txt and writes the Dockerfile into /workspace.
    prepare_script = (
        "import asyncio, asyncpg, zipfile, io, os\n"
        "async def main():\n"
        "    conn = await asyncpg.connect(os.environ['DATABASE_URL'])\n"
        "    data = await conn.fetchval('SELECT zip_data FROM submission_artifacts WHERE submission_id=$1', os.environ['SUBMISSION_ID'])\n"
        "    await conn.close()\n"
        "    assert data is not None, 'submission ZIP not found in Postgres'\n"
        "    zf = zipfile.ZipFile(io.BytesIO(bytes(data)))\n"
        "    open('/workspace/requirements.txt', 'wb').write(zf.read('requirements.txt'))\n"
        "    open('/workspace/Dockerfile', 'w').write("
        f"'FROM {base_image}\\n"
        "COPY requirements.txt /tmp/requirements.txt\\n"
        "RUN pip install --no-cache-dir -r /tmp/requirements.txt\\n')\n"
        "asyncio.run(main())"
    )

    return k8s_client.V1Job(
        api_version="batch/v1",
        kind="Job",
        metadata=k8s_client.V1ObjectMeta(
            name=job_name,
            namespace=config.K8S_NAMESPACE,
            labels={"app": "build-job", "env-hash": tag, "variant": variant},
        ),
        spec=k8s_client.V1JobSpec(
            ttl_seconds_after_finished=3600,
            backoff_limit=1,
            active_deadline_seconds=config.BUILD_TIMEOUT,
            template=k8s_client.V1PodTemplateSpec(
                metadata=k8s_client.V1ObjectMeta(
                    labels={"app": "build-job", "env-hash": tag},
                ),
                spec=k8s_client.V1PodSpec(
                    restart_policy="Never",
                    service_account_name=config.KANIKO_SERVICE_ACCOUNT or None,
                    automount_service_account_token=bool(config.KANIKO_SERVICE_ACCOUNT),
                    init_containers=[
                        k8s_client.V1Container(
                            name="prepare-context",
                            image=config.PLATFORM_IMAGE,
                            image_pull_policy="IfNotPresent",
                            command=["python", "-c", prepare_script],
                            env=[
                                k8s_client.V1EnvVar(name="DATABASE_URL", value=config.DATABASE_URL),
                                k8s_client.V1EnvVar(name="SUBMISSION_ID", value=submission_id),
                            ],
                            volume_mounts=[
                                k8s_client.V1VolumeMount(name="workspace", mount_path="/workspace"),
                            ],
                            resources=k8s_client.V1ResourceRequirements(
                                requests={"cpu": "100m", "memory": "128Mi"},
                                limits={"cpu": "200m", "memory": "256Mi"},
                            ),
                        ),
                    ],
                    containers=[
                        k8s_client.V1Container(
                            name="kaniko",
                            image=config.KANIKO_IMAGE,
                            image_pull_policy="IfNotPresent",
                            args=[
                                "--dockerfile=/workspace/Dockerfile",
                                "--context=dir:///workspace",
                                f"--destination={destination}",
                                "--cache=false",
                                *(["--insecure", "--insecure-pull",
                                   "--skip-tls-verify", "--skip-tls-verify-pull"]
                                  if config.REGISTRY_INSECURE else []),
                            ],
                            volume_mounts=[
                                k8s_client.V1VolumeMount(name="workspace", mount_path="/workspace"),
                            ],
                            resources=k8s_client.V1ResourceRequirements(
                                requests={"cpu": "500m", "memory": "1Gi"},
                                limits={"cpu": "2",     "memory": "4Gi"},
                            ),
                        ),
                    ],
                    volumes=[
                        k8s_client.V1Volume(
                            name="workspace",
                            empty_dir=k8s_client.V1EmptyDirVolumeSource(size_limit="512Mi"),
                        ),
                    ],
                ),
            ),
        ),
    )


async def _run_kaniko(
    batch_v1: k8s_client.BatchV1Api,
    core_v1: k8s_client.CoreV1Api,
    job: k8s_client.V1Job,
) -> None:
    """Submit Kaniko Job and poll until terminal. On failure raises
    KanikoBuildError carrying the Kaniko pod log so the outer handler can
    persist it to submissions.build_log for the participant to see.
    """
    job_name = job.metadata.name
    try:
        batch_v1.create_namespaced_job(namespace=config.K8S_NAMESPACE, body=job)
        log.info("Kaniko Job created: %s", job_name)
    except ApiException as exc:
        if exc.status != 409:
            raise
        existing = batch_v1.read_namespaced_job(name=job_name, namespace=config.K8S_NAMESPACE)
        if existing.status.succeeded:
            log.info("Kaniko Job %s already succeeded", job_name)
            return
        if existing.status.failed:
            raise KanikoBuildError(
                f"Kaniko Job {job_name} previously failed — admin must delete it",
                pod_log=_fetch_kaniko_log(core_v1, job_name),
            )
        log.info("Kaniko Job %s in progress, joining poll", job_name)

    deadline = asyncio.get_event_loop().time() + config.BUILD_TIMEOUT + 60
    while asyncio.get_event_loop().time() < deadline:
        status = batch_v1.read_namespaced_job(name=job_name, namespace=config.K8S_NAMESPACE).status
        if status.succeeded:
            log.info("Kaniko Job %s succeeded", job_name)
            return
        if status.failed:
            raise KanikoBuildError(
                f"Kaniko Job {job_name} failed",
                pod_log=_fetch_kaniko_log(core_v1, job_name),
            )
        await asyncio.sleep(10)
    raise KanikoBuildError(
        f"Kaniko Job {job_name} timed out after {config.BUILD_TIMEOUT}s",
        pod_log=_fetch_kaniko_log(core_v1, job_name),
    )


# ---------------------------------------------------------------------------
# Message handler
# ---------------------------------------------------------------------------

async def _handle_build(
    message: aio_pika.abc.AbstractIncomingMessage,
    mq_channel: aio_pika.abc.AbstractChannel,
) -> None:
    # Acquire a connection per message from the pool. A single shared connection
    # cannot be used by concurrent handlers (prefetch>1) — asyncpg raises
    # "another operation is in progress" and the submission is lost to the DLQ.
    async with message.process(requeue=False), get_pool().acquire() as db:
        payload  = json.loads(message.body)
        sid      = payload["submission_id"]
        gpu      = bool(payload.get("gpu_required", False))
        env_hash = payload["requirements_hash"]   # sha256(requirements.txt) from gateway
        log.info("[%s] Build message received (env_hash=%s…)", sid, env_hash[:8])

        try:
            await db.execute(
                "UPDATE submissions SET status='BUILDING', build_started_at=$2 WHERE id=$1",
                sid, datetime.now(timezone.utc),
            )

            tag        = env_hash[:16]
            variant    = "cuda" if gpu else "cpu"
            image_name = f"competition/python-env-{variant}"
            env_image  = f"{config.REGISTRY_HOST}/{image_name}:{tag}"

            loop   = asyncio.get_event_loop()
            exists = await loop.run_in_executor(
                None, _image_exists, config.REGISTRY_HOST, image_name, tag
            )

            if exists:
                log.info("[%s] Cache hit — reusing %s", sid, env_image)
            else:
                log.info("[%s] Cache miss — building %s", sid, env_image)
                batch_v1, core_v1 = _load_k8s()
                job = _kaniko_job(sid, env_hash, gpu)
                await _run_kaniko(batch_v1, core_v1, job)

            await db.execute(
                """UPDATE submissions
                   SET status='BUILT', image_ref=$2, build_finished_at=$3
                   WHERE id=$1""",
                sid, env_image, datetime.now(timezone.utc),
            )

            scenario_id = payload.get("scenario_id", config.SCENARIO_IDS[0])
            await publish(config.QUEUE_EVALUATE, {
                "submission_id":     sid,
                "team_id":           payload["team_id"],
                "image_ref":         env_image,
                "gpu_required":      gpu,
                "estimated_vram_mb": payload.get("estimated_vram_mb"),
                "llm_required":      payload.get("llm_required", False),
                "scenario_id":       scenario_id,
            }, channel=mq_channel)

            await db.execute(
                "UPDATE submissions SET scenarios_total=1 WHERE id=$1",
                sid,
            )
            log.info("[%s] Build complete → 1 eval job queued for scenario %s", sid, scenario_id)

        except Exception as exc:
            log.exception("[%s] Build failed: %s", sid, exc)
            # Pull the Kaniko pod log if we have it. Surfacing the real error
            # ("Could not find a version that satisfies the requirement os"
            # etc.) is the difference between participants self-serving and
            # blocking on the organiser to kubectl logs into the cluster.
            build_log = exc.pod_log if isinstance(exc, KanikoBuildError) else ""
            await db.execute(
                """UPDATE submissions
                   SET status='BUILD_FAILED', status_message=$2, build_log=$3
                   WHERE id=$1""",
                sid, str(exc)[:500], build_log,
            )
            raise  # NACK → DLQ


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main() -> None:
    log.info("Build worker starting…")
    setup_k8s_config()
    await init_pool()
    mq = await aio_pika.connect_robust(config.RABBITMQ_URL)
    ch = await mq.channel()
    await ch.set_qos(prefetch_count=2)
    await setup_mq_topology(ch)

    queue = await ch.declare_queue(
        config.QUEUE_BUILD,
        durable=True,
        arguments={"x-dead-letter-exchange": config.DLX_NAME},
    )
    await queue.consume(lambda msg: _handle_build(msg, ch))
    log.info("Build worker consuming %s (prefetch=2)", config.QUEUE_BUILD)
    await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
