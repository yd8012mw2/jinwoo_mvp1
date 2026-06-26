"""SOC MCP Server - stdio transport MCP server for SOC database operations."""

import asyncio
import os
import stat
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

import aiosqlite
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

# ── Configuration ──────────────────────────────────────────────────────────────
DB_PATH = os.environ.get("SOC_DB_PATH", "/data/soc.db")
ENCRYPTION_KEY_RAW = os.environ.get("SOC_DB_ENCRYPTION_KEY", "change-me-32-bytes-minimum-secret")

# Derive a 32-byte key from the raw string
import hashlib
ENCRYPTION_KEY = hashlib.sha256(ENCRYPTION_KEY_RAW.encode()).digest()

# ── Encryption helpers ─────────────────────────────────────────────────────────

def _encrypt(plaintext: str) -> str:
    """Encrypt plaintext using AES-256-GCM, return hex-encoded nonce+ciphertext."""
    aesgcm = AESGCM(ENCRYPTION_KEY)
    nonce = os.urandom(12)
    ct = aesgcm.encrypt(nonce, plaintext.encode(), None)
    return (nonce + ct).hex()


def _decrypt(hex_blob: str) -> str:
    """Decrypt hex-encoded nonce+ciphertext using AES-256-GCM."""
    data = bytes.fromhex(hex_blob)
    nonce, ct = data[:12], data[12:]
    aesgcm = AESGCM(ENCRYPTION_KEY)
    return aesgcm.decrypt(nonce, ct, None).decode()


# ── DB helpers ─────────────────────────────────────────────────────────────────

async def _get_db() -> aiosqlite.Connection:
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    return db


# ── MCP Server setup ───────────────────────────────────────────────────────────

