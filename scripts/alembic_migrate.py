#!/usr/bin/env python3
"""Idempotent Alembic migrate entrypoint used by the deploy pipeline.

Handles three environment states safely:

1. Fresh DB — no tables at all.
   Runs ``alembic upgrade head``; ``migrations/env.py`` creates the ORM
   baseline schema and stamps the Alembic cutover revision first
   (``core.schema_bootstrap``). The Alembic chain starts after the
   original raw-SQL baseline, so an empty DB cannot run the first Alembic
   revision directly.

2. Legacy DB — schema was created by ``init_db()`` with no
   ``alembic_version`` table.
   Detects by checking for a known-baseline table
   (``connector_configs``) and then stamps the baseline revision
   (``BASELINE_REVISION``) before running ``upgrade head``.

3. Already managed — ``alembic_version`` exists.
   Just runs ``upgrade head``.

Design goals:
- Safe to run on every deploy.
- No operator action required for the Alembic cutover.
- Logs exactly which path was taken so the deploy log is auditable.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy import text as _sa_text

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.config import settings  # noqa: E402
from core.schema_bootstrap import BASELINE_REVISION  # noqa: E402

# A table that exists after the full init_db() / v480 chain.
BASELINE_PROBE_TABLE = "connector_configs"
ALEMBIC_VERSION_TABLE = "alembic_version"
REQUIRED_RUNTIME_TABLES = frozenset(
    {
        # A2A task execution writes here synchronously before dispatch. A
        # stamped-but-missing table caused prod A2A commerce to return 500
        # on 2026-06-14; migration success must verify more than version_num.
        "a2a_tasks",
        "capability_readiness_records",
        "capability_evidence_records",
        "capability_promotion_events",
        # Billing entitlement + tenant CDC triggers (v4.0.0 tables with no
        # ORM model). The empty-database bootstrap stamps past v4.0.0, so
        # only the v6z19 repair creates them; a green upgrade must prove it.
        "billing_subscriptions",
        "cdc_triggers",
        # Agent checkpoint store (v6z22, no ORM model). The Postgres
        # checkpointer refuses to start without them.
        "checkpoint_migrations",
        "checkpoints",
        "checkpoint_blobs",
        "checkpoint_writes",
        # Commerce arbiter decisions (v6z88): purchase and POS handoffs write
        # and consume them synchronously.
        "audit_chain_witness_checkpoints",
        "commerce_arbiter_decisions",
        # UCP checkout sessions, carts, orders and idempotency records (v6z89):
        # every UCP write reads or writes them synchronously.
        "commerce_checkout_sessions",
        "commerce_carts",
        "commerce_orders",
        "commerce_ucp_idempotency",
        # Plural payment operation records and RBI AFA evidence (v6z90): the
        # executor and UCP completion write and read them synchronously.
        "commerce_payment_operations",
        "commerce_afa_evidence",
        # Merchant custom domains (v6z91): the custom-domain routes read and write it.
        "merchant_custom_domains",
        # MediaVault tenant-isolated multimodal assets (v6z125).
        "media_assets",
        # Multimedia chat threads and encrypted messages (v6z126).
        "chat_threads",
        "chat_messages",
        # Unified duplex voice sessions (v6z127).
        "voice_sessions",
        # Encrypted Trace Payload Vault (v6z129).
        "trace_payload_vault",
        # Durable hybrid sync-to-async execution ledger (v6z130).
        "agent_runs",
    }
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("alembic_migrate")


def _sync_url() -> str:
    return settings.db_url.replace("+asyncpg", "").replace("postgresql+asyncpg", "postgresql")


def _alembic_cfg() -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", _sync_url())
    return cfg


def _assert_required_runtime_tables(engine) -> None:
    with engine.connect() as conn:
        tables = set(inspect(conn).get_table_names())
    missing = sorted(REQUIRED_RUNTIME_TABLES - tables)
    if missing:
        joined = ", ".join(missing)
        raise RuntimeError(
            "Alembic reported success but required runtime tables are missing: "
            f"{joined}. Add or repair the forward migration before deploying."
        )


def _assert_database_index_health() -> None:
    """Reject a rollout when the effective PostgreSQL catalog is unhealthy."""
    from scripts.check_database_indexes import audit_database  # noqa: PLC0415

    failures = audit_database(settings.db_url)
    if failures:
        raise RuntimeError("Database index verification failed after Alembic upgrade:\n\n" + "\n\n".join(failures))


# Session-scoped advisory lock distinct from migrations/env.py's transaction-scoped
# empty-DB bootstrap lock (4815162342) so concurrent migrate jobs serialize end-to-end
# even across autocommit_block() revisions without self-deadlocking.
MIGRATE_WRAPPER_ADVISORY_LOCK = 4815162343


@contextmanager
def _migration_advisory_lock(engine) -> Iterator[None]:
    """Acquire and release a session-scoped PostgreSQL advisory lock on an autocommit connection."""
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as lock_conn:
        logger.info("acquiring migration advisory lock %d", MIGRATE_WRAPPER_ADVISORY_LOCK)
        lock_conn.execute(
            _sa_text("SELECT pg_advisory_lock(:key)"),
            {"key": MIGRATE_WRAPPER_ADVISORY_LOCK},
        )
        try:
            yield
        finally:
            lock_conn.execute(
                _sa_text("SELECT pg_advisory_unlock(:key)"),
                {"key": MIGRATE_WRAPPER_ADVISORY_LOCK},
            )
            logger.info("released migration advisory lock %d", MIGRATE_WRAPPER_ADVISORY_LOCK)


def _upgrade_head_and_verify(cfg: Config, engine, complete_message: str) -> None:
    command.upgrade(cfg, "head")
    _assert_required_runtime_tables(engine)
    _assert_database_index_health()
    logger.info(complete_message)


def main() -> int:
    url = _sync_url()
    logger.info("connecting to database for pre-rollout migration check")
    engine = create_engine(url, pool_pre_ping=True)
    with _migration_advisory_lock(engine):
        with engine.connect() as conn:
            inspector = inspect(conn)
            tables = set(inspector.get_table_names())

        cfg = _alembic_cfg()

        if ALEMBIC_VERSION_TABLE in tables:
            logger.info("alembic_version present — running upgrade head")
            _upgrade_head_and_verify(cfg, engine, "alembic upgrade head complete")
            return 0

        if BASELINE_PROBE_TABLE in tables:
            logger.info(
                "legacy schema detected (no alembic_version, %s present) — stamping %s then upgrading head",
                BASELINE_PROBE_TABLE,
                BASELINE_REVISION,
            )
            command.stamp(cfg, BASELINE_REVISION)
            _upgrade_head_and_verify(cfg, engine, "stamp + upgrade complete")
            return 0

        if not tables:
            logger.info(
                "empty database — creating ORM baseline, stamping %s, then upgrading head",
                BASELINE_REVISION,
            )
            # migrations/env.py builds and stamps the baseline inside the upgrade.
            _upgrade_head_and_verify(cfg, engine, "empty database bootstrap + upgrade complete")
            return 0

        table_sample = ", ".join(sorted(tables)[:10])
        raise RuntimeError(
            "Database has existing tables but no alembic_version and no "
            f"{BASELINE_PROBE_TABLE!r} baseline probe table. Refusing to guess "
            f"migration state. Existing tables include: {table_sample}"
        )


if __name__ == "__main__":
    sys.exit(main())
