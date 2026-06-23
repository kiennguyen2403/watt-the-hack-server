"""Shared helpers: DB connection pool and MQ publish."""
from __future__ import annotations

import json
import logging

import aio_pika
import asyncpg

from eval_platform import config

log = logging.getLogger(__name__)

_pool: asyncpg.Pool | None = None

_ARTIFACT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS submission_artifacts (
    submission_id UUID PRIMARY KEY REFERENCES submissions(id) ON DELETE CASCADE,
    zip_data      BYTEA NOT NULL
);

CREATE TABLE IF NOT EXISTS submission_eval_artifacts (
    submission_id UUID NOT NULL REFERENCES submissions(id) ON DELETE CASCADE,
    scenario_id   TEXT NOT NULL,
    result_json   JSONB NOT NULL,
    eval_log      TEXT,
    PRIMARY KEY (submission_id, scenario_id)
);
"""

# Idempotent forward-compat migrations applied at startup, before the app
# serves traffic. Adding the scenario_id column here (rather than as a manual
# SQL step) means a fresh gateway rollout self-migrates with no ordering hazard:
# the column exists before the new upload_submission INSERT runs.
#
# scenario_id on submissions lets the per-scenario attempt cap count IN-FLIGHT
# submissions, not just scored ones. Without it the cap counted only `scores`
# rows (written asynchronously after eval), so concurrent submits from a team
# (up to 6 members) could all read count=0 and all slip past the cap. The
# column is nullable + no default → instant metadata-only add, no table rewrite,
# no backfill of historical rows (they're terminal and ignored by go-forward
# counting).
_SUBMISSIONS_MIGRATION_SQL = """
ALTER TABLE submissions ADD COLUMN IF NOT EXISTS scenario_id TEXT;
CREATE INDEX IF NOT EXISTS submissions_team_scenario_idx
    ON submissions (team_id, scenario_id);
"""


async def ensure_artifact_schema(db: asyncpg.Connection) -> None:
    """Create DB-backed artifact tables + apply idempotent column migrations
    for clusters upgraded from older manifests."""
    await db.execute(_ARTIFACT_SCHEMA_SQL)
    await db.execute(_SUBMISSIONS_MIGRATION_SQL)


async def init_pool(min_size: int = 1, max_size: int = 5) -> None:
    """Create the shared asyncpg connection pool. Call once at app startup."""
    global _pool
    _pool = await asyncpg.create_pool(
        config.DATABASE_URL, min_size=min_size, max_size=max_size
    )
    async with _pool.acquire() as db:
        await ensure_artifact_schema(db)
    log.info("DB pool ready (min=%d max=%d)", min_size, max_size)


def get_pool() -> asyncpg.Pool:
    """Return the shared pool. Raises if init_pool() was never called."""
    if _pool is None:
        raise RuntimeError("DB pool not initialised — call init_pool() at startup")
    return _pool


async def get_db() -> asyncpg.Connection:
    """Open a single persistent connection (for long-running workers)."""
    return await asyncpg.connect(config.DATABASE_URL)


async def publish(queue: str, payload: dict, *, channel: aio_pika.abc.AbstractChannel) -> None:
    """
    Publish a persistent JSON message to the eval.direct exchange.
    Caller must pass an already-open channel (reuse across messages).
    """
    exchange = await channel.declare_exchange(
        config.EXCHANGE_NAME, aio_pika.ExchangeType.DIRECT, durable=True
    )
    await channel.declare_queue(
        queue,
        durable=True,
        arguments={"x-dead-letter-exchange": config.DLX_NAME},
    )
    await exchange.publish(
        aio_pika.Message(
            body=json.dumps(payload).encode(),
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            content_type="application/json",
        ),
        routing_key=queue,
    )
    log.debug("Published to %s: %s", queue, payload.get("submission_id", "?"))


async def setup_mq_topology(channel: aio_pika.abc.AbstractChannel) -> None:
    """
    Declare all exchanges and queues. Idempotent — safe to call on every startup.
    Matches the topology pre-declared in infra/k8s/03-configmaps.yaml.
    """
    exchange = await channel.declare_exchange(
        config.EXCHANGE_NAME, aio_pika.ExchangeType.DIRECT, durable=True
    )
    dlx = await channel.declare_exchange(
        config.DLX_NAME, aio_pika.ExchangeType.DIRECT, durable=True
    )

    for queue_name in (config.QUEUE_BUILD, config.QUEUE_EVALUATE, config.QUEUE_CLEANUP):
        q = await channel.declare_queue(
            queue_name,
            durable=True,
            arguments={"x-dead-letter-exchange": config.DLX_NAME},
        )
        await q.bind(exchange, routing_key=queue_name)

    for dead_name in (f"{config.QUEUE_BUILD}.dead", f"{config.QUEUE_EVALUATE}.dead"):
        dq = await channel.declare_queue(dead_name, durable=True)
        routing_key = dead_name.replace(".dead", "")
        await dq.bind(dlx, routing_key=routing_key)
