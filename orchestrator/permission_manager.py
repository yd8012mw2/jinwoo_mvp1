"""Permission manager — polls OpenCode for pending permissions and handles HITL routing."""

import asyncio
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Callable, Any

import httpx
import aiosqlite

from db import get_db

logger = logging.getLogger(__name__)

READ_TOOLS = frozenset({"read", "glob", "grep", "list"})
AUTO_ALLOW_PERMISSIONS = frozenset({"read", "glob", "grep", "list", "external_directory"})

_LLM_ENDPOINT = os.environ.get("LOCAL_LLM_ENDPOINT", "http://100.119.136.97:8083/v1")
_LLM_MODEL = os.environ.get("LOCAL_LLM_MODEL_L1", "nvidia/Qwen3.6-35B-A3B-NVFP4")
_LLM_API_KEY = os.environ.get("LOCAL_LLM_API_KEY", "not-required")

_REVIEWER_SYSTEM = (
    "You are a SOC Permission Reviewer. Analyze tool call requests from AI security agents "
    "and give a ONE-sentence verdict for the human operator.\n"
    "Format: '[Action] on [target] — [SAFE / RISKY / CRITICAL].'\n"
    "Example: 'Read running processes on linux-server-01 via SSH — SAFE.'\n"
    "Be specific about the target host and action. Reply with only the sentence."
)


class PermissionReviewerAgent:
    """
    Stateless LLM agent that reviews each tool-call permission independently.
    Uses direct API calls (no session accumulation) so every review is fresh context.
    """

    def __init__(self) -> None:
        self._client = httpx.AsyncClient(timeout=20.0)

    async def review(
        self,
        tool_type: str,
        command: str,
        agent_id: str,
        agent_reasoning: str,
    ) -> str:
        user_msg = (
            f"Agent: {agent_id}\n"
            f"Tool: {tool_type}\n"
            f"Command: {command[:300]}\n"
            f"Agent's reason: {agent_reasoning[:200] if agent_reasoning else 'not stated'}"
        )
        try:
            resp = await self._client.post(
                f"{_LLM_ENDPOINT}/chat/completions",
                headers={"Authorization": f"Bearer {_LLM_API_KEY}"},
                json={
                    "model": _LLM_MODEL,
                    "messages": [
                        {"role": "system", "content": _REVIEWER_SYSTEM},
                        {"role": "user",   "content": user_msg},
                    ],
                    "max_tokens": 60,
                    "temperature": 0,
                    "chat_template_kwargs": {"enable_thinking": False},
                },
            )
            if resp.status_code == 200:
                content = (
                    resp.json()["choices"][0]["message"].get("content") or ""
                ).strip().strip('"\'')
                if content and len(content) > 8:
                    return content[:200]
        except Exception as exc:
            logger.debug(f"PermissionReviewerAgent: {exc}")

        # Fallback: readable truncation of command
        short = command.split("'")[-2] if "'" in command else command
        return f"{tool_type}: {short[:80]}..."

    async def close(self) -> None:
        await self._client.aclose()


