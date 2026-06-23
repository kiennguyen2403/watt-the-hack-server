"""
Evaluation Runtime
==================
Run as: python -m eval_platform.runtime.run
        (set as the container ENTRYPOINT in base.Dockerfile)

This module runs INSIDE the isolated Kubernetes evaluation container.
It is platform-owned code — participants cannot modify it.

Security context (enforced by K8s Job spec + NetworkPolicy):
  - External egress may be allowed for participant APIs, but internal cluster access is blocked
  - No infrastructure credentials injected
  - Read-only root filesystem (only /tmp/eval is writable)
  - Non-root user UID 10001
  - Capabilities: drop ALL

Execution flow:
  1. Load the hidden evaluation scenario from /data (read-only PVC mount)
  2. Dynamically import participant strategy class from /workspace
  3. Run deterministic backtest using the platform engine (watt_the_hack)
  4. Compute scores using the platform metrics module
  5. Write result.json + eval.log to /tmp/eval (emptyDir)
  6. Emit sentinel-delimited result/log payloads for the eval worker to parse from pod logs

Participant network calls are governed by the eval-job NetworkPolicy.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import time
import traceback
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Configuration — injected by K8s Job env vars
# ---------------------------------------------------------------------------
SUBMISSION_ID = os.environ.get("SUBMISSION_ID", "local-dev")
SCENARIO_ID   = os.environ.get("SCENARIO_ID",   "judging_2026")
EVAL_TIMEOUT  = int(os.environ.get("EVAL_TIMEOUT_S", "840"))  # 14 min soft limit

RESULT_PATH = Path("/tmp/eval/result.json")
LOG_PATH    = Path("/tmp/eval/eval.log")
WORKSPACE   = Path("/workspace")

# ---------------------------------------------------------------------------
# Platform imports (the engine is pre-installed in the base image).
#
# The eval runtime drives the same simulation core
# (``watt_the_hack.simulation.{boot,strategy,runner}``) as the local
# playtest CLI, the FastAPI playground, and the reference-tier scripts.
# Engine-contract changes (new state keys, new alert routing, etc.) land
# in the core and propagate here automatically — no parallel harness to
# keep in sync.
# ---------------------------------------------------------------------------
from watt_the_hack.data_loaders.scenarios import scoring_config             # noqa: E402, F401
from watt_the_hack.simulation.boot import boot_scenario, scenario_steps     # noqa: E402
from watt_the_hack.simulation.runner import run_strategy                    # noqa: E402
from watt_the_hack.simulation.strategy import resolve_strategy_from_path    # noqa: E402

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%SZ",
)
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Timeout
# ---------------------------------------------------------------------------

class _EvalTimeout(Exception):
    pass


def _alarm_handler(signum, frame):  # noqa: ANN001
    raise _EvalTimeout("Evaluation exceeded time limit")


# ---------------------------------------------------------------------------
# Backtest runner — thin wrapper over the shared simulation core.
#
# Container security (sandbox + NetworkPolicy + read-only FS) is the
# isolation boundary, not this code. The function-loader and runner
# call into the same ``watt_the_hack.simulation`` core that the local
# CLI uses.
# ---------------------------------------------------------------------------

def _run_backtest(meta: dict, engine, initial_state: dict, spec: dict) -> dict[str, Any]:
    """
    Deterministic backtest.

    Participant code is loaded by entrypoint + class_name / function_name
    pulled from /workspace/metadata.json. Optional class hooks (``plan``,
    ``replan``) are detected automatically and given separate latency
    budgets via the shared lifecycle in
    :func:`watt_the_hack.simulation.runner.run_strategy`:

      strategy.plan(state) → dict
          One-shot LLM digest of the scenario briefing. Return value
          is merged into ``state["agent_plan"]``.

      strategy.replan(state, alerts) → dict
          Fires when ``state["alerts"]`` is non-empty. Merged into
          ``state["agent_plan"]``.
    """
    entrypoint   = meta["entrypoint"]
    class_name   = meta.get("class_name")
    function_name = meta.get("function_name")
    if not class_name and not function_name:
        raise ValueError("metadata.json must set either class_name or function_name")

    strategy_path = WORKSPACE / entrypoint
    if not strategy_path.exists():
        raise FileNotFoundError(f"Strategy file not found: {strategy_path}")
    strategy = resolve_strategy_from_path(
        strategy_path,
        class_name=class_name,
        function_name=function_name,
        name=class_name or function_name,
    )

    n_steps = scenario_steps(initial_state)
    if n_steps == 0:
        raise ValueError("Scenario has no demand profile — dataset may be empty")

    log.info("Loaded strategy (kind=%s) — running backtest over %d steps", strategy.kind, n_steps)

    def _on_error(phase: str, step: int, exc: BaseException) -> None:
        if phase == "step":
            log.warning("strategy.step() error at step %d — using zero-action fallback: %s", step, exc)
        elif phase == "plan":
            log.warning("strategy.plan() failed — continuing without plan: %s", exc)
        elif phase == "replan":
            log.warning("strategy.replan() failed at step %d: %s", step, exc)

    result = run_strategy(
        engine,
        initial_state,
        strategy,
        n_steps,
        on_error=_on_error,
    )
    summary = result["metrics"]
    agg = result["cost_breakdown"]
    steps_done = n_steps  # run_strategy completes the whole loop (errors fall back to zero-action)

    return {
        "submission_id":   SUBMISSION_ID,
        "scenario_id":     SCENARIO_ID,
        "final_score":     summary["final_score"],
        "cost_breakdown":  agg,
        "cost_score":        summary.get("cost_score"),
        "renewable_score":   summary.get("renewable_score"),
        "stability_score":   summary.get("stability_score"),
        "reliability_score": summary.get("reliability_score"),
        "renewable_ratio":   summary.get("renewable_ratio"),
        "unmet_demand_kwh":  summary.get("unmet_demand_total"),
        "grid_stability_sum": summary.get("grid_stability"),
        "steps_completed":   steps_done,
        "controller_errors": result.get("controller_errors", 0),
        "error":             None,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    RESULT_PATH.parent.mkdir(parents=True, exist_ok=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

    result: dict[str, Any] = {"submission_id": SUBMISSION_ID, "error": None}
    exit_code = 0

    try:
        signal.signal(signal.SIGALRM, _alarm_handler)
        signal.alarm(EVAL_TIMEOUT)

        log.info("Loading scenario: %s", SCENARIO_ID)
        # boot_scenario raises ScenarioNotFound (subclass of ValueError) when
        # the id can't be resolved — we let it bubble into the outer handler.
        engine, initial_state, spec = boot_scenario(SCENARIO_ID)
        scoring = scoring_config(spec)

        log.info("Loading participant strategy from %s", WORKSPACE)
        meta_path = WORKSPACE / "metadata.json"
        with open(meta_path) as f:
            meta = json.load(f)

        result = _run_backtest(meta, engine, initial_state, spec)
        log.info("Backtest complete. final_score=%.4f", result["final_score"])

    except _EvalTimeout:
        log.error("TIMEOUT: evaluation exceeded %ds", EVAL_TIMEOUT)
        result["error"] = "TIMEOUT"
        exit_code = 2

    except Exception as exc:
        log.error("EVAL_FAILED: %s", exc)
        log.debug(traceback.format_exc())
        result["error"] = str(exc)
        exit_code = 1

    finally:
        signal.alarm(0)

    # Write to /tmp/eval (emptyDir)
    RESULT_PATH.write_text(json.dumps(result, indent=2))
    log_content = "\n".join(
        f"[{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}] {line}"
        for line in [
            f"submission_id={SUBMISSION_ID}",
            f"scenario_id={SCENARIO_ID}",
            f"exit_code={exit_code}",
            f"error={result.get('error')}",
            f"final_score={result.get('final_score')}",
        ]
    )
    LOG_PATH.write_text(log_content)

    print("\n---EVAL_RESULT_BEGIN---")
    print(json.dumps(result))
    print("---EVAL_RESULT_END---")

    print("\n---EVAL_LOG_BEGIN---")
    print(log_content)
    print("---EVAL_LOG_END---")

    sys.stdout.flush()

    # Exit codes signal Job success/failure to K8s:
    #   0 -> Job.status.succeeded -> worker parses pod logs + scoring
    #   1 -> Job.status.failed    -> worker marks EVAL_FAILED
    #   2 -> timeout              -> K8s kills pod via active_deadline_seconds
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
