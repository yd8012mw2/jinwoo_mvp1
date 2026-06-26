"""Async SQLite helper for the AI SOC orchestrator."""

import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator

import aiosqlite

DB_PATH: str = os.environ.get("SOC_DB_PATH", "/data/soc.db")

_SCHEMA_SQL = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS assets (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    ip_address  TEXT NOT NULL,
    asset_type  TEXT NOT NULL,
    section_id  TEXT NOT NULL,
    enabled     INTEGER DEFAULT 1,
    created_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sections (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    description TEXT
);

CREATE TABLE IF NOT EXISTS ssh_credentials (
    asset_id    TEXT PRIMARY KEY REFERENCES assets(id),
    username    TEXT NOT NULL,
    auth_type   TEXT NOT NULL,
    secret      TEXT NOT NULL,
    port        INTEGER DEFAULT 22,
    updated_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS notes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id    TEXT NOT NULL,
    section_id  TEXT NOT NULL,
    content     TEXT NOT NULL,
    severity    TEXT DEFAULT 'info',
    tags        TEXT,
    created_at  TEXT DEFAULT (datetime('now')),
    job_id      TEXT
);

CREATE TABLE IF NOT EXISTS summaries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    level       INTEGER NOT NULL,
    scope_id    TEXT NOT NULL,
    content     TEXT NOT NULL,
    created_at  TEXT DEFAULT (datetime('now')),
    job_id      TEXT
);

CREATE TABLE IF NOT EXISTS preserved_prompts (
    scope_id    TEXT PRIMARY KEY,
    level       INTEGER NOT NULL,
    content     TEXT NOT NULL DEFAULT '',
    updated_at  TEXT DEFAULT (datetime('now')),
    updated_by  TEXT
);

CREATE TABLE IF NOT EXISTS agent_sessions (
    agent_id    TEXT PRIMARY KEY,
    level       INTEGER NOT NULL,
    scope_id    TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    model       TEXT NOT NULL,
    created_at  TEXT DEFAULT (datetime('now')),
    last_used   TEXT
);

CREATE TABLE IF NOT EXISTS job_queue (
    id          TEXT PRIMARY KEY,
    agent_id    TEXT NOT NULL,
    job_type    TEXT NOT NULL,
    priority    INTEGER DEFAULT 3,
    status      TEXT DEFAULT 'PENDING',
    payload     TEXT,
    created_at  TEXT DEFAULT (datetime('now')),
    started_at  TEXT,
    completed_at TEXT,
    error       TEXT,
    agent_response TEXT
);

CREATE TABLE IF NOT EXISTS hitl_messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    target_agent_id TEXT NOT NULL,
    message         TEXT NOT NULL,
    operator_id     TEXT,
    priority        TEXT DEFAULT 'high',
    job_id          TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    processed       INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS permission_requests (
    id              TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL,
    agent_id        TEXT NOT NULL,
    tool_type       TEXT NOT NULL,
    patterns        TEXT NOT NULL,
    category        TEXT NOT NULL,
    status          TEXT DEFAULT 'PENDING',
    operator_id     TEXT,
    rejection_reason TEXT,
    agent_reasoning TEXT,
    created_at      TEXT DEFAULT (datetime('now')),
    resolved_at     TEXT
);

CREATE TABLE IF NOT EXISTS action_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_id    TEXT,
    agent_id    TEXT,
    action_type TEXT NOT NULL,
    details     TEXT,
    job_id      TEXT,
    created_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS system_settings (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS summary_requests (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    level        INTEGER NOT NULL,
    scope_id     TEXT NOT NULL,
    requested_at TEXT DEFAULT (datetime('now')),
    processed    INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_notes_asset     ON notes(asset_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_notes_section   ON notes(section_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_summaries_scope ON summaries(level, scope_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_status     ON job_queue(status, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_agent      ON job_queue(agent_id, status);
CREATE INDEX IF NOT EXISTS idx_perm_status     ON permission_requests(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_perm_session    ON permission_requests(session_id);
"""

_SEED_SQL = """
INSERT OR IGNORE INTO system_settings (key, value)
VALUES ('auto_approve_write_tools', 'false');
"""


async def init_db(db_path: str | None = None) -> None:
    """Initialize the database schema and seed default data."""
    path = db_path or DB_PATH
    async with aiosqlite.connect(path) as db:
        await db.executescript(_SCHEMA_SQL)
        await db.executescript(_SEED_SQL)
        # Migrations for columns added after initial schema
        for migration in [
            "ALTER TABLE permission_requests ADD COLUMN agent_reasoning TEXT",
            "ALTER TABLE permission_requests ADD COLUMN command_preview TEXT",
        ]:
            try:
                await db.execute(migration)
            except Exception:
                pass  # Column already exists
        await db.commit()


@asynccontextmanager
async def get_db() -> AsyncGenerator[aiosqlite.Connection, None]:
    """Async context manager that yields an aiosqlite connection."""
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    try:
        await db.execute("PRAGMA journal_mode=WAL")
        yield db
    finally:
        await db.close()