class PermissionManager:
    """
    Polls OpenCode for pending permission requests and routes them:
    - READ tools → auto-approve immediately
    - WRITE/EXEC tools → check auto_approve_write_tools setting
    """

    def __init__(self, session_manager, broadcast: Callable[[str, Any], None]):
        self.session_manager = session_manager
        self.broadcast = broadcast
        self._running = False
        self._seen_perms: set[str] = set()
        self._reviewer = PermissionReviewerAgent()

    async def start(self) -> None:
        self._running = True
        asyncio.create_task(self._poll_loop())
        logger.info("PermissionManager started polling loop")

    async def stop(self) -> None:
        self._running = False
        await self._reviewer.close()

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                await self._check_permissions()
                await self._sweep_if_auto_approve()
            except Exception as exc:
                logger.debug(f"Permission poll error: {exc}")
            await asyncio.sleep(2)

    async def _check_permissions(self) -> None:
        pending = await self.session_manager.get_pending_permissions()
        for perm in pending:
            perm_id = perm.get("id", "")
            if not perm_id or perm_id in self._seen_perms:
                continue
            self._seen_perms.add(perm_id)
            task = asyncio.create_task(self._handle_permission(perm))
            task.add_done_callback(
                lambda t: logger.error(f"Permission handler error: {t.exception()}")
                if not t.cancelled() and t.exception() else None
            )

        if len(self._seen_perms) > 10000:
            self._seen_perms.clear()

    async def _sweep_if_auto_approve(self) -> None:
        """
        When auto_approve_write_tools is ON, retroactively approve any PENDING
        permissions that were queued before the toggle was flipped.
        This handles the case where permissions were already in our DB (or in
        _seen_perms) when the operator enabled auto-approve.
        """
        async with get_db() as db:
            async with db.execute(
                "SELECT value FROM system_settings WHERE key = 'auto_approve_write_tools'"
            ) as cur:
                row = await cur.fetchone()
            if not (row and row["value"].lower() == "true"):
                return

            # Find any PENDING permissions still waiting in DB
            async with db.execute(
                "SELECT id, session_id, agent_id, tool_type, patterns FROM permission_requests WHERE status = 'PENDING'"
            ) as cur:
                pending_rows = await cur.fetchall()

        for row in pending_rows:
            perm_id = row["id"]
            ok = await self.session_manager.respond_to_opencode_permission(
                row["session_id"], perm_id, "once"
            )
            now = datetime.now(timezone.utc).isoformat()
            async with get_db() as db:
                await db.execute(
                    "UPDATE permission_requests SET status='AUTO_APPROVED', operator_id='system', resolved_at=? WHERE id=?",
                    (now, perm_id),
                )
                await db.execute(
                    "INSERT INTO action_audit (agent_id, action_type, details, created_at) VALUES (?, 'permission_resolved', ?, ?)",
                    (row["agent_id"], f"perm={perm_id} status=AUTO_APPROVED tool={row['tool_type']} reason=Toggle enabled while pending", now),
                )
                await db.commit()
            self.broadcast("permission.resolved", {
                "id": perm_id,
                "agent_id": row["agent_id"],
                "status": "AUTO_APPROVED",
                "resolved_at": now,
            })
            self._seen_perms.discard(perm_id)

        if pending_rows:
            logger.info(f"Auto-approve sweep: resolved {len(pending_rows)} previously-PENDING permission(s)")

    async def _handle_permission(self, perm: dict) -> None:
        perm_id = perm.get("id", str(uuid.uuid4()))
        session_id = perm.get("sessionID", "")
        permission_type = perm.get("permission", "unknown")
        patterns = perm.get("patterns", [])
        metadata = perm.get("metadata", {})

        agent_id = await self._resolve_agent_id(session_id)
        patterns_str = ", ".join(patterns) if isinstance(patterns, list) else str(patterns)

        # Auto-approve read-class permissions unconditionally
        if permission_type in AUTO_ALLOW_PERMISSIONS:
            ok = await self.session_manager.respond_to_opencode_permission(
                session_id, perm_id, "always"
            )
            if ok:
                logger.info(f"Auto-approved {permission_type} for {agent_id}")
                await self._record_permission(
                    perm_id, session_id, agent_id, permission_type, patterns_str,
                    "READ", "AUTO_APPROVED", "Auto-approved: read-only tool"
                )
            return

        # Check auto_approve_write_tools toggle
        async with get_db() as db:
            async with db.execute(
                "SELECT value FROM system_settings WHERE key = 'auto_approve_write_tools'"
            ) as cur:
                row = await cur.fetchone()
        auto_approve = row and row["value"].lower() == "true"

        if auto_approve:
            ok = await self.session_manager.respond_to_opencode_permission(
                session_id, perm_id, "once"
            )
            if ok:
                logger.info(f"Auto-approved (toggle) {permission_type} for {agent_id}")
                await self._record_permission(
                    perm_id, session_id, agent_id, permission_type, patterns_str,
                    "WRITE_EXEC", "AUTO_APPROVED", "Auto-approved: auto_approve_write_tools=true"
                )
            return

        # Fetch agent's stated reasoning (text written before the tool call)
        agent_reasoning = await self.session_manager.get_agent_last_reasoning(session_id)

        # PermissionReviewerAgent: stateless, independent call per permission
        command_preview = metadata.get("command", patterns_str)[:300]
        summary = await self._reviewer.review(
            permission_type, command_preview, agent_id, agent_reasoning
        )

        now = datetime.now(timezone.utc).isoformat()
        async with get_db() as db:
            await db.execute(
                """INSERT OR IGNORE INTO permission_requests
                   (id, session_id, agent_id, tool_type, patterns, category, status,
                    agent_reasoning, command_preview, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?)""",
                (perm_id, session_id, agent_id, permission_type,
                 patterns_str, "WRITE_EXEC", agent_reasoning, summary, now),
            )
            await db.commit()

        self.broadcast("permission.new", {
            "id": perm_id,
            "session_id": session_id,
            "agent_id": agent_id,
            "tool_type": permission_type,
            "patterns": patterns_str,
            "command_preview": command_preview,
            "summary": summary,
            "agent_reasoning": agent_reasoning,
            "category": "WRITE_EXEC",
            "created_at": now,
        })
        logger.info(f"Queued WRITE_EXEC permission {perm_id} ({agent_id}: {permission_type}) — {summary[:80]}")

    async def _record_permission(
        self,
        perm_id: str,
        session_id: str,
        agent_id: str,
        tool_type: str,
        patterns: str,
        category: str,
        status: str,
        reason: str,
    ) -> None:
        """Record a permission outcome in both permission_requests and action_audit."""
        now = datetime.now(timezone.utc).isoformat()
        async with get_db() as db:
            await db.execute(
                """INSERT OR IGNORE INTO permission_requests
                   (id, session_id, agent_id, tool_type, patterns, category,
                    status, operator_id, created_at, resolved_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'system', ?, ?)""",
                (perm_id, session_id, agent_id, tool_type, patterns,
                 category, status, now, now),
            )
            await db.execute(
                """INSERT INTO action_audit (agent_id, action_type, details, created_at)
                   VALUES (?, 'permission_resolved', ?, ?)""",
                (agent_id, f"perm={perm_id} status={status} tool={tool_type} reason={reason}", now),
            )
            await db.commit()

    async def _resolve_agent_id(self, session_id: str) -> str:
        try:
            async with get_db() as db:
                async with db.execute(
                    "SELECT agent_id FROM agent_sessions WHERE session_id = ?", (session_id,)
                ) as cur:
                    row = await cur.fetchone()
            return row["agent_id"] if row else session_id
        except Exception:
            return session_id

    async def respond_to_permission(
        self,
        db: aiosqlite.Connection,
        perm_id: str,
        response: str,
        operator_id: str,
        rejection_reason: str | None = None,
    ) -> dict:
        async with db.execute(
            "SELECT * FROM permission_requests WHERE id = ? AND status = 'PENDING'", (perm_id,)
        ) as cur:
            row = await cur.fetchone()

        if row is None:
            raise ValueError(f"No pending permission request: {perm_id}")

        perm = dict(row)
        now = datetime.now(timezone.utc).isoformat()

        if response == "approve":
            await self.session_manager.respond_to_opencode_permission(
                perm["session_id"], perm_id, "once"
            )
            new_status = "APPROVED"
        else:
            await self.session_manager.respond_to_opencode_permission(
                perm["session_id"], perm_id, "reject",
                message=rejection_reason or "Rejected by operator."
            )
            new_status = "REJECTED"

        await db.execute(
            """UPDATE permission_requests
               SET status = ?, operator_id = ?, rejection_reason = ?, resolved_at = ?
               WHERE id = ?""",
            (new_status, operator_id, rejection_reason, now, perm_id),
        )
        await db.execute(
            """INSERT INTO action_audit (agent_id, action_type, details)
               VALUES (?, 'permission_resolved', ?)""",
            (perm["agent_id"], f"perm={perm_id} status={new_status} op={operator_id}"),
        )
        await db.commit()

        self.broadcast("permission.resolved", {
            "id": perm_id,
            "agent_id": perm["agent_id"],
            "status": new_status,
            "operator_id": operator_id,
            "resolved_at": now,
        })

        self._seen_perms.discard(perm_id)
        logger.info(f"Permission {perm_id} resolved as {new_status} by {operator_id}")
        return {"id": perm_id, "status": new_status, "resolved_at": now}
