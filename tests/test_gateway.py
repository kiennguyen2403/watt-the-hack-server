import pytest
from unittest.mock import AsyncMock, patch

from eval_platform.api.gateway import _aggregate_normalized_score, _normalized_score
from eval_platform.workers.eval_worker import _extract_last_marker_payload

def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}

def test_leaderboard_empty(client, mocker):
    # Mock get_pool
    mock_pool = mocker.patch("eval_platform.api.gateway.get_pool")
    mock_conn = AsyncMock()
    # Return empty list from fetch
    mock_conn.fetch.return_value = []
    
    # Setup async context manager mock for db.acquire()
    mock_acquire = AsyncMock()
    mock_acquire.__aenter__.return_value = mock_conn
    mock_pool.return_value.acquire.return_value = mock_acquire
    
    response = client.get("/leaderboard")
    assert response.status_code == 200
    assert response.json() == []

def test_upload_missing_team_token(client, mocker):
    import io, zipfile, json
    mock_pool = mocker.patch("eval_platform.api.gateway.get_pool")
    
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("strategy.py", "print('hello')")
        zf.writestr("requirements.txt", "")
        zf.writestr("metadata.json", json.dumps({
            "strategy_name": "test",
            "entrypoint": "strategy.py",
            "class_name": "TestClass",
            "scenario_id": "duck_curve"
        }))
    
    response = client.post(
        "/submissions",
        data={"team_id": "team-123"},
        files={"file": ("submission.zip", buf.getvalue(), "application/zip")}
    )
    assert response.status_code == 401
    assert "Missing X-Team-Token header" in response.text


# ── Per-scenario attempt cap + concurrency hardening ────────────────────────


def _valid_zip(scenario_id: str = "duck_curve") -> bytes:
    import io, json, zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("strategy.py", "def controller(state):\n    return {}\n")
        zf.writestr("requirements.txt", "")
        zf.writestr(
            "metadata.json",
            json.dumps(
                {
                    "strategy_name": "T",
                    "entrypoint": "strategy.py",
                    "function_name": "controller",
                    "scenario_id": scenario_id,
                }
            ),
        )
    return buf.getvalue()


def _wire_upload_conn(mocker, *, cap_count: int):
    """AsyncMock connection wired for the upload happy path. `cap_count` is the
    value the per-scenario cap query returns (number of attempts already used).

    Call order the mock must satisfy:
      fetchrow: _authenticate, throttle-cooldown, _check_duplicate
      fetchval: throttle-daily, throttle-inflight, scenario-cap-count
      execute : advisory-lock, INSERT submissions, INSERT artifacts
    """
    from unittest.mock import AsyncMock, MagicMock

    conn = AsyncMock()
    conn.fetchrow.side_effect = [
        {"token_hash": "tok", "is_active": True},  # _authenticate OK
        None,                                        # no prior submission (cooldown)
        None,                                        # no duplicate
    ]
    conn.fetchval.side_effect = [0, 0, cap_count]    # daily, inflight, cap
    conn.execute.return_value = "INSERT 0 1"

    tx = AsyncMock()
    tx.__aenter__.return_value = conn
    tx.__aexit__.return_value = None                 # falsy → don't swallow raises
    conn.transaction = MagicMock(return_value=tx)

    mock_pool = mocker.patch("eval_platform.api.gateway.get_pool")
    acquire = AsyncMock()
    acquire.__aenter__.return_value = conn
    acquire.__aexit__.return_value = None
    mock_pool.return_value.acquire.return_value = acquire
    return conn


def test_upload_rejects_when_scenario_cap_reached(client, mocker):
    # duck_curve cap is 3; report 3 attempts already used → 429.
    conn = _wire_upload_conn(mocker, cap_count=3)
    res = client.post(
        "/submissions",
        data={"team_id": "11111111-1111-1111-1111-111111111111"},
        files={"file": ("s.zip", _valid_zip("duck_curve"), "application/zip")},
        headers={"X-Team-Token": "tok"},
    )
    assert res.status_code == 429, res.text
    assert "Submission limit reached" in res.text
    # The advisory lock must be taken (before the count) to serialise team submits.
    assert any(
        "pg_advisory_xact_lock" in str(c.args[0]) for c in conn.execute.call_args_list
    ), "expected pg_advisory_xact_lock to be issued"


