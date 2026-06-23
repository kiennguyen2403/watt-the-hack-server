"""
Eval Worker
===========
Run as: python -m eval_platform.workers.eval_worker

Consumes submission.evaluate messages. Responsibilities:
  1. Create a GPU-aware isolated Kubernetes Job in eval-jobs namespace
  2. Poll Job until completion or timeout
  3. On success: read pod logs and parse sentinel-delimited result/log payloads
  4. Store artifacts in Postgres
  5. Parse result, write score row, refresh leaderboard
  6. On failure/timeout: mark status accordingly, NACK → DLQ

# EXFILTRATION DEFENCE:
#   We use an audit-based security model. Eval pods have outbound internet access
#   (to reach OpenAI, PyPI, etc.) but are blocked from accessing internal cluster IPs
#   and VPC ranges via the `eval-permissive-egress` NetworkPolicy.
#   Results are written to /tmp/eval (emptyDir) and also emitted to stdout
#   between sentinel markers. This worker parses them from pod logs. Winning
#   controllers are manually audited for malicious exfiltration.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from datetime import datetime, timezone

import aio_pika
import asyncpg
from kubernetes import client as k8s_client, config as k8s_config
from kubernetes.client.rest import ApiException

from eval_platform import config
from eval_platform.infra import get_pool, init_pool, setup_mq_topology

log = logging.getLogger(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)


# ---------------------------------------------------------------------------
# Kubernetes Job builder
# ---------------------------------------------------------------------------

def _load_k8s() -> tuple[k8s_client.BatchV1Api, k8s_client.CoreV1Api]:
    try:
        k8s_config.load_incluster_config()
    except k8s_config.ConfigException:
        k8s_config.load_kube_config()
        
    c = k8s_client.Configuration.get_default_copy()
    if c.api_key and 'authorization' in c.api_key:
        c.api_key['BearerToken'] = c.api_key.get('authorization')
    k8s_client.Configuration.set_default(c)
    
    return k8s_client.BatchV1Api(), k8s_client.CoreV1Api()


# Sandbox -> judging scenario file mapping. Keys are the values the portal
# sends in metadata.json (the user-facing dropdown ids); values are the
# filename stems in `scenarios/judging/*.json` the eval pod actually loads.
#
# Add a new scenario? Add a row here. NEVER auto-append `_judging` — the
# Melbourne / Frequency Frenzy renaming proved that's a footgun (the public
# id is `frequency_frenzy` but the judging variant is `frequency_frenzy_judging`).
_SANDBOX_TO_JUDGING: dict[str, str] = {
    "duck_curve":            "duck_curve_judging",
    "frequency_frenzy":      "frequency_frenzy_judging",
    # Legacy alias — the scenario was renamed Melbourne Cold Winter ->
    # Frequency Frenzy. Kept so a stale client (or a portal deploy that
    # lands after this worker) still resolves correctly; safe to remove
    # once the portal is confirmed sending `frequency_frenzy`.
    "melbourne_cold_winter": "frequency_frenzy_judging",
    "ai_grid_shock":         "ai_grid_shock_judging",
    "operators_mandate":     "operators_mandate_judging",
    "cybersecurity_sandbox": "cybersecurity_judging",
    "gauntlet":              "gauntlet",  # judging IS the gauntlet
}


def _judging_for(scenario_id: str) -> str:
    """Resolve the judging-variant scenario id for an incoming sandbox id.

    Pass-through for ids that already end in `_judging` so manual / admin
    test submissions targeting a specific judging file still work.

    Falls back to the input unchanged if not in the map — callers that try
    to run an unknown sandbox scenario will get the runtime's clearer
    `Unknown scenario: 'x'` error rather than us silently rewriting to
    `'x_judging'` and producing the same error one step removed.
    """
    if scenario_id.endswith("_judging"):
        return scenario_id
    return _SANDBOX_TO_JUDGING.get(scenario_id, scenario_id)


def _eval_env(
    submission_id: str,
    scenario_id: str,
    allow_llm: bool,
) -> list[k8s_client.V1EnvVar]:
    """
    Env vars for the participant's eval container.

    LLM-enabled jobs additionally get OPENAI_API_KEY / ANTHROPIC_API_KEY pulled
    from the `llm-api-secret` Secret in the eval-jobs namespace (provisioned
    once at cluster setup — see instructions.md §1). Without this the agentic
    scenarios fail opaquely: `openai.OpenAI()` raises "api_key client option
    must be set" because nothing is in the process env.

    Secret keys MUST match what's provisioned on the cluster — the live secret
    uses env-var-style names (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`), so the
    `secret_key_ref.key` mirrors that exactly. `optional=true` lets the pod
    start with only one of the two keys provisioned, which is the common case.

    If you ever recreate the secret with kebab-case keys (per the older example
    in instructions.md), update both the manifest AND these key names.
    """
    base = [
        k8s_client.V1EnvVar(name="SUBMISSION_ID",  value=submission_id),
        k8s_client.V1EnvVar(name="SCENARIO_ID",    value=scenario_id),
        k8s_client.V1EnvVar(name="EVAL_TIMEOUT_S", value=str(config.EVAL_TIMEOUT - 60)),
        k8s_client.V1EnvVar(name="PYTHONPATH",     value="/opt"),
    ]
    if not allow_llm:
        return base

    return base + [
        k8s_client.V1EnvVar(
            name="OPENAI_API_KEY",
            value_from=k8s_client.V1EnvVarSource(
                secret_key_ref=k8s_client.V1SecretKeySelector(
                    name="llm-api-secret",
                    key="OPENAI_API_KEY",
                    optional=True,
                ),
            ),
        ),
        k8s_client.V1EnvVar(
            name="ANTHROPIC_API_KEY",
            value_from=k8s_client.V1EnvVarSource(
                secret_key_ref=k8s_client.V1SecretKeySelector(
                    name="llm-api-secret",
                    key="ANTHROPIC_API_KEY",
                    optional=True,
                ),
            ),
        ),
    ]


def _build_eval_job(
    submission_id: str,
    scenario_id: str,
    image_ref: str,
    gpu: bool,
    vram_mb: int | None,
    attempt: int = 0,
    allow_llm: bool = False,
) -> k8s_client.V1Job:
    """
    Build the K8s Job spec for an isolated evaluation.

    Participant code is injected via an init container that loads the
    submission ZIP from Postgres into a shared emptyDir (/workspace).
    The eval container (base image) runs with /workspace mounted read-only.

    Security enforced here (defence-in-depth alongside NetworkPolicy):
      - Init container has DATABASE_URL; eval container does not
      - Eval container: non-root UID 10001, read-only root filesystem
      - capabilities: drop ALL
      - no service account token
      - emptyDir scratch (only /tmp/eval is writable by eval container)
      - dataset PVC mounted read-only
    """
    scenario_tag = hashlib.sha256(scenario_id.encode()).hexdigest()[:6]
    job_name = f"eval-{submission_id[:8]}-{scenario_tag}-{attempt}"

    # LLM-enabled jobs use a distinct app label so the eval-llm-egress
    # NetworkPolicy (HTTPS + DNS egress) applies instead of eval-deny-all-network.
    app_label = "eval-job-llm" if allow_llm else "eval-job"

    resources: dict = {
        "requests": {"cpu": "100m",   "memory": "128Mi"},
        "limits":   {"cpu": "500m",   "memory": "512Mi"},
    }
    node_selector: dict = {}
    tolerations:   list = []

    if gpu:
        resources["limits"]["nvidia.com/gpu"] = "1"
        node_selector["accelerator"] = "nvidia-gpu"
        tolerations.append(k8s_client.V1Toleration(
            key="nvidia.com/gpu", operator="Exists", effect="NoSchedule"
        ))
        if vram_mb and vram_mb > 16_000:
            node_selector["gpu-vram"] = "40gb"

    fetch_script = (
        "import asyncio, asyncpg, zipfile, os, io\n"
        "async def main():\n"
        "    conn = await asyncpg.connect(os.environ['DATABASE_URL'])\n"
        "    data = await conn.fetchval('SELECT zip_data FROM submission_artifacts WHERE submission_id=$1', os.environ['SUBMISSION_ID'])\n"
        "    await conn.close()\n"
        "    assert data is not None, 'submission ZIP not found in Postgres'\n"
        "    zipfile.ZipFile(io.BytesIO(bytes(data))).extractall('/workspace')\n"
        "asyncio.run(main())"
    )

    return k8s_client.V1Job(
        api_version="batch/v1",
        kind="Job",
        metadata=k8s_client.V1ObjectMeta(
            name=job_name,
            namespace=config.K8S_NAMESPACE,
            labels={"app": app_label, "submission-id": submission_id},
        ),
        spec=k8s_client.V1JobSpec(
            ttl_seconds_after_finished=1800,
            backoff_limit=0,
            active_deadline_seconds=config.EVAL_TIMEOUT,
            template=k8s_client.V1PodTemplateSpec(
                metadata=k8s_client.V1ObjectMeta(
                    labels={"app": app_label, "submission-id": submission_id},
                    annotations={"k8s.v1.cni.cncf.io/networks": "[]"},
                ),
                spec=k8s_client.V1PodSpec(
                    restart_policy="Never",
                    automount_service_account_token=False,
                    enable_service_links=False,
                    node_selector=node_selector,
                    tolerations=tolerations,
                    service_account_name="eval-job-sa",
                    init_containers=[
                        # Fetch and extract submission ZIP — code injection only.
                        # Dependencies are baked into the env image by the build worker.
                        k8s_client.V1Container(
                            name="fetch-submission",
                            image=config.PLATFORM_IMAGE,
                            image_pull_policy="Always",  # mutable tags (env_hash, :latest) — IfNotPresent serves stale digests after rebuild
                            command=["python", "-c", fetch_script],
                            env=[
                                k8s_client.V1EnvVar(name="DATABASE_URL", value=config.DATABASE_URL),
                                k8s_client.V1EnvVar(name="SUBMISSION_ID", value=submission_id),
                            ],
                            volume_mounts=[
                                k8s_client.V1VolumeMount(name="workspace", mount_path="/workspace"),
                            ],
                            security_context=k8s_client.V1SecurityContext(
                                run_as_non_root=True,
                                run_as_user=10001,
                                allow_privilege_escalation=False,
                                capabilities=k8s_client.V1Capabilities(drop=["ALL"]),
                            ),
                        ),
                    ],
                    containers=[
                        k8s_client.V1Container(
                            name="eval",
                            image=image_ref,
                            image_pull_policy="Always",  # mutable tags (env_hash, :latest) — IfNotPresent serves stale digests after rebuild
                            # No storage credentials — writes to /tmp/eval only; eval worker copies artifacts.
                            # LLM-enabled jobs additionally receive API keys from llm-api-secret
                            # (mounted as env vars below when allow_llm is true).
                            env=_eval_env(submission_id, scenario_id, allow_llm),
                            resources=k8s_client.V1ResourceRequirements(**resources),
                            volume_mounts=[
                                k8s_client.V1VolumeMount(name="workspace", mount_path="/workspace", read_only=True),
                                k8s_client.V1VolumeMount(name="scratch",   mount_path="/tmp"),
                            ],
                            security_context=k8s_client.V1SecurityContext(
                                run_as_non_root=True,
                                run_as_user=10001,
                                allow_privilege_escalation=False,
                                read_only_root_filesystem=True,
                                capabilities=k8s_client.V1Capabilities(drop=["ALL"]),
                                seccomp_profile=k8s_client.V1SeccompProfile(type="RuntimeDefault"),
                            ),
                        ),
                    ],
                    volumes=[
                        k8s_client.V1Volume(
                            name="workspace",
                            empty_dir=k8s_client.V1EmptyDirVolumeSource(size_limit="512Mi"),
                        ),
                        k8s_client.V1Volume(
                            name="scratch",
                            empty_dir=k8s_client.V1EmptyDirVolumeSource(size_limit="1Gi"),
                        ),
                    ],
                ),
            ),
        ),
    )


# ---------------------------------------------------------------------------
# Result collection via kubectl logs (since kubectl cp fails on completed pods)
# ---------------------------------------------------------------------------

def _extract_last_marker_payload(logs: str, begin: str, end: str) -> str | None:
    """Return the final sentinel-delimited payload so participant stdout cannot spoof earlier markers."""
    start_idx = logs.rfind(begin)
    if start_idx == -1:
        return None
    start_idx += len(begin)
    end_idx = logs.find(end, start_idx)
    if end_idx == -1:
        return None
    return logs[start_idx:end_idx].strip()


def _parse_result_json(payload: str) -> dict:
    """Parse the result JSON run.py prints between sentinels.

    run.py emits a single-line ``json.dumps(result)`` — escaped newlines inside
    string values (e.g. error tracebacks) are valid JSON, so the payload must
    NOT be mutated (the old ``.replace('\\n','')`` corrupted exactly those).
    If a strict parse fails we fall back to slicing the outermost ``{...}`` to
    tolerate a stray prefix/suffix in the captured log slice.
    """
    text = payload.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            return json.loads(text[start:end + 1])
        raise ValueError(f"Eval result is not valid JSON. Payload head: {text[:200]!r}")


def _job_pod_name(core_v1: k8s_client.CoreV1Api, job_name: str) -> str:
    """Return the pod created for a completed Job."""
    pods = core_v1.list_namespaced_pod(
        namespace=config.K8S_NAMESPACE,
        label_selector=f"job-name={job_name}",
    )
    if not pods.items:
        raise RuntimeError(f"No pod found for Job {job_name}")

    for pod in pods.items:
        if pod.status.phase == "Succeeded":
            return pod.metadata.name
    return pods.items[0].metadata.name


async def _capture_failed_eval_log(
    db: asyncpg.Connection,
    core_v1: k8s_client.CoreV1Api,
    submission_id: str,
    scenario_id: str,
    job_name: str,
    summary: str,
) -> None:
    """Best-effort fetch + persist of the eval pod's log when the Job fails.

    Without this, EVAL_FAILED / TIMEOUT participants see only a 500-char
    `status_message` ("Eval Job eval-… failed") and no logs — the actual
    Python traceback (OpenAIError, ModuleNotFoundError, OOM kill) lives only
    in K8s pod logs accessible to organisers via kubectl. We write a partial
    row in submission_eval_artifacts so `/submissions/{id}/logs` can serve it.

    `result_json` is NOT NULL in the schema; we pass a sentinel `{"failed": true,
    "summary": ...}` to satisfy the constraint while making it obvious to any
    downstream reader that this is a failure-path row, not a real result.
    """
    loop = asyncio.get_event_loop()
    log_text = ""
    try:
        pod_name = _job_pod_name(core_v1, job_name)
    except Exception as exc:  # noqa: BLE001 — diagnostic, never raise from this path
        log.warning("[%s] Could not resolve pod for failed Job %s: %s", submission_id, job_name, exc)
    else:
        try:
            log_text = await loop.run_in_executor(
                None,
                lambda: core_v1.read_namespaced_pod_log(
                    name=pod_name, namespace=config.K8S_NAMESPACE, container="eval",
                ),
            ) or ""
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] Could not read eval pod log: %s", submission_id, exc)

    if not log_text:
        return  # nothing useful to persist; status_message stays the only signal

    try:
        await db.execute(
            """INSERT INTO submission_eval_artifacts (
                   submission_id, scenario_id, result_json, eval_log
               ) VALUES ($1, $2, $3::jsonb, $4)
               ON CONFLICT (submission_id, scenario_id) DO UPDATE SET
                   eval_log = EXCLUDED.eval_log""",
            submission_id,
            scenario_id,
            json.dumps({"failed": True, "summary": summary}),
            log_text,
        )
        # log_storage_key is what `/logs` checks before returning eval_log —
        # without it the endpoint 404s even with a row present.
        await db.execute(
            "UPDATE submissions SET log_storage_key=$2 WHERE id=$1",
            submission_id,
            f"db://submissions/{submission_id}/{scenario_id}/eval.log",
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("[%s] Could not persist failed eval log: %s", submission_id, exc)


async def _refresh_leaderboard(db: asyncpg.Connection) -> None:
    """Recompute the materialized view after a submission reaches COMPLETED.

    Must run *after* status='COMPLETED' — the view filters on that column.
    """
    await db.execute("REFRESH MATERIALIZED VIEW CONCURRENTLY leaderboard")
    await db.execute("NOTIFY leaderboard_updated")


async def _collect_and_score(
    db: asyncpg.Connection,
    core_v1: k8s_client.CoreV1Api,
    submission_id: str,
    scenario_id: str,
    job_name: str,
) -> tuple[str, str, bool]:
    """
    Parse result/log payloads from the completed eval pod logs and insert a score row.
    Returns (result_key, log_key, all_scenarios_complete).
    """
    pod_name = _job_pod_name(core_v1, job_name)
    result_key = f"db://submissions/{submission_id}/{scenario_id}/result.json"
    log_key    = f"db://submissions/{submission_id}/{scenario_id}/eval.log"

    loop = asyncio.get_event_loop()
    # Pod logs can lag briefly after the Job reports complete; retry the fetch
    # until the result marker appears.
    logs = ""
    result_payload: str | None = None
    for attempt in range(4):
        logs = await loop.run_in_executor(
            None,
            lambda: core_v1.read_namespaced_pod_log(
                name=pod_name, namespace=config.K8S_NAMESPACE, container="eval"
            ),
        )
        result_payload = _extract_last_marker_payload(
            logs, "---EVAL_RESULT_BEGIN---", "---EVAL_RESULT_END---"
        )
        if result_payload:
            break
        if attempt < 3:
            await asyncio.sleep(2)
    
    if not result_payload:
        tail = "\n".join(logs.splitlines()[-15:])
        raise RuntimeError(
            f"No result marker in eval pod logs (pod={pod_name}). Last lines:\n{tail}"
        )

    result = _parse_result_json(result_payload)
    result["scenario_id"] = scenario_id  # ensure we record against the original scenario ID, not the _judging variant

    eval_log = _extract_last_marker_payload(
        logs, "---EVAL_LOG_BEGIN---", "---EVAL_LOG_END---"
    ) or ""

    await db.execute(
        """INSERT INTO submission_eval_artifacts (
               submission_id, scenario_id, result_json, eval_log
           ) VALUES ($1, $2, $3::jsonb, $4)
           ON CONFLICT (submission_id, scenario_id) DO UPDATE SET
               result_json = EXCLUDED.result_json,
               eval_log = EXCLUDED.eval_log""",
        submission_id,
        scenario_id,
        json.dumps(result),
        eval_log,
    )

    # Insert score row (ON CONFLICT to make retries idempotent)
    cb = result.get("cost_breakdown", {})
    await db.execute(
        """INSERT INTO scores (
               submission_id, team_id,
               final_score,
               fcas_revenue, export_tariff, import_tariff, carbon_cost,
               diesel_fuel_cost, ramp_charge, blackout_penalty,
               overvoltage_charge, battery_wear, peak_demand_charge,
               cost_score, renewable_score, stability_score, reliability_score,
               renewable_ratio, unmet_demand_kwh, grid_stability_sum,
               scenario_id, steps_completed, controller_errors
           ) SELECT
               $1, team_id,
               $2,
               $3,$4,$5,$6,$7,$8,$9,$10,$11,$12,
               $13,$14,$15,$16,
               $17,$18,$19,
               $20,$21,$22
           FROM submissions WHERE id=$1
           ON CONFLICT (submission_id, scenario_id) DO UPDATE SET
               final_score       = EXCLUDED.final_score,
               controller_errors = EXCLUDED.controller_errors,
               scored_at         = now()""",
        submission_id,
        result["final_score"],
        cb.get("fcas_revenue", 0),
        cb.get("tariff_export", 0),
        cb.get("tariff_import", 0),
        cb.get("carbon_cost", 0),
        cb.get("generator_fuel", 0),
        cb.get("ramp_charge", 0),
        cb.get("blackout_penalty", 0),
        cb.get("overvoltage_penalty", 0),
        cb.get("battery_wear", 0),
        cb.get("demand_charge", 0),
        result.get("cost_score"),
        result.get("renewable_score"),
        result.get("stability_score"),
        result.get("reliability_score"),
        result.get("renewable_ratio"),
        result.get("unmet_demand_kwh"),
        result.get("grid_stability_sum"),
        result.get("scenario_id", scenario_id),
        result.get("steps_completed", 0),
        int(result.get("controller_errors", 0) or 0),
    )

    # Check whether all expected scenarios have been scored
    all_done: bool = await db.fetchval(
        """SELECT COUNT(sc.id) >= s.scenarios_total
           FROM scores sc
           JOIN submissions s ON s.id = sc.submission_id
           WHERE sc.submission_id = $1
           GROUP BY s.scenarios_total""",
        submission_id,
    ) or False

    log.info("[%s][%s] Score written: %.4f (all_done=%s)",
             submission_id, scenario_id, result["final_score"], all_done)
    return result_key, log_key, all_done


# ---------------------------------------------------------------------------
# Message handler
# ---------------------------------------------------------------------------

async def _handle_eval(
    message: aio_pika.abc.AbstractIncomingMessage,
) -> None:
    # Acquire a connection per message from the pool. A single shared connection
    # cannot be used by concurrent handlers (prefetch>1) — asyncpg raises
    # "another operation is in progress" and the submission is lost to the DLQ.
    async with message.process(requeue=False), get_pool().acquire() as db:
        payload     = json.loads(message.body)
        sid         = payload["submission_id"]
        scenario_id = payload.get("scenario_id", config.SCENARIO_IDS[0])
        log.info("[%s][%s] Eval message received", sid, scenario_id)

        # Map the submitted (sandbox) scenario_id to the hidden judging variant
        # the participant's controller actually runs against. Participants only
        # ever see the synthetic version; the cluster scores against the
        # judging file the participants can't read.
        #
        # Explicit dict (not a `f"{x}_judging"` auto-append) because the names
        # don't follow a single rule:
        #   melbourne_cold_winter -> frequency_frenzy_judging (different stem)
        #   cybersecurity_sandbox -> cybersecurity_judging    (drops `_sandbox`)
        #   gauntlet              -> gauntlet                 (no judging variant)
        # The old auto-append silently broke for melbourne_cold_winter; this
        # map fails loudly (KeyError → caught) when a new scenario lands
        # without a mapping, instead of routing to a nonexistent file.
        run_scenario_id = _judging_for(scenario_id)

        try:
            batch_v1, core_v1 = _load_k8s()

            await db.execute(
                "UPDATE submissions SET status='EVALUATING', eval_started_at=$2 WHERE id=$1 AND status != 'EVALUATING'",
                sid, datetime.now(timezone.utc),
            )

            attempt_row = await db.fetchrow(
                "UPDATE submissions SET eval_attempts=eval_attempts+1 WHERE id=$1 RETURNING eval_attempts",
                sid,
            )
            attempt = attempt_row["eval_attempts"]
            job_spec = _build_eval_job(
                sid,
                run_scenario_id,
                payload["image_ref"],
                bool(payload.get("gpu_required", False)),
                payload.get("estimated_vram_mb"),
                attempt=attempt,
                allow_llm=bool(payload.get("llm_required", False)),
            )
            job_name = job_spec.metadata.name

            batch_v1.create_namespaced_job(namespace=config.K8S_NAMESPACE, body=job_spec)

            await db.execute(
                "UPDATE submissions SET k8s_eval_job_name=$2 WHERE id=$1", sid, job_name
            )
            log.info("[%s] Eval Job created: %s", sid, job_name)

            # ── Poll until done ────────────────────────────────────────────
            deadline  = asyncio.get_event_loop().time() + config.EVAL_TIMEOUT + 60
            succeeded = False

            while asyncio.get_event_loop().time() < deadline:
                try:
                    job = batch_v1.read_namespaced_job(
                        name=job_name, namespace=config.K8S_NAMESPACE
                    )
                except ApiException as exc:
                    log.warning("[%s] K8s API error: %s", sid, exc)
                    await asyncio.sleep(10)
                    continue

                if job.status.succeeded:
                    succeeded = True
                    break

                if job.status.failed:
                    # Capture the pod log BEFORE the raise so the outer
                    # exception handler doesn't have to know about k8s — it
                    # only sees status_message text.
                    await _capture_failed_eval_log(
                        db, core_v1, sid, scenario_id, job_name,
                        summary=f"Eval Job {job_name} failed",
                    )
                    raise RuntimeError(f"Eval Job {job_name} failed")

                await asyncio.sleep(10)

            if not succeeded:
                await _capture_failed_eval_log(
                    db, core_v1, sid, scenario_id, job_name,
                    summary="Eval timed out",
                )
                await db.execute(
                    "UPDATE submissions SET status='TIMEOUT' WHERE id=$1", sid
                )
                log.warning("[%s] Eval timed out", sid)
                return

            # ── Collect results from the completed pod ──────────────────────
            result_key, log_key, all_done = await _collect_and_score(
                db, core_v1, sid, scenario_id, job_name
            )

            if all_done:
                # Surface silent-crash visibility: the engine catches step() errors,
                # falls back to ZERO_ACTION, and keeps running (correct for a 24h
                # sim). But if controller_errors > 0 the participant's score is
                # mostly the do-nothing baseline and they currently see "Completed"
                # with no hint. Write a warning into status_message so the portal
                # can flag it (raw tracebacks remain in /submissions/{id}/logs).
                err_row = await db.fetchrow(
                    """SELECT COALESCE(SUM(controller_errors), 0)::bigint AS total,
                              COUNT(*) FILTER (WHERE controller_errors > 0)::int AS scenarios_affected
                       FROM scores
                       WHERE submission_id=$1""",
                    sid,
                )
                total_err = int(err_row["total"]) if err_row else 0
                scenarios_affected = int(err_row["scenarios_affected"]) if err_row else 0
                status_msg = None
                if total_err > 0:
                    suffix = f" across {scenarios_affected} scenario(s)" if scenarios_affected != 1 else ""
                    status_msg = (
                        f"Completed with {total_err} runtime error(s) in your "
                        f"controller's step(){suffix}. The engine fell back to a "
                        f"zero-action default for those steps, which usually means "
                        f"your score reflects the do-nothing baseline rather than "
                        f"your strategy. Open the evaluation logs for the Python "
                        f"tracebacks."
                    )

                await db.execute(
                    """UPDATE submissions
                       SET status='COMPLETED',
                           eval_finished_at=$2,
                           result_storage_key=$3,
                           log_storage_key=$4,
                           status_message=COALESCE($5, status_message)
                       WHERE id=$1""",
                    sid,
                    datetime.now(timezone.utc),
                    result_key,
                    log_key,
                    status_msg,
                )
                await _refresh_leaderboard(db)
                if status_msg:
                    log.warning("[%s] COMPLETED with %d controller errors", sid, total_err)
                else:
                    log.info("[%s] All scenarios complete → COMPLETED", sid)
            else:
                log.info("[%s][%s] Scenario done, waiting for remaining scenarios", sid, scenario_id)

        except Exception as exc:
            log.exception("[%s][%s] Eval failed: %s", sid, scenario_id, exc)
            await db.execute(
                "UPDATE submissions SET status='EVAL_FAILED', status_message=$2 WHERE id=$1",
                sid, str(exc)[:500],
            )
            raise  # NACK → DLQ


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main() -> None:
    log.info("Eval worker starting…")
    await init_pool()
    mq = await aio_pika.connect_robust(config.RABBITMQ_URL)
    ch = await mq.channel()
    await ch.set_qos(prefetch_count=4)
    await setup_mq_topology(ch)

    queue = await ch.declare_queue(
        config.QUEUE_EVALUATE,
        durable=True,
        arguments={"x-dead-letter-exchange": config.DLX_NAME},
    )
    await queue.consume(lambda msg: _handle_eval(msg))
    log.info("Eval worker consuming %s (prefetch=4)", config.QUEUE_EVALUATE)
    await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
