"""
Admin-server stress / correctness harness for Watt The Hack.

Stdlib only (urllib + threading) so it runs anywhere with no pip install,
matching ../Watt-The-Hack-Playtesting/submit.py.

Modes:
  baseline              one submission (Test Team), full lifecycle + timing
  burst [N]             N concurrent submissions (default 30), identical
                        do-nothing controller (unique nonce each), empty reqs.
                        POSTs are barrier-synchronised for a true burst.
  coldbuild [N]         N concurrent submissions (default 6), each a DISTINCT
                        requirements.txt -> forces concurrent Kaniko builds.
  errors                negative tests: broken controller, bad zip,
                        in-flight cap (429), duplicate guard (409).

Env:
  GATEWAY      default http://34.129.156.145
  HOST_HEADER  default eval.yourdomain.com
"""
import io
import json
import os
import sys
import time
import uuid
import threading
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed

GATEWAY     = os.environ.get("GATEWAY", "http://34.129.156.145")
HOST_HEADER = os.environ.get("HOST_HEADER", "eval.yourdomain.com")

# Playtest teams (deleted before the event). 15 teams x inflight 2 = 30 concurrent.
TEAMS = [
    ("bdf471f6-20e1-42d7-8878-ae98f598551f", "ojffyNk726zc4DdkpXWiRQ"),
    ("3f48f054-50f9-4382-afc6-bef74acfa0b4", "QJ938XUiid9K7qw86tzjBw"),
    ("3514e090-6b35-42b7-b563-43a18ab1f9eb", "9e_rwJiHmnjRN5v25pdvpw"),
    ("23d3c50d-d052-40d7-a416-704cbb7e98ad", "NZ4nqAzA_XMxyPUwM5qK5Q"),
    ("a874189a-e8f5-48da-bcae-995d426ba238", "2ia0lL9qSYznNLyYuDipFQ"),
    ("a2cf8f30-6c75-464f-811a-913f9d384334", "8f0Fctg5k05eXVhzwJiXgg"),
    ("84d28f0b-dd5e-4f00-897d-77ee1a767a0d", "oWRXXSJG5HHIOeJDMA6Vmg"),
    ("42dc0011-72ab-40c5-8bba-b3231a5383c5", "4vq_Z9ywd7xauHgZbHWLRQ"),
    ("4083e418-49bc-4897-97fe-dbdefa451400", "rlYTphbrqC25ra-r6HMzWQ"),
    ("c60d5b74-e792-4724-aba3-9e507e1351a1", "utCoYr9pX0x3cBe5F2RchA"),
    ("717fdb9d-27a3-44d5-a106-8ebfeca1e05d", "IOW2vjS3r6DGykKp-IbrEA"),
    ("0934ba7a-c271-44ab-8889-2867c18cf626", "ALaPzuXBPuFymmCpmSco3w"),
    ("9885d328-2bb9-49c4-8284-4a3ee249c48f", "1dOAPhkNwnr7gjxHOmfwLA"),
    ("4ce8c7c4-d3a7-4000-99b2-7a7f90b9edfa", "kCD4VooaxisED2hQy5q7Dw"),
    ("32025dbc-1929-49e1-9c76-881c99c4ba2e", "ONSyLp5DeE38ejhzo-OxkA"),
]
TEST_TEAM = ("00000000-0000-0000-0000-000000000001", "test-token-123")

TERMINAL = {"COMPLETED", "VALIDATION_FAILED", "BUILD_FAILED",
            "EVAL_FAILED", "TIMEOUT", "DISQUALIFIED"}

DO_NOTHING = (
    '"""do-nothing baseline; nonce={nonce}"""\n'
    "def controller(state: dict):\n"
    "    return {{'battery_flow_kw': 0.0, 'emergency_generator': 0.0,\n"
    "            'curtail_solar': 0.0, 'fcas_reserve_kw': 0.0}}\n"
)
BROKEN = (
    '"""broken controller; nonce={nonce}"""\n'
    "def controller(state: dict):\n"
    "    raise RuntimeError('intentional failure for stress test')\n"
)


def make_zip(nonce, requirements="", scenario_id="duck_curve",
             strategy_tpl=DO_NOTHING, omit_metadata=False):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("strategy.py", strategy_tpl.format(nonce=nonce))
        zf.writestr("requirements.txt", requirements)
        if not omit_metadata:
            zf.writestr("metadata.json", json.dumps({
                "strategy_name": "stress-" + str(nonce)[:8],
                "entrypoint": "strategy.py",
                "function_name": "controller",
                "gpu_required": False,
                "scenario_id": scenario_id,
            }))
    return buf.getvalue()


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
    except Exception as e:
        return -1, {"detail": f"{type(e).__name__}: {e}"}


