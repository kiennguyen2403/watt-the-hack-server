"""Tests for the admin ops console endpoints (`/admin/*`).

These tests exercise the wiring + auth + parameterisation of each admin route,
without spinning up a real Postgres. The DB pool is patched out per-test so
each endpoint sees a tailored AsyncMock that records the SQL it received and
returns a canned result.

The tests deliberately do NOT mock the rest of the gateway (e.g. baseline
caching) — we only stub what the admin code path touches.
"""

from __future__ import annotations

import io
import json
import os
import zipfile
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

# Ensure ADMIN_TOKEN is deterministic before the gateway module loads.
os.environ.setdefault("ADMIN_TOKEN", "test-admin-token")

ADMIN_TOKEN = os.environ["ADMIN_TOKEN"]
ADMIN_HEADER = {"X-Admin-Token": ADMIN_TOKEN}


def _patch_pool(mocker, conn: AsyncMock) -> MagicMock:
    """Wire `get_pool().acquire()` to yield the given AsyncMock connection."""
    mock_pool = mocker.patch("eval_platform.api.gateway.get_pool")
    acquire = AsyncMock()
    acquire.__aenter__.return_value = conn
    acquire.__aexit__.return_value = None
    mock_pool.return_value.acquire.return_value = acquire
    return mock_pool


def _build_zip(strategy_src: str = "class S: pass\n") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("strategy.py", strategy_src)
        zf.writestr("requirements.txt", "")
        zf.writestr(
            "metadata.json",
            json.dumps(
                {
                    "strategy_name": "TestStrat",
                    "entrypoint": "strategy.py",
                    "class_name": "S",
                    "scenario_id": "duck_curve",
                }
            ),
        )
    return buf.getvalue()


# ── Auth gate ────────────────────────────────────────────────────────────────


def test_admin_list_teams_rejects_missing_token(client):
    res = client.get("/admin/teams")
    assert res.status_code == 401


def test_admin_list_teams_rejects_wrong_token(client):
    res = client.get("/admin/teams", headers={"X-Admin-Token": "wrong"})
    assert res.status_code == 401


# ── /admin/teams (GET / POST / PATCH / DELETE) ───────────────────────────────


def test_admin_list_teams_returns_rows(client, mocker):
    conn = AsyncMock()
    conn.fetch.return_value = [
        {
            "id": "11111111-1111-1111-1111-111111111111",
            "name": "Alpha",
            "email": "a@x.com",
            "is_active": True,
            "created_at": "2026-01-01T00:00:00+00:00",
            "submission_count": 3,
            "score_count": 2,
            "leaderboard_score": 87.5,
        }
    ]
    _patch_pool(mocker, conn)

    res = client.get("/admin/teams", headers=ADMIN_HEADER)
    assert res.status_code == 200, res.text
    body = res.json()
    assert len(body) == 1
    assert body[0]["name"] == "Alpha"
    assert body[0]["submission_count"] == 3
    assert body[0]["leaderboard_score"] == 87.5