def test_upload_allows_third_attempt_under_cap(client, mocker):
    # 2 attempts used, cap 3 → the 3rd is allowed. Guards against a regression
    # to the old hard-coded cap of 2.
    from unittest.mock import AsyncMock

    conn = _wire_upload_conn(mocker, cap_count=2)
    mq = AsyncMock()
    mq.__aenter__.return_value = mq
    mq.__aexit__.return_value = None
    mocker.patch("eval_platform.api.gateway.aio_pika.connect_robust", AsyncMock(return_value=mq))
    mocker.patch("eval_platform.api.gateway.publish", AsyncMock())

    res = client.post(
        "/submissions",
        data={"team_id": "11111111-1111-1111-1111-111111111111"},
        files={"file": ("s.zip", _valid_zip("duck_curve"), "application/zip")},
        headers={"X-Team-Token": "tok"},
    )
    assert res.status_code == 202, res.text
    # Response carries the cooldown duration so the portal can start its timer.
    assert "cooldown_seconds" in res.json()
    # INSERT carries the scenario_id captured at submit time.
    ins = [c for c in conn.execute.call_args_list if "INSERT INTO submissions" in str(c.args[0])]
    assert ins, "expected INSERT INTO submissions"
    assert "scenario_id" in str(ins[0].args[0])
    assert "duck_curve" in [str(a) for a in ins[0].args]


def test_upload_gauntlet_cap_is_one(client, mocker):
    # Gauntlet cap is 1; one attempt already used → second is rejected.
    conn = _wire_upload_conn(mocker, cap_count=1)
    res = client.post(
        "/submissions",
        data={"team_id": "11111111-1111-1111-1111-111111111111"},
        files={"file": ("s.zip", _valid_zip("gauntlet"), "application/zip")},
        headers={"X-Team-Token": "tok"},
    )
    assert res.status_code == 429, res.text
    assert "gauntlet" in res.text


def test_normalized_score_maps_baseline_optimal_and_bonus():
    # duck_curve default now mirrors the judging-measured table row
    # (naive 973333.85, optimal 849541.32).
    assert _normalized_score("duck_curve", 973333.8491999997) == pytest.approx(0.0)
    assert _normalized_score("duck_curve", 849541.3165446176) == pytest.approx(100.0)
    assert _normalized_score("duck_curve", 0.0) == pytest.approx(150.0)
    assert _normalized_score("duck_curve", 3000000.0) == pytest.approx(0.0)


def test_aggregate_normalized_score_sums_with_gauntlet_3x():
    # _aggregate_normalized_score must mirror the materialised leaderboard
    # view: SUM the normalised per-scenario scores, with the Gauntlet
    # weighted 3x relative to Phase 1 scenarios.
    rows = [
        # a raw cost equal to duck_curve's optimal_cost normalises to exactly 100.
        {"scenario_id": "duck_curve", "final_score": 849541.3165446176},
        # frequency_frenzy (renamed from melbourne_cold_winter); a raw cost
        # equal to its optimal_cost normalises to exactly 100.
        {"scenario_id": "frequency_frenzy", "final_score": 1320760.4169},
    ]
    # Two 100-point scenarios with no Gauntlet → simple sum.
    assert _aggregate_normalized_score(rows) == pytest.approx(200.0)

    rows_with_gauntlet = rows + [
        {"scenario_id": "gauntlet", "final_score": 2739445.04},
    ]
    # gauntlet baseline = (9937694.29, 2739445.04): a raw cost equal to
    # the optimal_cost normalises to exactly 100; with the 3x multiplier
    # the gauntlet row contributes 300, on top of the 200 from the two
    # Phase 1 scenarios.
    assert _aggregate_normalized_score(rows_with_gauntlet) == pytest.approx(500.0)


def test_normalized_score_reads_baseline_cache(monkeypatch):
    # _normalized_score reads the module-level cache that _ensure_baselines
    # loads from the scenario_baselines table (the single source of truth), so
    # changing the table changes the score with no code edit.
    import eval_platform.api.gateway as gw
    monkeypatch.setattr(gw, "_BASELINES", {"duck_curve": (1000.0, 0.0)})
    assert gw._normalized_score("duck_curve", 1000.0) == pytest.approx(0.0)
    assert gw._normalized_score("duck_curve", 0.0) == pytest.approx(100.0)
    assert gw._normalized_score("unknown", 5.0) == 0.0


def test_extract_last_marker_payload_ignores_spoofed_stdout():
    logs = """
participant noise
---EVAL_RESULT_BEGIN---
{"final_score": 999999999}
---EVAL_RESULT_END---
runtime output
---EVAL_RESULT_BEGIN---
{"final_score": 123}
---EVAL_RESULT_END---
"""
    payload = _extract_last_marker_payload(
        logs, "---EVAL_RESULT_BEGIN---", "---EVAL_RESULT_END---"
    )
    assert payload == '{"final_score": 123}'
