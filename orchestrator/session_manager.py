"""Session manager for OpenCode agent sessions."""

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Optional

import httpx
import aiosqlite

logger = logging.getLogger(__name__)

LEVEL_MODELS = {
    1: "local-l1",
    2: "local-l2",
    3: "openai-l3",
    4: "local-l1",   # summarization
}

_OC_USER = os.environ.get("OPENCODE_SERVER_USERNAME", "")
_OC_PASS = os.environ.get("OPENCODE_SERVER_PASSWORD", "")


class SessionManager:
    """Manages OpenCode agent sessions for all SOC agents."""

    def __init__(self, opencode_url: str, client: httpx.AsyncClient):
        self.opencode_url = opencode_url.rstrip("/")
        self.client = client
        self._auth = (_OC_USER, _OC_PASS) if _OC_USER else None

    async def wait_for_opencode(self, retries: int = 20, delay: float = 3.0) -> bool:
        """Wait for OpenCode to be ready before creating sessions."""
        for attempt in range(retries):
            try:
                resp = await self.client.get(
                    f"{self.opencode_url}/session",
                    auth=self._auth,
                    timeout=5.0,
                )
                if resp.status_code in (200, 401):
                    logger.info(f"OpenCode ready after {attempt + 1} attempts")
                    return True
            except Exception:
                pass
            if attempt < retries - 1:
                logger.info(f"OpenCode not ready yet (attempt {attempt + 1}/{retries}), retrying in {delay}s...")
                await asyncio.sleep(delay)
        logger.warning("OpenCode did not become ready in time, proceeding anyway")
        return False

    async def ensure_all_sessions(self, db: aiosqlite.Connection) -> None:
        # Wait for OpenCode to be ready
        await self.wait_for_opencode()

        # Verify existing sessions are still valid in OpenCode
        # (sessions are lost on OpenCode restart)
        async with db.execute("SELECT agent_id, session_id FROM agent_sessions") as cur:
            rows = await cur.fetchall()

        stale = []
        for row in rows:
            try:
                resp = await self.client.get(
                    f"{self.opencode_url}/session/{row['session_id']}",
                    auth=self._auth, timeout=5.0,
                )
                if resp.status_code == 404:
                    stale.append(row["agent_id"])
            except Exception:
                pass

        if stale:
            logger.info(f"Removing {len(stale)} stale sessions: {stale}")
            for agent_id in stale:
                await db.execute("DELETE FROM agent_sessions WHERE agent_id = ?", (agent_id,))
            await db.commit()

        async with db.execute("SELECT agent_id FROM agent_sessions") as cur:
            rows = await cur.fetchall()
        existing = {row["agent_id"] for row in rows}

        async with db.execute("SELECT id, section_id FROM assets WHERE enabled = 1") as cur:
            assets = await cur.fetchall()
        async with db.execute("SELECT id FROM sections") as cur:
            sections = await cur.fetchall()

        for asset in assets:
            agent_id = f"l1-{asset['id']}"
            if agent_id not in existing:
                await self._create_session(db, agent_id, level=1, scope_id=asset["id"])

        for section in sections:
            agent_id = f"l2-{section['id']}"
            if agent_id not in existing:
                await self._create_session(db, agent_id, level=2, scope_id=section["id"])

        if "l3-global" not in existing:
            await self._create_session(db, "l3-global", level=3, scope_id="global")

        if "summarization" not in existing:
            await self._create_session(db, "summarization", level=4, scope_id="global")

        # (permission-reviewer is now a stateless agent — no session needed)

        await db.commit()

    async def _create_session(
        self,
        db: aiosqlite.Connection,
        agent_id: str,
        level: int,
        scope_id: str,
    ) -> Optional[str]:
        model = LEVEL_MODELS.get(level, "local-l1")
        try:
            resp = await self.client.post(
                f"{self.opencode_url}/session",
                json={"title": agent_id},
                auth=self._auth,
                timeout=10.0,
            )
            resp.raise_for_status()
            data = resp.json()
            session_id = data.get("id") or data.get("session_id") or data.get("sessionId", agent_id)
        except Exception as exc:
            logger.warning(f"Could not create OpenCode session for {agent_id}: {exc}. Using agent_id as session_id.")
            session_id = agent_id

        now = datetime.now(timezone.utc).isoformat()
        await db.execute(
            """INSERT OR REPLACE INTO agent_sessions
               (agent_id, level, scope_id, session_id, model, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (agent_id, level, scope_id, session_id, model, now),
        )
        logger.info(f"Created session for agent {agent_id} → session_id={session_id}")
        return session_id

    async def _recreate_session(self, db: aiosqlite.Connection, agent_id: str) -> str:
        """Force-recreate an OpenCode session (called when existing session returns 404)."""
        async with db.execute(
            "SELECT level, scope_id FROM agent_sessions WHERE agent_id = ?", (agent_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise ValueError(f"Agent {agent_id} not found in agent_sessions")

        logger.info(f"Recreating OpenCode session for {agent_id} (stale session detected)")
        new_session_id = await self._create_session(db, agent_id, row["level"], row["scope_id"])
        await db.commit()
        return new_session_id

    async def get_session_id(self, db: aiosqlite.Connection, agent_id: str) -> str:
        async with db.execute(
            "SELECT session_id FROM agent_sessions WHERE agent_id = ?", (agent_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise ValueError(f"No session found for agent_id={agent_id}")
        return row["session_id"]

    async def dispatch_message(
        self, db: aiosqlite.Connection, agent_id: str, prompt: str
    ) -> dict:
        session_id = await self.get_session_id(db, agent_id)
        now = datetime.now(timezone.utc).isoformat()

        try:
            resp = await self.client.post(
                f"{self.opencode_url}/session/{session_id}/message",
                json={"parts": [{"type": "text", "text": prompt}]},
                auth=self._auth,
                timeout=300.0,
            )

            # Session expired after OpenCode restart — recreate and retry once
            if resp.status_code == 404:
                logger.warning(f"Session {session_id} not found for {agent_id}, recreating...")
                session_id = await self._recreate_session(db, agent_id)
                resp = await self.client.post(
                    f"{self.opencode_url}/session/{session_id}/message",
                    json={"parts": [{"type": "text", "text": prompt}]},
                    auth=self._auth,
                    timeout=300.0,
                )

            resp.raise_for_status()
            result = resp.json()
        except httpx.HTTPStatusError as exc:
            logger.error(f"HTTP error dispatching to {agent_id}: {exc}")
            raise
        except Exception as exc:
            logger.error(f"Error dispatching to {agent_id}: {exc}")
            raise

        await db.execute(
            "UPDATE agent_sessions SET last_used = ? WHERE agent_id = ?",
            (now, agent_id),
        )
        await db.commit()

        return result

    async def get_pending_permissions(self) -> list[dict]:
        """Poll OpenCode for pending permission requests across all sessions."""
        try:
            resp = await self.client.get(
                f"{self.opencode_url}/permission",
                auth=self._auth,
                timeout=5.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list):
                    return data
        except Exception as exc:
            logger.debug(f"Permission poll error: {exc}")
        return []

    async def get_agent_last_reasoning(self, session_id: str) -> str:
        """
        Fetch the most recent text message the agent wrote before a tool call.
        This is the 'stated reason' the agent was instructed to write in its system prompt.
        Queries the OpenCode internal DB via the db CLI.
        """
        import asyncio as _asyncio
        import json as _json

        # Brief wait so reasoning parts have time to be committed to DB
        await _asyncio.sleep(0.8)

        try:
            proc = await _asyncio.create_subprocess_exec(
                "docker", "exec", "ai-soc-opencode-1",
                "opencode", "db",
                f"SELECT SUBSTR(p.data, 1, 500) as data FROM part p "
                f"WHERE p.session_id='{session_id}' "
                f"ORDER BY p.time_created DESC LIMIT 30",
                "--format", "json",
                stdout=_asyncio.subprocess.PIPE,
                stderr=_asyncio.subprocess.PIPE,
            )
            stdout, _ = await _asyncio.wait_for(proc.communicate(), timeout=5.0)
            rows = _json.loads(stdout.decode())
            for row in rows:
                try:
                    d = _json.loads(row.get("data", "{}"))
                    ptype = d.get("type", "")
                    # Prefer explicit text; fall back to reasoning (Qwen3 thinking)
                    if ptype in ("text", "reasoning"):
                        text = d.get("text", "").strip()
                        # Skip empty, system prompts, or step-start markers
                        if (text and len(text) > 20
                                and not text.startswith("[SYSTEM CONTEXT]")
                                and not text.startswith("[TASK]")):
                            return text[:400]
                except Exception:
                    continue
        except Exception:
            pass
        return ""

    async def respond_to_opencode_permission(
        self, session_id: str, perm_id: str, response: str, message: str = ""
    ) -> bool:
        """Send permission response to OpenCode."""
        payload: dict = {"response": response}
        if message:
            payload["message"] = message

        # Try both endpoint variants
        for url in [
            f"{self.opencode_url}/session/{session_id}/permissions/{perm_id}",
            f"{self.opencode_url}/permission/{perm_id}",
        ]:
            try:
                resp = await self.client.post(
                    url, json=payload, auth=self._auth, timeout=10.0
                )
                if resp.status_code in (200, 204):
                    return True
                if resp.status_code == 404:
                    continue
            except Exception:
                continue
        logger.warning(f"Could not respond to permission {perm_id} via any endpoint")
        return False
