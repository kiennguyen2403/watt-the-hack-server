import json
import pytest
from unittest.mock import AsyncMock, patch, MagicMock, ANY

from eval_platform.workers.eval_worker import _eval_env, _handle_eval, _judging_for


# ── Sandbox → judging scenario remap ────────────────────────────────────────

def test_judging_for_known_sandbox_scenarios():
    """Each user-facing scenario id resolves to its expected judging filename.

    Pinned per-scenario so the next rename / new scenario forces a test
    update — the auto-append pattern that we replaced silently broke the
    Frequency Frenzy id, this test makes that class of bug impossible.
    """
    assert _judging_for("duck_curve") == "duck_curve_judging"
    assert _judging_for("frequency_frenzy") == "frequency_frenzy_judging"
    # Legacy alias retained for deploy-transition safety.
    assert _judging_for("melbourne_cold_winter") == "frequency_frenzy_judging"
    assert _judging_for("ai_grid_shock") == "ai_grid_shock_judging"
    assert _judging_for("operators_mandate") == "operators_mandate_judging"
    assert _judging_for("cybersecurity_sandbox") == "cybersecurity_judging"
    assert _judging_for("gauntlet") == "gauntlet"


def test_judging_for_already_judging_passes_through():
    """Direct judging ids (admin test submissions) aren't rewritten."""
    assert _judging_for("duck_curve_judging") == "duck_curve_judging"
    assert _judging_for("frequency_frenzy_judging") == "frequency_frenzy_judging"


def test_judging_for_unknown_scenario_passes_through_not_appended():
    """Unknown ids return as-is rather than getting `_judging` appended,
    so the runtime can surface the real error (\"Unknown scenario: x\")
    instead of pointing at a nonexistent `x_judging` file."""
    assert _judging_for("brand_new_scenario") == "brand_new_scenario"


def test_eval_env_no_llm_omits_api_keys():
    """Non-LLM scenarios must NOT mount llm-api-secret env vars.

    Belt-and-braces with the NetworkPolicy: even if a bad actor leaked the
    eval-job label, the env var simply wouldn't be there.
    """
    env = _eval_env("sid", "duck_curve", allow_llm=False)
    names = [e.name for e in env]
    assert "OPENAI_API_KEY" not in names
    assert "ANTHROPIC_API_KEY" not in names
    assert {"SUBMISSION_ID", "SCENARIO_ID"} <= set(names)


def test_eval_env_llm_injects_secret_refs():
    """LLM scenarios get OPENAI_API_KEY + ANTHROPIC_API_KEY via secretKeyRef.

    `optional=True` means the eval pod starts even if only one of the two
    keys is provisioned in `llm-api-secret` — the common case (we typically
    only have an OpenAI key).
    """
    env = _eval_env("sid", "operators_mandate", allow_llm=True)
    by_name = {e.name: e for e in env}
    assert "OPENAI_API_KEY" in by_name
    assert "ANTHROPIC_API_KEY" in by_name

    openai = by_name["OPENAI_API_KEY"]
    assert openai.value_from is not None
    assert openai.value_from.secret_key_ref.name == "llm-api-secret"
    # Live cluster's `llm-api-secret` stores the key under its env-var name
    # (`OPENAI_API_KEY`), not the kebab-case form. Code must match the secret.
    assert openai.value_from.secret_key_ref.key == "OPENAI_API_KEY"
    assert openai.value_from.secret_key_ref.optional is True


def _pool_patch(db_mock):
    """Patch get_pool() so .acquire() yields db_mock as an async context manager."""
    acquire_cm = MagicMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=db_mock)
    acquire_cm.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire.return_value = acquire_cm
    return patch("eval_platform.workers.eval_worker.get_pool", return_value=pool)


@pytest.mark.asyncio
async def test_handle_eval_success():
    """Eval worker happy path where the K8s job succeeds."""
    db_mock = AsyncMock()
    # fetchrow is called twice on the happy path: once for eval_attempts, and
    # once for the controller_errors aggregate that drives status_message.
    db_mock.fetchrow.side_effect = [
        {"eval_attempts": 1},
        {"total": 0, "scenarios_affected": 0},
    ]

    message_mock = MagicMock()
    message_mock.body = json.dumps({
        "submission_id": "sub_789",
        "team_id": "team_1",
        "image_ref": "competition/python-env-cpu:tag123",
        "scenario_id": "duck_curve",
    }).encode()
    process_cm = MagicMock()
    process_cm.__aenter__ = AsyncMock(return_value=None)
    process_cm.__aexit__ = AsyncMock(return_value=None)
    message_mock.process.return_value = process_cm

    job_mock = MagicMock()
    job_mock.status.succeeded = True
    job_mock.status.failed = False

    batch_mock = MagicMock()
    batch_mock.create_namespaced_job = MagicMock()
    batch_mock.read_namespaced_job.return_value = job_mock

    with _pool_patch(db_mock), \
         patch("eval_platform.workers.eval_worker._load_k8s", return_value=(batch_mock, MagicMock())), \
         patch("eval_platform.workers.eval_worker._collect_and_score", new_callable=AsyncMock) as collect_mock:
        collect_mock.return_value = ("result_key", "log_key", True)  # all_done = True

        await _handle_eval(message_mock)

        batch_mock.create_namespaced_job.assert_called_once()
        collect_mock.assert_called_once()
        # COMPLETED UPDATE now includes a 5th arg (status_message, None on the
        # clean path because aggregate controller_errors = 0).
        db_mock.execute.assert_any_call(
            ANY,
            "sub_789", ANY, "result_key", "log_key", None,
        )
        refresh_calls = [
            c for c in db_mock.execute.call_args_list
            if c.args and "REFRESH MATERIALIZED VIEW" in str(c.args[0])
        ]
        assert len(refresh_calls) == 1
