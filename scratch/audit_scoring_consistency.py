"""Submit every reference optimal to the live admin and confirm the
normalised score it reports matches what we got from the local playtest.

What "consistent" means here:
  * For each Phase 1 scenario the reference `optimal.py` should hit a
    raw cost equal to `scenario_baselines.optimal_cost` exactly, which
    yields normalized_score = 100.
  * For the Gauntlet the reference `optimal.py` raw cost is ABOVE
    `optimal_cost` by design (so 100 stays unreachable). We expect
    ~77 points.

Usage::

    python scratch/audit_scoring_consistency.py [--scenario duck_curve_judging]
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
from pathlib import Path

GATEWAY = os.environ.get("GATEWAY", "http://34.129.156.145")
HOST_HEADER = os.environ.get("HOST_HEADER", "eval.eliascorp.org")
TEAM_ID = os.environ["AUDIT_TEAM_ID"]
TEAM_TOKEN = os.environ["AUDIT_TEAM_TOKEN"]

WTH_ROOT = Path(os.environ.get(
    "WTH_ROOT",
    str(Path(r"C:\Users\aaron\GitHub\Uni\MLAI\Watt-The-Hack")),
))
ENGINE_ROOT = Path(__file__).resolve().parents[1]

# (scenario_id submitted, controller path, expected raw cost, expected score).
# Raw costs come from running the local playtest in
# `scripts/audit_scenario_optimals.py` so this is the cross-check, not the
# source of truth.
#
# IMPORTANT: scenario_id here is what the submission portal sends to the
# admin (e.g. "duck_curve"), NOT the underlying judging variant. The eval
# worker swaps to the corresponding _judging scenario internally.
CASES = [
    ("duck_curve",           "playtester/reference_controllers/1_duck_curve/optimal.py",       849541.32, 100.00),
    ("ai_grid_shock",        "playtester/reference_controllers/3_ai_grid_shock/optimal.py",    1772024.09, 100.00),
    ("operators_mandate",    "playtester/reference_controllers/4_operators_mandate/optimal.py",28503217.66, 100.00),
    ("cybersecurity_sandbox","playtester/reference_controllers/5_cyber_security/optimal.py",   1139847.69, 100.00),
    ("gauntlet",             "playtester/reference_controllers/6_gauntlet/optimal.py",          2730072.22,  90.68),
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


def detect_entrypoint(source: str) -> dict:
    """Mirror the portal's auto-detection: prefer a class with .step()
    over a top-level controller()."""
    lines = source.split("\n")
    classes: list[tuple[str, bool]] = []
    fns: list[str] = []
    current: list = None
    for line in lines:
        m = re.match(r"^class\s+([A-Za-z_][A-Za-z0-9_]*)", line)
        if m:
            current = [m.group(1), False]
            classes.append(current)
            continue
        m = re.match(r"^def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", line)
        if m:
            current = None
            fns.append(m.group(1))
            continue
        if current and re.match(r"^\s+def\s+step\s*\(", line):
            current[1] = True
    for name, has_step in classes:
        if has_step:
            return {"class_name": name}
    if "controller" in fns:
        return {"function_name": "controller"}
    if classes:
        return {"class_name": classes[0][0]}
    if fns:
        return {"function_name": fns[0]}
    raise RuntimeError("no entry point found")


def make_zip(controller_path: Path, scenario_id: str, label: str) -> bytes:
    source = controller_path.read_text(encoding="utf-8")
    # Co-located helper modules (e.g. cyber's constraints.py) need to ship too.
    extras: dict[str, str] = {}
    for sibling in controller_path.parent.glob("*.py"):
        if sibling.name == controller_path.name:
            continue
        if sibling.name in ("__init__.py",):
            continue
        # constraints.py is the only known dependency right now; ship anything
        # the optimal imports at the top level. Cheap and safe.
        if sibling.stem in source:
            extras[sibling.name] = sibling.read_text(encoding="utf-8")
    entry = detect_entrypoint(source)
    meta = {
        "strategy_name": label,
        "entrypoint": "strategy.py",
        "scenario_id": scenario_id,
        **entry,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("strategy.py", source)
        zf.writestr("requirements.txt", "")
        zf.writestr("metadata.json", json.dumps(meta))
        for name, src in extras.items():
            zf.writestr(name, src)
    return buf.getvalue()


def submit(team_id: str, token: str, zip_bytes: bytes):
    boundary = "----AuditBoundary" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="team_id"\r\n\r\n{team_id}\r\n'
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="submission.zip"\r\n'
        f"Content-Type: application/zip\r\n\r\n"
    ).encode() + zip_bytes + f"\r\n--{boundary}--\r\n".encode()
    return _req("POST", "/submissions", data=body, headers={
        "X-Team-Token": token,
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    })


def poll_to_terminal(sid: str, token: str, timeout_s: int = 600) -> dict:
    deadline = time.time() + timeout_s
    last = None
    while time.time() < deadline:
        time.sleep(5)
        c, b = _req("GET", f"/submissions/{sid}", headers={"X-Team-Token": token})
        if c != 200 or not isinstance(b, dict):
            continue
        last = b
        st = b.get("status", "?")
        sys.stdout.write(f"  status={st}\n"); sys.stdout.flush()
        if st in TERMINAL:
            return b
    return last or {"status": "POLL_TIMEOUT"}


def fetch_score(sid: str, token: str) -> dict:
    c, b = _req("GET", f"/submissions/{sid}/score", headers={"X-Team-Token": token})
    return b if isinstance(b, dict) else {"error": str(b)}


def run_case(scenario_id: str, ctrl_relpath: str, expected_raw: float, expected_score: float):
    print(f"\n=== {scenario_id} | {ctrl_relpath}")
    controller_path = WTH_ROOT / ctrl_relpath
    if not controller_path.exists():
        print(f"  !! missing {controller_path}")
        return
    zip_bytes = make_zip(controller_path, scenario_id, f"audit-{scenario_id}")
    code, resp = submit(TEAM_ID, TEAM_TOKEN, zip_bytes)
    if code not in (200, 201, 202):
        print(f"  POST {code}: {resp}")
        return
    sid = resp["submission_id"]
    print(f"  submitted -> {sid}")
    terminal = poll_to_terminal(sid, TEAM_TOKEN)
    print(f"  terminal status: {terminal.get('status')}  msg: {terminal.get('status_message')!r}")
    if terminal.get("status") != "COMPLETED":
        return
    score = fetch_score(sid, TEAM_TOKEN)
    # /submissions/{id}/score returns a list per scenario; pull the gauntlet
    # / phase 1 row we just produced.
    scenarios = score.get("scenarios", []) if isinstance(score, dict) else []
    for s in scenarios:
        if s.get("scenario_id") == scenario_id or s.get("scenario_id", "").startswith(scenario_id.replace("_sandbox", "")):
            cloud_raw = float(s["raw_cost"])
            cloud_norm = float(s["normalized_score"])
            d_raw = cloud_raw - expected_raw
            d_norm = cloud_norm - expected_score
            print(f"  cloud raw=${cloud_raw:,.2f}  (delta vs local: ${d_raw:+,.2f})")
            print(f"  cloud norm={cloud_norm:.2f}  expected={expected_score:.2f}  (delta {d_norm:+.2f})")
            break
    else:
        print(f"  !! no scenario row matched in /score: {scenarios}")


def main() -> None:
    only = sys.argv[1] if len(sys.argv) > 1 else None
    for scenario_id, ctrl, raw, score in CASES:
        if only and only not in (scenario_id, ctrl):
            continue
        run_case(scenario_id, ctrl, raw, score)


if __name__ == "__main__":
    main()
