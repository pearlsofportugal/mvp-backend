"""Single-run guard for long jobs, built on a Postgres session-level advisory lock.

A scheduled Cloud Run Job can start while the previous execution is still going (the first backfill
takes much longer than the gap between runs). Two enrich workers would pick the same listings and pay
for the same Gemini calls twice, so a run first takes a named lock and exits quietly when it is taken.

The lock lives as long as the dedicated connection that holds it; the database releases it if the
process dies, so a crashed run never blocks the next one. Anything that is not PostgreSQL (the test
database) has no such lock and always counts as acquired. If the lock query itself fails the run goes
ahead: the daily AI budget still bounds the spend, and refusing to work over bookkeeping would be worse.
"""
import zlib
from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy import text

from app.core.logging import get_logger

logger = get_logger(__name__)


def lock_key(name: str) -> int:
    """A stable 32-bit key for pg_advisory_lock(bigint) from a human-readable name."""
    return zlib.crc32(name.encode("utf-8"))


@asynccontextmanager
async def single_run(name: str) -> AsyncIterator[bool]:
    """Yield True when this process holds the named lock (or no lock is available), False when taken."""
    from app.database import engine

    if engine.dialect.name != "postgresql":
        yield True
        return

    key = lock_key(name)
    conn = await engine.connect()
    held = False
    try:
        try:
            # AUTOCOMMIT: no transaction left open for hours just to keep the lock alive
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            held = bool((await conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": key})).scalar())
        except Exception as exc:  # noqa: BLE001 — see module docstring
            logger.error("Could not take the %s run lock, continuing without it: %s", name, exc)
            yield True
            return
        yield held
    finally:
        try:
            if held:
                await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
        finally:
            await conn.close()