server = Server("soc-mcp")


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="soc_write_note",
            description="Write a note to the SOC notes table for a given asset.",
            inputSchema={
                "type": "object",
                "properties": {
                    "asset_id":   {"type": "string", "description": "Asset ID to associate note with"},
                    "section_id": {"type": "string", "description": "Section ID to associate note with"},
                    "content":    {"type": "string", "description": "Note content"},
                    "severity":   {"type": "string", "enum": ["info", "low", "medium", "high", "critical"], "default": "info"},
                    "tags":       {"type": "string", "description": "Comma-separated tags", "default": None},
                    "job_id":     {"type": "string", "description": "Job ID that generated this note", "default": None},
                },
                "required": ["asset_id", "section_id", "content"],
            },
        ),
        Tool(
            name="soc_read_notes",
            description="Read notes from the SOC database with optional filters.",
            inputSchema={
                "type": "object",
                "properties": {
                    "asset_id":   {"type": "string", "description": "Filter by asset ID"},
                    "section_id": {"type": "string", "description": "Filter by section ID"},
                    "limit":      {"type": "integer", "default": 50},
                    "since":      {"type": "string", "description": "ISO datetime to filter notes created after"},
                },
            },
        ),
        Tool(
            name="soc_read_summary",
            description="Read the latest summary for a given level and scope.",
            inputSchema={
                "type": "object",
                "properties": {
                    "level":    {"type": "integer", "description": "Summary level (1, 2, or 3)"},
                    "scope_id": {"type": "string", "description": "Scope ID (asset_id, section_id, or 'global')"},
                },
                "required": ["level", "scope_id"],
            },
        ),
        Tool(
            name="soc_write_summary",
            description="Write or update a summary for a given level and scope. Content is truncated to 4000 chars.",
            inputSchema={
                "type": "object",
                "properties": {
                    "level":    {"type": "integer"},
                    "scope_id": {"type": "string"},
                    "content":  {"type": "string"},
                    "job_id":   {"type": "string", "default": None},
                },
                "required": ["level", "scope_id", "content"],
            },
        ),
        Tool(
            name="soc_request_summary_update",
            description="Request a summary update for a given level and section.",
            inputSchema={
                "type": "object",
                "properties": {
                    "level":      {"type": "integer"},
                    "section_id": {"type": "string"},
                },
                "required": ["level", "section_id"],
            },
        ),
        Tool(
            name="soc_get_ssh_credential",
            description="Decrypt and return SSH credential as a temporary key file path.",
            inputSchema={
                "type": "object",
                "properties": {
                    "asset_id": {"type": "string"},
                },
                "required": ["asset_id"],
            },
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[TextContent]:
    if name == "soc_write_note":
        return await _soc_write_note(**arguments)
    elif name == "soc_read_notes":
        return await _soc_read_notes(**arguments)
    elif name == "soc_read_summary":
        return await _soc_read_summary(**arguments)
    elif name == "soc_write_summary":
        return await _soc_write_summary(**arguments)
    elif name == "soc_request_summary_update":
        return await _soc_request_summary_update(**arguments)
    elif name == "soc_get_ssh_credential":
        return await _soc_get_ssh_credential(**arguments)
    else:
        return [TextContent(type="text", text=f"Unknown tool: {name}")]


# ── Tool implementations ───────────────────────────────────────────────────────

async def _soc_write_note(
    asset_id: str,
    section_id: str,
    content: str,
    severity: str = "info",
    tags: Optional[str] = None,
    job_id: Optional[str] = None,
) -> list[TextContent]:
    db = await _get_db()
    try:
        cursor = await db.execute(
            """INSERT INTO notes (asset_id, section_id, content, severity, tags, job_id)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (asset_id, section_id, content, severity, tags, job_id),
        )
        await db.commit()
        note_id = cursor.lastrowid
        return [TextContent(type="text", text=f"Note written successfully. note_id={note_id}")]
    finally:
        await db.close()


async def _soc_read_notes(
    asset_id: Optional[str] = None,
    section_id: Optional[str] = None,
    limit: int = 50,
    since: Optional[str] = None,
) -> list[TextContent]:
    db = await _get_db()
    try:
        conditions = []
        params: list[Any] = []
        if asset_id:
            conditions.append("asset_id = ?")
            params.append(asset_id)
        if section_id:
            conditions.append("section_id = ?")
            params.append(section_id)
        if since:
            conditions.append("created_at > ?")
            params.append(since)

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        params.append(limit)

        async with db.execute(
            f"SELECT * FROM notes {where} ORDER BY created_at DESC LIMIT ?", params
        ) as cur:
            rows = await cur.fetchall()

        notes = [dict(row) for row in rows]
        import json
        return [TextContent(type="text", text=json.dumps(notes, indent=2))]
    finally:
        await db.close()


async def _soc_read_summary(level: int, scope_id: str) -> list[TextContent]:
    db = await _get_db()
    try:
        async with db.execute(
            """SELECT * FROM summaries WHERE level = ? AND scope_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (level, scope_id),
        ) as cur:
            row = await cur.fetchone()

        if row is None:
            return [TextContent(type="text", text="No summary found.")]

        import json
        return [TextContent(type="text", text=json.dumps(dict(row), indent=2))]
    finally:
        await db.close()


async def _soc_write_summary(
    level: int,
    scope_id: str,
    content: str,
    job_id: Optional[str] = None,
) -> list[TextContent]:
    truncated = False
    if len(content) > 4000:
        content = content[:4000]
        truncated = True

    db = await _get_db()
    try:
        await db.execute(
            """INSERT INTO summaries (level, scope_id, content, job_id)
               VALUES (?, ?, ?, ?)""",
            (level, scope_id, content, job_id),
        )
        await db.commit()
        msg = "Summary written successfully."
        if truncated:
            msg += " WARNING: content was truncated to 4000 characters."
        return [TextContent(type="text", text=msg)]
    finally:
        await db.close()


async def _soc_request_summary_update(level: int, section_id: str) -> list[TextContent]:
    db = await _get_db()
    try:
        await db.execute(
            """INSERT INTO summary_requests (level, scope_id) VALUES (?, ?)""",
            (level, section_id),
        )
        await db.commit()
        return [TextContent(type="text", text=f"Summary update requested for level={level} scope={section_id}")]
    finally:
        await db.close()


async def _soc_get_ssh_credential(asset_id: str) -> list[TextContent]:
    db = await _get_db()
    try:
        async with db.execute(
            "SELECT * FROM ssh_credentials WHERE asset_id = ?", (asset_id,)
        ) as cur:
            row = await cur.fetchone()

        if row is None:
            return [TextContent(type="text", text=f"No SSH credential found for asset_id={asset_id}")]

        cred = dict(row)
        key_path = f"/tmp/soc-key-{asset_id}"

        if cred["auth_type"] == "key":
            # Decrypt the stored key
            decrypted_secret = _decrypt(cred["secret"])
            with open(key_path, "w") as f:
                f.write(decrypted_secret)
            os.chmod(key_path, stat.S_IRUSR | stat.S_IWUSR)

            # Schedule deletion after 60 seconds
            def _delete_key():
                time.sleep(60)
                try:
                    os.remove(key_path)
                except FileNotFoundError:
                    pass

            t = threading.Thread(target=_delete_key, daemon=True)
            t.start()

            result = {
                "asset_id": asset_id,
                "username": cred["username"],
                "auth_type": "key",
                "key_path": key_path,
                "port": cred["port"],
                "note": "Key file will be deleted after 60 seconds.",
            }
        else:
            # Password auth - return decrypted password directly
            decrypted_secret = _decrypt(cred["secret"])
            result = {
                "asset_id": asset_id,
                "username": cred["username"],
                "auth_type": "password",
                "password": decrypted_secret,
                "port": cred["port"],
            }

        import json
        return [TextContent(type="text", text=json.dumps(result, indent=2))]
    finally:
        await db.close()


# ── Entry point ────────────────────────────────────────────────────────────────

async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


if __name__ == "__main__":
    asyncio.run(main())
