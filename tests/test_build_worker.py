import json
import pytest
from unittest.mock import AsyncMock, patch, MagicMock, ANY

from eval_platform.workers.build_worker import _handle_build


def _pool_patch(db_mock):
    """Patch get_pool() so .acquire() yields db_mock as an async context manager."""
    acquire_cm = MagicMock()
    acquire_cm.__aenter__ = AsyncMock(return_value=db_mock)
    acquire_cm.__aexit__ = AsyncMock(return_value=None)
    pool = MagicMock()
    pool.acquire.return_value = acquire_cm
    return patch("eval_platform.workers.build_worker.get_pool", return_value=pool)


def _message(payload):
    m = MagicMock()
    m.body = json.dumps(payload).encode()
    process_cm = MagicMock()
    process_cm.__aenter__ = AsyncMock(return_value=None)
    process_cm.__aexit__ = AsyncMock(return_value=None)
    m.process.return_value = process_cm
    return m


@pytest.mark.asyncio
async def test_handle_build_cache_hit():
    """Build worker when the image is already in the registry (cache hit)."""
    db_mock = AsyncMock()
    message_mock = _message({
        "submission_id": "sub_123",
        "team_id": "team_1",
        "requirements_hash": "a" * 64,
        "gpu_required": False,
    })
    with _pool_patch(db_mock), \
         patch("eval_platform.workers.build_worker._image_exists", return_value=True), \
         patch("eval_platform.workers.build_worker.publish", new_callable=AsyncMock) as publish_mock:
        await _handle_build(message_mock, AsyncMock())

        db_mock.execute.assert_any_call(
            "UPDATE submissions SET status='BUILDING', build_started_at=$2 WHERE id=$1",
            "sub_123", ANY,
        )
        assert publish_mock.called


@pytest.mark.asyncio
async def test_handle_build_cache_miss():
    """Build worker when cache misses and a Kaniko job is spawned."""
    db_mock = AsyncMock()
    message_mock = _message({
        "submission_id": "sub_456",
        "team_id": "team_2",
        "requirements_hash": "b" * 64,
        "gpu_required": True,
    })
    # `_load_k8s` now returns a (BatchV1Api, CoreV1Api) tuple so the build
    # worker can fetch Kaniko pod logs on failure. Mirror that here.
    with _pool_patch(db_mock), \
         patch("eval_platform.workers.build_worker._image_exists", return_value=False), \
         patch("eval_platform.workers.build_worker._load_k8s", return_value=(MagicMock(), MagicMock())), \
         patch("eval_platform.workers.build_worker._run_kaniko", new_callable=AsyncMock) as kaniko_mock, \
         patch("eval_platform.workers.build_worker.publish", new_callable=AsyncMock) as publish_mock:
        await _handle_build(message_mock, AsyncMock())

        assert kaniko_mock.called
        assert publish_mock.called
