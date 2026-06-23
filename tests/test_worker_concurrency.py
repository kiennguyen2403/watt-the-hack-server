"""Regression test for the worker shared-connection bug.

Before the fix, build/eval workers shared one asyncpg connection across
concurrent message handlers (build prefetch=2, eval prefetch=4). Two concurrent
handlers issuing queries on the same connection hit asyncpg's
"another operation is in progress" error; the build never published its
evaluate message and the submission was lost to the dead-letter queue
(observed ~10% loss under a 30-concurrent burst).

The workers now acquire a connection per message from the pool. This test
fails if anyone reintroduces a shared connection.
"""
import asyncio
import json

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from eval_platform.workers import build_worker


class _ConcurrentUseError(Exception):
    pass


class FakeConn:
    """Mimics asyncpg's one-operation-at-a-time-per-connection constraint."""

    def __init__(self):
        self._busy = False

    async def execute(self, *args, **kwargs):
        if self._busy:
            raise _ConcurrentUseError("another operation is in progress")
        self._busy = True
        await asyncio.sleep(0)  # yield so a concurrent caller can interleave
        self._busy = False


class _Acquire:
    def __init__(self, registry):
        self._registry = registry

    async def __aenter__(self):
        conn = FakeConn()
        self._registry.append(conn)
        return conn

    async def __aexit__(self, *exc):
        return False


class FakePool:
    def __init__(self):
        self.handed_out = []

    def acquire(self):
        return _Acquire(self.handed_out)


def _message():
    m = MagicMock()
    m.body = json.dumps({
        "submission_id": "sub",
        "team_id": "team",
        "requirements_hash": "d" * 64,
        "gpu_required": False,
        "scenario_id": "duck_curve",
    }).encode()
    process_cm = MagicMock()
    process_cm.__aenter__ = AsyncMock(return_value=None)
    process_cm.__aexit__ = AsyncMock(return_value=None)
    m.process.return_value = process_cm
    return m


@pytest.mark.asyncio
async def test_concurrent_builds_each_get_their_own_connection():
    pool = FakePool()

    async def _noop_publish(*args, **kwargs):
        return None

    with patch("eval_platform.workers.build_worker.get_pool", return_value=pool), \
         patch("eval_platform.workers.build_worker._image_exists", return_value=True), \
         patch("eval_platform.workers.build_worker.publish", _noop_publish):
        # Two handlers concurrently — must NOT raise _ConcurrentUseError.
        await asyncio.gather(
            build_worker._handle_build(_message(), AsyncMock()),
            build_worker._handle_build(_message(), AsyncMock()),
        )

    # One connection acquired per handler, not a single shared connection.
    assert len(pool.handed_out) == 2