def post_submission(team_id, token, zip_bytes):
    boundary = "----StressBoundary" + uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="team_id"\r\n\r\n{team_id}\r\n'
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="submission.zip"\r\n'
        f"Content-Type: application/zip\r\n\r\n"
    ).encode() + zip_bytes + f"\r\n--{boundary}--\r\n".encode()
    t0 = time.time()
    code, resp = _req("POST", "/submissions", data=body, headers={
        "X-Team-Token": token,
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    })
    return code, resp, time.time() - t0


def run_lifecycle(team_id, token, zip_bytes, barrier=None, poll_cap=400):
    """Submit, then poll to terminal. Returns a record dict with timings."""
    rec = {"team_id": team_id, "post_code": None, "post_latency": None,
           "submission_id": None, "status": None, "t_first_nonsubmit": None,
           "total": None, "final_score": None, "detail": None}
    if barrier:
        barrier.wait()
    code, resp, lat = post_submission(team_id, token, zip_bytes)
    rec["post_code"], rec["post_latency"] = code, lat
    if code not in (200, 201, 202) or not isinstance(resp, dict) or "submission_id" not in resp:
        rec["status"] = "POST_REJECTED"
        rec["detail"] = resp.get("detail") if isinstance(resp, dict) else str(resp)
        return rec
    sid = resp["submission_id"]
    rec["submission_id"] = sid
    t_submit = time.time()
    deadline = t_submit + poll_cap
    while time.time() < deadline:
        time.sleep(2)
        c, b = _req("GET", f"/submissions/{sid}", headers={"X-Team-Token": token})
        if c != 200 or not isinstance(b, dict):
            continue
        st = b.get("status", "?")
        if rec["t_first_nonsubmit"] is None and st not in ("SUBMITTED", "BUILD_QUEUED"):
            rec["t_first_nonsubmit"] = time.time() - t_submit
        if st in TERMINAL:
            rec["status"] = st
            rec["total"] = time.time() - t_submit
            rec["detail"] = b.get("status_message")
            break
    else:
        rec["status"] = "POLL_TIMEOUT"
        rec["total"] = time.time() - t_submit
        return rec
    if rec["status"] == "COMPLETED":
        c, s = _req("GET", f"/submissions/{sid}/score", headers={"X-Team-Token": token})
        if c == 200 and isinstance(s, dict):
            rec["final_score"] = s.get("final_score")
    return rec


def _pct(xs, p):
    if not xs:
        return None
    xs = sorted(xs)
    k = int(round((p / 100.0) * (len(xs) - 1)))
    return xs[k]


def summarize(records, label):
    print(f"\n{'='*70}\n{label}  (n={len(records)})\n{'='*70}")
    print(f"{'team':<14}{'POST':<7}{'lat_s':<8}{'status':<16}{'1st_s':<8}{'total_s':<9}{'score'}")
    for r in records:
        lat = f"{r['post_latency']:.2f}" if r['post_latency'] else "-"
        first = f"{r['t_first_nonsubmit']:.1f}" if r['t_first_nonsubmit'] else "-"
        tot = f"{r['total']:.1f}" if r['total'] else "-"
        tail = r['final_score'] if r['final_score'] is not None else (r['detail'] or "")
        print(f"{r['team_id'][:12]:<14}{str(r['post_code']):<7}{lat:<8}"
              f"{str(r['status']):<16}{first:<8}{tot:<9}{tail}")
    done = [r for r in records if r["status"] == "COMPLETED"]
    post_lats = [r["post_latency"] for r in records if r["post_latency"]]
    totals = [r["total"] for r in done]
    scores = {round(r["final_score"], 6) for r in done if r["final_score"] is not None}
    print(f"\n  completed:        {len(done)}/{len(records)}")
    statuses = {}
    for r in records:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
    print(f"  status breakdown: {statuses}")
    if post_lats:
        print(f"  POST latency s:   p50={_pct(post_lats,50):.2f}  p95={_pct(post_lats,95):.2f}  max={max(post_lats):.2f}")
    if totals:
        print(f"  end-to-end s:     p50={_pct(totals,50):.1f}  p95={_pct(totals,95):.1f}  max={max(totals):.1f}")
    if scores:
        print(f"  distinct scores:  {len(scores)}  -> {sorted(scores)}")
        print(f"  determinism:      {'OK (all identical)' if len(scores)==1 else 'MISMATCH!'}")
    return records


