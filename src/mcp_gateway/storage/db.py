"""Async SQLite connection manager with WAL mode and numbered SQL migrations."""

from __future__ import annotations

import logging
from pathlib import Path

import aiosqlite

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


class Database:
    """Owns the gateway's SQLite connection and runs idempotent schema migrations."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected. Call connect() first.")
        return self._conn

    async def connect(self) -> None:
        """Open SQLite, enable WAL & safety pragmas, and apply pending migrations."""
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        conn = await aiosqlite.connect(str(self.db_path))
        conn.row_factory = aiosqlite.Row

        # WAL allows concurrent readers while the single async writer appends traces.
        await conn.execute("PRAGMA journal_mode = WAL;")
        await conn.execute("PRAGMA synchronous = NORMAL;")
        await conn.execute("PRAGMA busy_timeout = 5000;")
        await conn.execute("PRAGMA foreign_keys = ON;")

        self._conn = conn
        await self._apply_migrations()
        logger.info("SQLite connected at %s (WAL mode)", self.db_path)

    async def _apply_migrations(self) -> None:
        await self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version    TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            """
        )
        await self.conn.commit()

        cursor = await self.conn.execute("SELECT version FROM schema_migrations")
        rows = await cursor.fetchall()
        applied = {str(row["version"]) for row in rows}

        for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
            version = sql_file.name
            if version in applied:
                continue
            script = sql_file.read_text(encoding="utf-8")
            logger.info("Applying migration %s", version)
            await self.conn.executescript(script)
            await self.conn.execute(
                "INSERT INTO schema_migrations (version) VALUES (?)",
                (version,),
            )
            await self.conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