def test_admin_create_team_returns_plaintext_token(client, mocker):
    conn = AsyncMock()
    conn.execute.return_value = "INSERT 0 1"
    _patch_pool(mocker, conn)

    res = client.post(
        "/admin/teams",
        headers=ADMIN_HEADER,
        json={"name": "Bravo", "email": None},
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["name"] == "Bravo"
    # Token is generated server-side; just confirm it's a non-trivial string.
    assert isinstance(body["token"], str) and len(body["token"]) >= 16
    # The INSERT was issued with our generated token + name.
    conn.execute.assert_called_once()
    sql = conn.execute.call_args.args[0]
    assert "INSERT INTO teams" in sql


def test_admin_create_team_409_on_duplicate_name(client, mocker):
    conn = AsyncMock()
    conn.execute.side_effect = asyncpg.UniqueViolationError("dup")
    _patch_pool(mocker, conn)

    res = client.post(
        "/admin/teams", headers=ADMIN_HEADER, json={"name": "Alpha"}
    )
    assert res.status_code == 409


def test_admin_create_team_rejects_blank_name(client, mocker):
    _patch_pool(mocker, AsyncMock())
    res = client.post("/admin/teams", headers=ADMIN_HEADER, json={"name": "  "})
    assert res.status_code == 400


def test_admin_update_team_toggles_is_active(client, mocker):
    conn = AsyncMock()
    conn.execute.return_value = "UPDATE 1"
    _patch_pool(mocker, conn)

    res = client.patch(
        "/admin/teams/abc",
        headers=ADMIN_HEADER,
        json={"is_active": False},
    )
    assert res.status_code == 200, res.text
    sql = conn.execute.call_args.args[0]
    assert "is_active" in sql
    # Soft-disable should not touch scores or submissions.
    assert "DELETE" not in sql


def test_admin_update_team_404_when_no_rows_changed(client, mocker):
    conn = AsyncMock()
    conn.execute.return_value = "UPDATE 0"
    _patch_pool(mocker, conn)

    res = client.patch(
        "/admin/teams/missing", headers=ADMIN_HEADER, json={"name": "Nope"}
    )
    assert res.status_code == 404


def test_admin_update_team_rejects_empty_body(client, mocker):
    _patch_pool(mocker, AsyncMock())
    res = client.patch("/admin/teams/abc", headers=ADMIN_HEADER, json={})
    assert res.status_code == 400


def test_admin_delete_team_requires_exact_confirm_phrase(client, mocker):
    conn = AsyncMock()
    conn.fetchrow.return_value = {"name": "Alpha"}
    _patch_pool(mocker, conn)

    res = client.delete(
        "/admin/teams/abc?confirm=Wrong", headers=ADMIN_HEADER
    )
    assert res.status_code == 400


def test_admin_delete_team_cascades_and_refreshes_leaderboard(client, mocker):
    conn = AsyncMock()
    conn.fetchrow.return_value = {"name": "Alpha"}
    # asyncpg's transaction() returns an async context manager.
    tx_ctx = AsyncMock()
    tx_ctx.__aenter__.return_value = None
    tx_ctx.__aexit__.return_value = None
    conn.transaction = MagicMock(return_value=tx_ctx)
    _patch_pool(mocker, conn)

    res = client.delete(
        "/admin/teams/abc?confirm=Alpha", headers=ADMIN_HEADER
    )
    assert res.status_code == 200, res.text

    sqls = [c.args[0] for c in conn.execute.call_args_list]
    # Ordering matters: scores → submissions → teams → REFRESH + NOTIFY.
    delete_scores_idx = next(i for i, s in enumerate(sqls) if s.startswith("DELETE FROM scores"))
    delete_subs_idx = next(i for i, s in enumerate(sqls) if s.startswith("DELETE FROM submissions"))
    delete_teams_idx = next(i for i, s in enumerate(sqls) if s.startswith("DELETE FROM teams"))
    refresh_idx = next(i for i, s in enumerate(sqls) if "REFRESH MATERIALIZED VIEW" in s)
    notify_idx = next(i for i, s in enumerate(sqls) if "NOTIFY leaderboard_updated" in s)
    assert delete_scores_idx < delete_subs_idx < delete_teams_idx < refresh_idx < notify_idx


def test_admin_delete_team_404_when_team_missing(client, mocker):
    conn = AsyncMock()
    conn.fetchrow.return_value = None
    _patch_pool(mocker, conn)
    res = client.delete("/admin/teams/missing?confirm=x", headers=ADMIN_HEADER)
    assert res.status_code == 404


# ── /admin/submissions ──────────────────────────────────────────────────────


def test_admin_list_submissions_returns_rows(client, mocker):
    conn = AsyncMock()
    conn.fetch.return_value = [
        {
            "id": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "team_id": "11111111-1111-1111-1111-111111111111",
            "team_name": "Alpha",
            "strategy_name": "GreedyBattery",
            "status": "COMPLETED",
            "status_message": None,
            "submitted_at": "2026-06-01T10:00:00+00:00",
            "eval_finished_at": "2026-06-01T10:05:00+00:00",
            "scenario_id": "duck_curve",
            "final_score": 1234567.0,
            "has_zip": True,
        }
    ]
    _patch_pool(mocker, conn)

    res = client.get("/admin/submissions", headers=ADMIN_HEADER)
    assert res.status_code == 200, res.text
    rows = res.json()
    assert len(rows) == 1
    assert rows[0]["team_name"] == "Alpha"
    assert rows[0]["has_zip"] is True


def test_admin_list_submissions_passes_filters_as_positional_params(client, mocker):
    conn = AsyncMock()
    conn.fetch.return_value = []
    _patch_pool(mocker, conn)

    res = client.get(
        "/admin/submissions?team_id=tid&scenario_id=duck_curve&status=COMPLETED",
        headers=ADMIN_HEADER,
    )
    assert res.status_code == 200
    # The endpoint issues TWO fetches per request: the submission listing query
    # (call 0), then `_ensure_baselines` reads scenario_baselines (call 1) so
    # the normalized-score column reflects the latest table values. We want to
    # assert on the listing query, so pick it out by content rather than index
    # to stay robust to future fetch additions.
    listing_call = next(
        c for c in conn.fetch.call_args_list if "FROM submissions" in str(c.args[0])
    )
    sql = listing_call.args[0]
    args = listing_call.args
    assert "WHERE" in sql
    assert "s.team_id" in sql
    assert "s.status" in sql
    assert "EXISTS" in sql  # scenario_id filter
    assert "sc.scenario_id =" in sql  # subquery reuses the scenario placeholder
    assert "tid" in args
    assert "duck_curve" in args
    assert "COMPLETED" in args


def test_admin_get_source_extracts_entrypoint_from_zip(client, mocker):
    conn = AsyncMock()
    conn.fetchrow.return_value = {
        "zip_data": _build_zip("class HelloController: pass\n"),
        "entrypoint": "strategy.py",
    }
    _patch_pool(mocker, conn)

    res = client.get(
        "/admin/submissions/sid/source", headers=ADMIN_HEADER
    )
    assert res.status_code == 200, res.text
    assert "HelloController" in res.text


def test_admin_get_source_404_when_entrypoint_missing(client, mocker):
    # Build a zip without strategy.py to confirm we surface the missing file.
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("requirements.txt", "")
    conn = AsyncMock()
    conn.fetchrow.return_value = {
        "zip_data": buf.getvalue(),
        "entrypoint": "strategy.py",
    }
    _patch_pool(mocker, conn)
    res = client.get("/admin/submissions/sid/source", headers=ADMIN_HEADER)
    assert res.status_code == 404


def test_admin_get_zip_streams_bytes_with_attachment_header(client, mocker):
    payload = _build_zip()
    conn = AsyncMock()
    conn.fetchrow.return_value = {
        "zip_data": payload,
        "strategy_name": "MyStrat",
    }
    _patch_pool(mocker, conn)

    res = client.get("/admin/submissions/sid/zip", headers=ADMIN_HEADER)
    assert res.status_code == 200, res.text
    assert res.headers["content-type"] == "application/zip"
    assert "attachment" in res.headers["content-disposition"]
    assert res.content == payload


def test_admin_delete_submission_cascades_and_refreshes(client, mocker):
    conn = AsyncMock()
    conn.fetchrow.return_value = {"id": "sid"}
    tx_ctx = AsyncMock()
    tx_ctx.__aenter__.return_value = None
    tx_ctx.__aexit__.return_value = None
    conn.transaction = MagicMock(return_value=tx_ctx)
    _patch_pool(mocker, conn)

    res = client.delete("/admin/submissions/sid", headers=ADMIN_HEADER)
    assert res.status_code == 200, res.text
    sqls = [c.args[0] for c in conn.execute.call_args_list]
    # Must DELETE scores first (FK with no cascade), THEN submissions, THEN refresh.
    delete_scores_idx = next(i for i, s in enumerate(sqls) if s.startswith("DELETE FROM scores"))
    delete_sub_idx = next(i for i, s in enumerate(sqls) if s.startswith("DELETE FROM submissions"))
    refresh_idx = next(i for i, s in enumerate(sqls) if "REFRESH MATERIALIZED VIEW" in s)
    assert delete_scores_idx < delete_sub_idx < refresh_idx


def test_admin_delete_submission_404_when_missing(client, mocker):
    conn = AsyncMock()
    conn.fetchrow.return_value = None
    _patch_pool(mocker, conn)
    res = client.delete("/admin/submissions/missing", headers=ADMIN_HEADER)
    assert res.status_code == 404


# ── /admin/leaderboard/refresh ──────────────────────────────────────────────


def test_admin_refresh_leaderboard(client, mocker):
    conn = AsyncMock()
    _patch_pool(mocker, conn)
    res = client.post("/admin/leaderboard/refresh", headers=ADMIN_HEADER)
    assert res.status_code == 200, res.text
    sqls = [c.args[0] for c in conn.execute.call_args_list]
    assert any("REFRESH MATERIALIZED VIEW" in s for s in sqls)
    assert any("NOTIFY leaderboard_updated" in s for s in sqls)


# ── /teams/{id}/submissions (team-scoped, used by the portal) ──────────────


def test_team_submissions_requires_team_token(client, mocker):
    _patch_pool(mocker, AsyncMock())
    res = client.get("/teams/tid/submissions")
    assert res.status_code == 401


def test_team_submissions_returns_recent_with_normalized_score(client, mocker):
    conn = AsyncMock()
    # _authenticate path: token_hash matches, team is active.
    conn.fetchrow.return_value = {"token_hash": "tok", "is_active": True}

    # Two fetches happen: the listing query, then _ensure_baselines. Route by
    # query content so we don't depend on call ordering.
    listing_rows = [
        {
            "id": "sub-1",
            "strategy_name": "Greedy",
            "status": "COMPLETED",
            "status_message": None,
            "submitted_at": "2026-06-01T10:00:00+00:00",
            "eval_finished_at": "2026-06-01T10:05:00+00:00",
            "raw_cost": 849541.3165446176,   # equals optimal for duck_curve → 100 points
            "scenario_id": "duck_curve",
        },
        {
            "id": "sub-2",
            "strategy_name": "Idle",
            "status": "EVALUATING",
            "status_message": None,
            "submitted_at": "2026-06-01T11:00:00+00:00",
            "eval_finished_at": None,
            "raw_cost": None,
            "scenario_id": None,
        },
    ]
    baseline_rows = [
        {"scenario_id": "duck_curve", "naive_cost": 973333.8491999997, "optimal_cost": 849541.3165446176},
    ]

    async def fetch_router(sql, *_):
        if "scenario_baselines" in sql:
            return baseline_rows
        return listing_rows

    conn.fetch.side_effect = fetch_router
    _patch_pool(mocker, conn)

    res = client.get(
        "/teams/tid/submissions",
        headers={"X-Team-Token": "tok"},
    )
    assert res.status_code == 200, res.text
    rows = res.json()
    assert len(rows) == 2
    # Completed row: raw cost flowed through, normalized score reflects baseline.
    assert rows[0]["status"] == "COMPLETED"
    assert rows[0]["raw_cost"] == pytest.approx(849541.3165446176)
    assert rows[0]["normalized_score"] == pytest.approx(100.0)
    # In-flight row: no score yet, both fields None — the portal renders the
    # loading animation in this case.
    assert rows[1]["status"] == "EVALUATING"
    assert rows[1]["raw_cost"] is None
    assert rows[1]["normalized_score"] is None


def test_team_submissions_rejects_wrong_token(client, mocker):
    conn = AsyncMock()
    # Different token_hash than the header we send below.
    conn.fetchrow.return_value = {"token_hash": "real-token", "is_active": True}
    _patch_pool(mocker, conn)
    res = client.get(
        "/teams/tid/submissions",
        headers={"X-Team-Token": "wrong-token"},
    )
    assert res.status_code == 401


def test_team_submissions_rejects_unknown_team(client, mocker):
    conn = AsyncMock()
    conn.fetchrow.return_value = None
    _patch_pool(mocker, conn)
    res = client.get(
        "/teams/unknown-tid/submissions",
        headers={"X-Team-Token": "tok"},
    )
    assert res.status_code == 401


# ── /submissions/{id}/logs fallback to build_log ────────────────────────────


def test_logs_serves_eval_log_when_present(client, mocker):
    """Eval log takes priority over build log on the happy path."""
    conn = AsyncMock()
    # _authenticate_owner reads submissions; we return a row with matching token.
    conn.fetchrow.side_effect = [
        # 1st call: _authenticate_owner sees the submission row + team_id
        {"id": "sid", "team_id": "tid"},
        # team token lookup (constant-time compare)
        {"token_hash": "tok"},
        # 2nd fetchrow: the eval_log / build_log combined query
        {"eval_log": "completed eval output", "build_log": None},
    ]
    _patch_pool(mocker, conn)
    res = client.get(
        "/submissions/sid/logs",
        headers={"X-Team-Token": "tok"},
    )
    assert res.status_code == 200, res.text
    assert "completed eval output" in res.text


def test_logs_falls_back_to_build_log_on_build_failed(client, mocker):
    """When the build failed, eval_log is null but build_log carries the Kaniko stdout."""
    conn = AsyncMock()
    conn.fetchrow.side_effect = [
        {"id": "sid", "team_id": "tid"},
        {"token_hash": "tok"},
        {"eval_log": None, "build_log": "ERROR: Could not find a version that satisfies the requirement os"},
    ]
    _patch_pool(mocker, conn)
    res = client.get(
        "/submissions/sid/logs",
        headers={"X-Team-Token": "tok"},
    )
    assert res.status_code == 200, res.text
    # Hint banner identifies the phase so participants don't confuse a build
    # failure for an eval-time issue.
    assert "Build (Kaniko) log" in res.text
    assert "Could not find a version" in res.text


def test_logs_404_when_neither_present(client, mocker):
    """Submission accepted but pod never started — no logs at all."""
    conn = AsyncMock()
    conn.fetchrow.side_effect = [
        {"id": "sid", "team_id": "tid"},
        {"token_hash": "tok"},
        {"eval_log": None, "build_log": None},
    ]
    _patch_pool(mocker, conn)
    res = client.get(
        "/submissions/sid/logs",
        headers={"X-Team-Token": "tok"},
    )
    assert res.status_code == 404


# ── /admin HTML page ────────────────────────────────────────────────────────


def test_admin_html_is_public_but_blank_until_token_entered(client):
    # The HTML viewer itself doesn't require the admin token (the page asks
    # for it client-side and uses it for the subsequent API calls). This is
    # by design — letting an org member open the page without first proving
    # admin access keeps the token out of URLs / bookmarks.
    res = client.get("/admin")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/html")
    assert "Watt The Hack" in res.text
    assert "X-Admin-Token" in res.text