def mode_baseline():
    tid, tok = TEST_TEAM
    rec = run_lifecycle(tid, tok, make_zip(uuid.uuid4()))
    summarize([rec], "BASELINE (Test Team)")


def mode_burst(n=30):
    jobs = []
    for i in range(n):
        tid, tok = TEAMS[i % len(TEAMS)]
        jobs.append((tid, tok, make_zip(uuid.uuid4())))
    barrier = threading.Barrier(len(jobs))
    print(f"Firing {len(jobs)} concurrent submissions (barrier-synced)...")
    records = []
    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        futs = [ex.submit(run_lifecycle, tid, tok, z, barrier) for tid, tok, z in jobs]
        for f in as_completed(futs):
            records.append(f.result())
    summarize(records, f"BURST x{n}")


def mode_coldbuild(n=6):
    # distinct requirements -> distinct env-image hash -> forces Kaniko build
    reqsets = [
        "", "numpy==1.26.4\n", "pandas==2.0.3\n", "scipy==1.11.4\n",
        "numpy==1.26.4\npandas==2.0.3\n", "requests==2.31.0\n",
        "scikit-learn==1.3.2\n", "numpy==1.24.4\n",
    ]
    jobs = []
    for i in range(n):
        tid, tok = TEAMS[i % len(TEAMS)]
        jobs.append((tid, tok, make_zip(uuid.uuid4(), requirements=reqsets[i % len(reqsets)])))
    barrier = threading.Barrier(len(jobs))
    print(f"Firing {len(jobs)} concurrent COLD-BUILD submissions...")
    records = []
    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        futs = [ex.submit(run_lifecycle, tid, tok, z, barrier, 600) for tid, tok, z in jobs]
        for f in as_completed(futs):
            records.append(f.result())
    summarize(records, f"COLD-BUILD x{n}")


def mode_errors():
    print("\n### NEGATIVE TESTS ###")
    tid, tok = TEAMS[0]
    # 1. broken controller -> expect terminal failure (not hang, not COMPLETED)
    print("\n[1] broken controller (expect EVAL_FAILED / terminal failure):")
    r = run_lifecycle(tid, tok, make_zip(uuid.uuid4(), strategy_tpl=BROKEN))
    print(f"    -> status={r['status']}  detail={r['detail']}")

    # 2. missing metadata.json -> expect 400
    print("\n[2] zip missing metadata.json (expect 400):")
    code, resp, _ = post_submission(*TEAMS[1], make_zip(uuid.uuid4(), omit_metadata=True))
    print(f"    -> {code}  {resp.get('detail') if isinstance(resp,dict) else resp}")

    # 3. in-flight cap: fire 3 from one team quickly (expect 3rd = 429)
    print("\n[3] in-flight cap (3 rapid from one team, expect 3rd=429):")
    t2, k2 = TEAMS[2]
    for i in range(3):
        code, resp, _ = post_submission(t2, k2, make_zip(uuid.uuid4()))
        print(f"    submit {i+1}: {code}  {resp.get('detail') if isinstance(resp,dict) and code>=400 else 'accepted'}")

    # 4. duplicate guard: same source twice from one team (expect 2nd = 409)
    print("\n[4] duplicate guard (identical source twice, expect 2nd=409):")
    t3, k3 = TEAMS[3]
    fixed = make_zip("FIXED-NONCE-DUP-TEST")
    for i in range(2):
        code, resp, _ = post_submission(t3, k3, fixed)
        print(f"    submit {i+1}: {code}  {resp.get('detail') if isinstance(resp,dict) and code>=400 else 'accepted'}")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "baseline"
    arg = int(sys.argv[2]) if len(sys.argv) > 2 else None
    print(f"Gateway: {GATEWAY}  Host: {HOST_HEADER}  mode: {mode}")
    if mode == "baseline":
        mode_baseline()
    elif mode == "burst":
        mode_burst(arg or 30)
    elif mode == "coldbuild":
        mode_coldbuild(arg or 6)
    elif mode == "errors":
        mode_errors()
    else:
        print(f"unknown mode: {mode}")
        sys.exit(1)
