"""Stress test: submit controllers that depend on niche packages and
verify the admin build + eval pipeline resolves them.

We hit three different dependency profiles:
  1. cvxpy           — heavy scientific stack (~100 MB, ECOS/SCS/OSQP solvers).
  2. optuna          — Bayesian-optimisation library, sqlalchemy transitive.
  3. statsmodels     — large stats/time-series stack.
  4. broken-package  — known-bad package name; should FAIL fast with a
     clear BUILD_FAILED status (negative test).

Each submission goes against duck_curve to keep eval time short. The
controller intentionally only IMPORTS the dependency at module load (and
references one symbol) so a missing or broken install would crash before
step() ever runs. After a clean import the controller falls through to
a do-nothing dispatch so it scores poorly but completes — that's enough
to prove the niche-dependency path works.
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import time
import uuid
import urllib.error
import urllib.request
import zipfile

GATEWAY = os.environ.get("GATEWAY", "http://34.129.156.145")
HOST_HEADER = os.environ.get("HOST_HEADER", "eval.eliascorp.org")
TEAM_ID = os.environ["AUDIT_TEAM_ID"]
TEAM_TOKEN = os.environ["AUDIT_TEAM_TOKEN"]

# (label, requirements, controller code, expect_success)
CASES: list[tuple[str, str, str, bool]] = [
    (
        "cvxpy-imports-cleanly",
        "cvxpy==1.5.3\n",
        "import cvxpy as cp\n"
        "_ = cp.Variable\n"
        "def controller(state):\n"
        "    return {'battery_flow_mw': 0.0, 'curtail_solar': 0.0, 'emergency_generator': 0.0, 'fcas_reserve_mw': 0.0}\n",
        True,
    ),
    (
        "optuna-imports-cleanly",
        "optuna==4.0.0\n",
        "import optuna\n"
        "_ = optuna.__version__\n"
        "def controller(state):\n"
        "    return {'battery_flow_mw': 0.0, 'curtail_solar': 0.0, 'emergency_generator': 0.0, 'fcas_reserve_mw': 0.0}\n",
        True,
    ),
    (
        "statsmodels-imports-cleanly",
        "statsmodels==0.14.2\n",
        "import statsmodels.api as sm\n"
        "_ = sm.OLS\n"
        "def controller(state):\n"
        "    return {'battery_flow_mw': 0.0, 'curtail_solar': 0.0, 'emergency_generator': 0.0, 'fcas_reserve_mw': 0.0}\n",
        True,
    ),
    (
        "bogus-package-should-build-fail",
        "this-package-does-not-exist-on-pypi-xyz==9.9.9\n",
        "def controller(state):\n"
        "    return {'battery_flow_mw': 0.0, 'curtail_solar': 0.0, 'emergency_generator': 0.0, 'fcas_reserve_mw': 0.0}\n",
        False,
    ),
]

TERMINAL = {"COMPLETED", "VALIDATION_FAILED", "BUILD_FAILED",
            "EVAL_FAILED", "TIMEOUT", "DISQUALIFIED"}


def _req(method, path, data=None, headers=None, timeout=30):
    h = {"Host": HOST_HEADER}
    h.update(headers or {})
    req = urllib.request.Request(GATEWAY + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            try:
                return r.status, json.loads(body)
            except Exception:
                return r.status, body.decode(errors="replace")
    except urllib.error.HTTPError as e:
        body = e.read()
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"detail": body.decode(errors="replace")}


def submit(label: str, reqs: str, code: str, scenario_id: str = "duck_curve"):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("strategy.py", code)
        zf.writestr("requirements.txt", reqs)
        zf.writestr("metadata.json", json.dumps({
            "strategy_name": f"niche-{label}",
            "entrypoint": "strategy.py",
            "function_name": "controller",
            "scenario_id": scenario_id,
        }))
    zip_bytes = buf.getvalue()
    boundary = "----NicheBoundary" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="team_id"\r\n\r\n{TEAM_ID}\r\n'
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="submission.zip"\r\n'
        f"Content-Type: application/zip\r\n\r\n"
    ).encode() + zip_bytes + f"\r\n--{boundary}--\r\n".encode()
    return _req("POST", "/submissions", data=body, headers={
        "X-Team-Token": TEAM_TOKEN,
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    })


def poll(sid: str, token: str, timeout_s: int = 600) -> dict:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        time.sleep(8)
        c, b = _req("GET", f"/submissions/{sid}", headers={"X-Team-Token": token})
        if c != 200 or not isinstance(b, dict):
            continue
        last = b
        st = b.get("status", "?")
        sys.stdout.write(f"  status={st}\n"); sys.stdout.flush()
        if st in TERMINAL:
            return b
    return last or {"status": "POLL_TIMEOUT"}


def main():
    only = sys.argv[1] if len(sys.argv) > 1 else None
    summary = []
    for label, reqs, code, expect_success in CASES:
        if only and only not in label:
            continue
        print(f"\n=== {label}  (expect_success={expect_success})")
        c, resp = submit(label, reqs, code)
        if c not in (200, 201, 202):
            print(f"  POST {c}: {resp}")
            summary.append((label, "POST_REJECTED", str(resp)))
            continue
        sid = resp["submission_id"]
        print(f"  submitted -> {sid}")
        term = poll(sid, TEAM_TOKEN, timeout_s=900)
        status = term.get("status")
        msg = term.get("status_message")
        print(f"  terminal: {status}  msg: {msg!r}")
        ok = (status == "COMPLETED") if expect_success else (status in ("BUILD_FAILED", "VALIDATION_FAILED"))
        summary.append((label, status, "ok" if ok else "UNEXPECTED"))

    print("\nSummary:")
    for row in summary:
        print(f"  {row[0]:40s} {row[1]:18s} {row[2]}")


if __name__ == "__main__":
    main()
