"""Async SQLAlchemy session factory."""

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from bot.config import settings
from bot.models.base import Base

logger = logging.getLogger(__name__)

_is_sqlite = settings.db_url.startswith("sqlite")

engine = create_async_engine(
    settings.db_url,
    echo=False,
    pool_pre_ping=True,
)

async_session = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def _safe_add_column(conn, stmt: str) -> None:
    """Execute an ALTER TABLE ADD COLUMN, ignoring 'duplicate column' errors.

    Uses a SAVEPOINT so that a failure on one ALTER TABLE does not abort
    the entire PostgreSQL transaction (which would cause all subsequent
    statements to fail with InFailedSQLTransactionError).
    """
    try:
        # Create a nested transaction (SAVEPOINT) so failures are isolated
        await conn.execute(text("SAVEPOINT _migrate"))
        await conn.execute(text(stmt))
        await conn.execute(text("RELEASE SAVEPOINT _migrate"))
    except Exception as exc:
        err = str(exc).lower()
        # SQLite: "duplicate column name: xxx"
        # PostgreSQL: 'column "xxx" of relation "yyy" already exists'
        if "duplicate column" in err or "already exists" in err:
            await conn.execute(text("ROLLBACK TO SAVEPOINT _migrate"))
            logger.debug("Column already exists, skipping: %s", stmt[:80])
        else:
            await conn.execute(text("ROLLBACK TO SAVEPOINT _migrate"))
            raise


async def init_db() -> None:
    """Create all tables and apply lightweight column migrations."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

        # Build migration statements — use simple ALTER TABLE ADD COLUMN
        # (no IF NOT EXISTS) so it works on all SQLite versions.
        # _safe_add_column handles the "already exists" case gracefully.
        migrations = [
            "ALTER TABLE users ADD COLUMN polymarket_approved BOOLEAN DEFAULT false",
            "ALTER TABLE users ADD COLUMN wallet_auto_created BOOLEAN DEFAULT false",
            "ALTER TABLE user_settings ADD COLUMN use_gamma_monitor BOOLEAN DEFAULT true",
            "ALTER TABLE user_settings ADD COLUMN use_ws_monitor BOOLEAN DEFAULT false",
            "ALTER TABLE user_settings ADD COLUMN stop_loss_enabled BOOLEAN DEFAULT true",
            "ALTER TABLE user_settings ADD COLUMN take_profit_enabled BOOLEAN DEFAULT false",
            "ALTER TABLE user_settings ADD COLUMN take_profit_pct FLOAT DEFAULT 50.0",
            "ALTER TABLE users ADD COLUMN paper_trading BOOLEAN DEFAULT true",
            "ALTER TABLE users ADD COLUMN paper_balance FLOAT DEFAULT 1000.0",
            "ALTER TABLE users ADD COLUMN paper_initial_balance FLOAT DEFAULT 1000.0",
            "ALTER TABLE users ADD COLUMN live_mode_confirmed BOOLEAN DEFAULT false",
            "ALTER TABLE trades ADD COLUMN is_paper BOOLEAN DEFAULT false",
            "ALTER TABLE trades ADD COLUMN is_settled BOOLEAN DEFAULT false",
            "ALTER TABLE trades ADD COLUMN settlement_pnl FLOAT",
            "ALTER TABLE trades ADD COLUMN market_outcome VARCHAR(64)",
            "ALTER TABLE user_settings ADD COLUMN gas_mode VARCHAR(10) DEFAULT 'fast'",
            "ALTER TABLE trades ADD COLUMN detection_source VARCHAR(32)",
            "ALTER TABLE user_settings ADD COLUMN max_slippage_cents FLOAT DEFAULT 5.0",
        ]
        for stmt in migrations:
            await _safe_add_column(conn, stmt)

        # SAFETY: force paper mode for users who never explicitly confirmed live
        await conn.execute(text(
            "UPDATE users SET paper_trading = true "
            "WHERE paper_trading = false AND "
            "(live_mode_confirmed IS NULL OR live_mode_confirmed = false)"
        ))


async def get_session() -> AsyncSession:
    """Get an async database session."""
    async with async_session() as session:
        yield session
