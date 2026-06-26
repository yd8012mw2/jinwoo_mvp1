"""Worker pool for processing SOC job queue."""

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Callable, Any

import aiosqlite

from db import get_db
from session_manager import SessionManager
from prompt_builder import PromptBuilder
from output_parser import OutputParser
from summarization_agent import SummarizationAgent

logger = logging.getLogger(__name__)

SUMMARY_OVERFLOW_THRESHOLD = 4000
MAX_DISPATCH_DEPTH = 3   # L3→L2→L1 = depth 3; deeper = loop
MAX_PENDING_PER_AGENT = 3  # prevent callback floods


class WorkerPool:
    """Async worker pool that processes jobs from the job_queue table."""

    def __init__(
        self,
        max_workers: int = 10,
        session_manager: SessionManager | None = None,
        prompt_builder: PromptBuilder | None = None,
        output_parser: OutputParser | None = None,
        broadcast: Callable[[str, Any], None] | None = None,
    ):
        self.max_workers = max_workers
        self.session_manager = session_manager
        self.prompt_builder = prompt_builder
        self.output_parser = output_parser
        self.summarization_agent = SummarizationAgent()
        self.broadcast = broadcast or (lambda event, data: None)
        self._running = False
        self._tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        """Launch N concurrent worker coroutines."""
        self._running = True
        for i in range(self.max_workers):
            task = asyncio.create_task(self._worker(worker_id=i))
            self._tasks.append(task)
        logger.info(f"WorkerPool started with {self.max_workers} workers")

    async def stop(self) -> None:
        """Stop all workers gracefully."""
        self._running = False
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        logger.info("WorkerPool stopped")

    async def _worker(self, worker_id: int) -> None:
        """Individual worker coroutine that polls and processes jobs."""
        while self._running:
            try:
                await self._process_one_job(worker_id)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error(f"Worker {worker_id} unhandled error: {exc}", exc_info=True)
                await asyncio.sleep(5)

    async def _claim_job(self, db: aiosqlite.Connection) -> dict | None:
        """Claim the next available PENDING job (highest priority = lowest number)."""
        # Use a transaction to atomically claim a job
        async with db.execute(
            """SELECT * FROM job_queue
               WHERE status = 'PENDING'
               ORDER BY priority ASC, created_at ASC
               LIMIT 1"""
        ) as cur:
            row = await cur.fetchone()

        if row is None:
            return None

        job = dict(row)
        now = datetime.now(timezone.utc).isoformat()

        # Atomically mark as RUNNING (optimistic locking via status check)
        result = await db.execute(
            """UPDATE job_queue
               SET status = 'RUNNING', started_at = ?
               WHERE id = ? AND status = 'PENDING'""",
            (now, job["id"]),
        )
        await db.commit()

        if result.rowcount == 0:
            # Another worker claimed this job
            return None

        return job

    async def _process_one_job(self, worker_id: int) -> None:
        """Try to claim and execute one job."""
        async with get_db() as db:
            job = await self._claim_job(db)
            if job is None:
                await asyncio.sleep(1)
                return

        logger.info(f"Worker {worker_id} claimed job {job['id']} type={job['job_type']} agent={job['agent_id']}")

        try:
            response_text = await self._execute_job(job)
            async with get_db() as db:
                await self._finalize_job(db, job, "COMPLETED", response_text=response_text)
            # After a dispatch-triggered job completes, send result back up the chain
            await self._maybe_callback(job, response_text)
        except Exception as exc:
            logger.error(f"Job {job['id']} failed: {exc}", exc_info=True)
            async with get_db() as db:
                await self._finalize_job(db, job, "FAILED", error=str(exc))

    async def _execute_job(self, job: dict) -> str:
        """Execute a job and return the agent's response text."""
        job_type = job["job_type"]
        agent_id = job["agent_id"]
        payload = {}
        if job.get("payload"):
            try:
                payload = json.loads(job["payload"])
            except Exception:
                pass

        # Broadcast state changed to ACTIVE
        self.broadcast("agent.state_changed", {
            "agent_id": agent_id,
            "status": "RUNNING",
            "job_type": job_type,
            "job_id": job["id"],
        })

        async with get_db() as db:
            # Determine agent level and scope
            async with db.execute(
                "SELECT level, scope_id FROM agent_sessions WHERE agent_id = ?",
                (agent_id,),
            ) as cur:
                session_row = await cur.fetchone()

            if session_row is None:
                raise ValueError(f"No session for agent {agent_id}")

            level = session_row["level"]
            scope_id = session_row["scope_id"]

            # Build prompt based on job type and level
            if job_type == "operator_message":
                message = payload.get("message", "")
                prompt = await self._build_operator_message_prompt(db, level, scope_id, agent_id, message)
            elif job_type == "patrol" and level == 1:
                task = (
                    "Perform a security patrol of this asset. Connect via SSH and run each command separately:\n"
                    "1. ps aux\n"
                    "2. ss -tlnp\n"
                    "3. tail -30 /var/log/auth.log\n"
                    "4. If /var/log/apache2/access.log exists, run: awk '{print $9}' /var/log/apache2/access.log | sort | uniq -c | sort -rn | head -10\n"
                    "   Then run: awk 'index($0,\"../\")>0' /var/log/apache2/access.log | tail -10\n"
                    "5. df -h\n"
                    "Report the EXACT numbers from each command output. "
                    "If Apache access.log shows any 401 responses or '../' patterns, classify as HIGH severity."
                )
                prompt = await self.prompt_builder.build_l1_prompt(db, scope_id, task)
            elif job_type == "summarize" and level == 2:
                task = "Synthesize the latest L1 notes from all assets in your section. Update the section security posture summary."
                prompt = await self.prompt_builder.build_l2_prompt(db, scope_id, task)
            elif job_type == "summarize" and level == 3:
                task = "Review all section summaries. Update the global security posture assessment. Identify cross-section patterns and emerging threats."
                prompt = await self.prompt_builder.build_l3_prompt(db, task)
            elif job_type == "compact":
                # Summarization agent compact job
                result = await self.summarization_agent.compact_summary(
                    db, self.session_manager, self.prompt_builder, level, scope_id
                )
                if result:
                    self.broadcast("agent.summary_updated", {
                        "agent_id": agent_id,
                        "level": level,
                        "scope_id": scope_id,
                        "compacted": True,
                    })
                return result or ""
            else:
                # Generic patrol for L2/L3
                if level == 2:
                    task = payload.get("task", "Review section security status and update summary.")
                    prompt = await self.prompt_builder.build_l2_prompt(db, scope_id, task)
                elif level == 3:
                    task = payload.get("task", "Review global security posture and update summary.")
                    operator_messages = payload.get("operator_messages")
                    prompt = await self.prompt_builder.build_l3_prompt(db, task, operator_messages)
                else:
                    task = payload.get("task", "Perform security patrol.")
                    prompt = await self.prompt_builder.build_l1_prompt(db, scope_id, task)

            # Dispatch to agent
            result = await self.session_manager.dispatch_message(db, agent_id, prompt)

        # Extract response text
        response_text = self._extract_response_text(result)

        # Parse output and write to DB
        async with get_db() as db:
            await self._process_output(db, job, agent_id, response_text, level, scope_id)

            if job_type == "operator_message":
                message_preview = response_text[:500] if response_text else ""
                self.broadcast("agent.message", {
                    "agent_id": agent_id,
                    "job_id": job["id"],
                    "response": message_preview,
                    "operator_message": payload.get("message", ""),
                })

        return response_text

    def _extract_response_text(self, result: Any) -> str:
        """Extract text content from an OpenCode API response.

        OpenCode v1.x returns:
        {
            "info": { "modelID": "...", "tokens": {...}, "finish": "stop", ... },
            "parts": [
                {"type": "step-start", ...},
                {"type": "reasoning", "text": "<thinking>..."},
                {"type": "text", "text": "actual response"},
                {"type": "tool-input", "toolName": "bash", "input": {...}},
                {"type": "tool-output", "output": {...}},
                ...
            ]
        }
        """
        if isinstance(result, str):
            return result

        if not isinstance(result, dict):
            return str(result)

        parts = result.get("parts", [])
        if not parts:
            # Fallback for older response formats
            for key in ("content", "response", "message", "text", "output"):
                val = result.get(key)
                if val:
                    if isinstance(val, str):
                        return val
                    if isinstance(val, list) and val:
                        first = val[0]
                        if isinstance(first, dict):
                            return first.get("text", first.get("content", ""))
                        return str(first)
            return str(result)

        # Build structured response from parts
        sections: list[str] = []
        tool_calls: list[str] = []

        for part in parts:
            ptype = part.get("type", "")

            if ptype == "text":
                text = part.get("text", "").strip()
                if text:
                    sections.append(text)

            elif ptype == "tool-input":
                tool_name = part.get("toolName", "tool")
                inp = part.get("input", {})
                cmd = inp.get("command", inp.get("description", str(inp)))[:300]
                tool_calls.append(f"[{tool_name}] {cmd}")

            elif ptype == "tool-output":
                output = part.get("output", {})
                if isinstance(output, dict):
                    content = output.get("content", [])
                    if isinstance(content, list):
                        for item in content:
                            if isinstance(item, dict) and item.get("type") == "text":
                                text = item.get("text", "")[:500]
                                if text:
                                    tool_calls.append(f"  → {text.strip()}")
                    else:
                        tool_calls.append(f"  → {str(content)[:300]}")
                else:
                    tool_calls.append(f"  → {str(output)[:300]}")

        # Combine text sections and tool call summaries
        combined = "\n\n".join(sections)
        if tool_calls:
            combined += "\n\n## Tool Calls\n" + "\n".join(tool_calls)

        # Wrap in XML soc: tags if the agent wrote any notes inline
        return combined or str(result)

    async def _build_operator_message_prompt(
        self,
        db: aiosqlite.Connection,
        level: int,
        scope_id: str,
        agent_id: str,
        message: str,
    ) -> str:
        """Build a prompt that includes an operator message injection."""
        base_task = f"""An operator has sent you a direct message. Please respond to it.

## Operator Message
{message}

After responding to the operator's request, document any findings or actions taken using the standard XML tags.
"""
        if level == 1:
            return await self.prompt_builder.build_l1_prompt(db, scope_id, base_task)
        elif level == 2:
            return await self.prompt_builder.build_l2_prompt(db, scope_id, base_task)
        else:
            return await self.prompt_builder.build_l3_prompt(db, base_task)

    async def _process_output(
        self,
        db: aiosqlite.Connection,
        job: dict,
        agent_id: str,
        response_text: str,
        level: int,
        scope_id: str,
    ) -> None:
        """Parse agent output and write notes, summaries, audit records to DB."""
        # Parse the current job's payload (needed for return_chain propagation in dispatches)
        payload: dict = {}
        if job.get("payload"):
            try:
                payload = json.loads(job["payload"])
            except Exception:
                pass

        session_id = job.get("id", "")

        # Get actual session_id
        async with db.execute(
            "SELECT session_id FROM agent_sessions WHERE agent_id = ?", (agent_id,)
        ) as cur:
            row = await cur.fetchone()
        actual_session_id = row["session_id"] if row else session_id

        parsed = self.output_parser.parse(agent_id, actual_session_id, response_text)

        now = datetime.now(timezone.utc).isoformat()

        # Write notes
        for note in parsed["notes"]:
            note_section_id = note.get("section_id", "")
            if not note_section_id:
                # Try to look up section_id from asset
                async with db.execute(
                    "SELECT section_id FROM assets WHERE id = ?", (note["asset_id"],)
                ) as cur:
                    asset_row = await cur.fetchone()
                note_section_id = asset_row["section_id"] if asset_row else scope_id

            await db.execute(
                """INSERT INTO notes (asset_id, section_id, content, severity, tags, job_id)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    note["asset_id"],
                    note_section_id,
                    note["content"],
                    note["severity"],
                    note.get("tags"),
                    job["id"],
                ),
            )

            event_type = "agent.alert" if note["severity"] in ("high", "critical") else "agent.note_written"
            self.broadcast(event_type, {
                "agent_id": agent_id,
                "asset_id": note["asset_id"],
                "severity": note["severity"],
                "content": note["content"][:200],
                "job_id": job["id"],
            })

        # Write summary update requests to summary_requests table
        for req in parsed["summary_update_requests"]:
            await db.execute(
                "INSERT INTO summary_requests (level, scope_id) VALUES (?, ?)",
                (req["level"], req["section_id"]),
            )

        # Write action audit records
        for action in parsed["actions"]:
            await db.execute(
                """INSERT INTO action_audit (asset_id, agent_id, action_type, details, job_id)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    action.get("asset_id"),
                    agent_id,
                    action["action_type"],
                    action.get("details", ""),
                    job["id"],
                ),
            )

        # Process dispatch tags — L3→L2 or L2→L1 delegation
        # Rule: L3 may only dispatch to L2 agents; L2 may only dispatch to L1 agents.
        current_depth = payload.get("dispatch_depth", 0)

        for dispatch in parsed.get("dispatches", []):
            target = dispatch["target_agent_id"]
            task = dispatch["task"]

            # Validate target is one level below the sender
            valid = False
            if level == 3 and target.startswith("l2-"):
                valid = True
            elif level == 2 and target.startswith("l1-"):
                valid = True

            if not valid:
                logger.warning(
                    f"Invalid dispatch from L{level} {agent_id} → {target}: "
                    f"only L3→L2 or L2→L1 allowed. Skipped."
                )
                continue

            # Circuit breaker: stop infinite dispatch→callback chains
            if current_depth >= MAX_DISPATCH_DEPTH:
                logger.warning(
                    f"Dispatch depth {current_depth} >= {MAX_DISPATCH_DEPTH} from {agent_id} → {target}. "
                    f"Circuit breaker triggered. Skipped."
                )
                continue

            # Prevent flooding: don't queue if target already has too many pending jobs
            async with db.execute(
                "SELECT COUNT(*) as cnt FROM job_queue WHERE agent_id = ? AND status IN ('PENDING', 'RUNNING')",
                (target,),
            ) as cur:
                cnt_row = await cur.fetchone()
            if cnt_row and cnt_row["cnt"] >= MAX_PENDING_PER_AGENT:
                logger.warning(
                    f"Target {target} already has {cnt_row['cnt']} pending/running jobs. "
                    f"Dispatch from {agent_id} skipped to prevent flooding."
                )
                continue

            dispatch_job_id = str(uuid.uuid4())
            inherited_chain = payload.get("return_chain", [])
            return_chain = [agent_id] + inherited_chain
            payload_str = json.dumps({
                "message": task,
                "operator_id": f"dispatch:{agent_id}",
                "return_chain": return_chain,
                "dispatch_depth": current_depth + 1,
            })
            await db.execute(
                """INSERT INTO job_queue
                   (id, agent_id, job_type, priority, status, payload, created_at)
                   VALUES (?, ?, 'operator_message', 1, 'PENDING', ?, ?)""",
                (dispatch_job_id, target, payload_str, now),
            )
            logger.info(f"Dispatch: {agent_id}(L{level}) → {target} [depth={current_depth+1}, chain: {return_chain}]: {task[:80]}")
            self.broadcast("agent.state_changed", {
                "agent_id": target,
                "status": "PENDING",
                "job_type": "operator_message",
                "job_id": dispatch_job_id,
            })

        # Check if job_type warrants a summary update
        if job["job_type"] in ("summarize",):
            # Extract summary from response (everything outside tags)
            summary_content = self._extract_summary_content(response_text)
            if summary_content:
                await db.execute(
                    """INSERT INTO summaries (level, scope_id, content, job_id)
                       VALUES (?, ?, ?, ?)""",
                    (level, scope_id, summary_content[:4000], job["id"]),
                )
                self.broadcast("agent.summary_updated", {
                    "agent_id": agent_id,
                    "level": level,
                    "scope_id": scope_id,
                    "job_id": job["id"],
                })

                # If summary overflowed, create compact job
                if len(summary_content) > SUMMARY_OVERFLOW_THRESHOLD:
                    compact_job_id = str(uuid.uuid4())
                    await db.execute(
                        """INSERT INTO job_queue (id, agent_id, job_type, priority, status, created_at)
                           VALUES (?, 'summarization', 'compact', 1, 'PENDING', ?)""",
                        (compact_job_id, now),
                    )
                    logger.info(f"Summary overflow detected for {agent_id}, queued compact job {compact_job_id}")

        await db.commit()

    async def _maybe_callback(self, job: dict, response_text: str) -> None:
        """
        After a dispatch-triggered job completes, send a callback one level up the chain.

        The return_chain in the payload contains the full path back to the originator:
          [immediate_dispatcher, grandparent, ...]
          e.g. ["l2-linux-servers", "l3-global"]

        We send one callback to return_chain[0] (immediate dispatcher), and pass
        return_chain[1:] along so the next callback can continue the journey.

        Stops when return_chain is empty or the job was itself a callback (prevents loops).
        """
        payload: dict = {}
        if job.get("payload"):
            try:
                payload = json.loads(job["payload"])
            except Exception:
                pass

        operator_id = payload.get("operator_id", "")
        return_chain: list = payload.get("return_chain", [])

        # Only fire for dispatch-triggered jobs (not callbacks, not regular operator messages)
        if not operator_id.startswith("dispatch:"):
            return

        if not return_chain:
            return

        next_recipient = return_chain[0]
        remaining_chain = return_chain[1:]
        agent_id = job["agent_id"]
        original_task = payload.get("message", "")[:200]
        brief = response_text[:600] if response_text else "(no response)"

        callback_message = (
            f"[CALLBACK from {agent_id}]\n"
            f"Completed task: {original_task}\n\n"
            f"Result:\n{brief}\n\n"
            f"Please synthesize this result. If you received this as L3 and the original question "
            f"came from an operator, provide a clear final answer to that question. "
            f"If you are L2, summarize across assets and pass upward."
        )

        now = datetime.now(timezone.utc).isoformat()
        callback_payload = json.dumps({
            "message": callback_message,
            "operator_id": f"callback:{agent_id}",
            "return_chain": remaining_chain,   # pass remaining chain upward
        })
        callback_job_id = str(uuid.uuid4())

        async with get_db() as db:
            await db.execute(
                """INSERT INTO job_queue
                   (id, agent_id, job_type, priority, status, payload, created_at)
                   VALUES (?, ?, 'operator_message', 1, 'PENDING', ?, ?)""",
                (callback_job_id, next_recipient, callback_payload, now),
            )
            await db.commit()

        chain_str = " → ".join([next_recipient] + remaining_chain)
        logger.info(f"Callback: {agent_id} → {next_recipient} (remaining: {remaining_chain})")
        self.broadcast("agent.state_changed", {
            "agent_id": next_recipient,
            "status": "PENDING",
            "job_type": "operator_message",
            "job_id": callback_job_id,
        })

    def _extract_summary_content(self, response_text: str) -> str:
        """Extract summary content from response (text outside XML tags)."""
        import re
        # Remove all soc: tags
        cleaned = re.sub(r'<soc:[^>]*>.*?</soc:[^>]*>', '', response_text, flags=re.DOTALL)
        cleaned = re.sub(r'<soc:[^/]*/>', '', cleaned)
        return cleaned.strip()

    async def _finalize_job(
        self,
        db: aiosqlite.Connection,
        job: dict,
        status: str,
        response_text: str = "",
        error: str = "",
    ) -> None:
        """Mark a job as COMPLETED or FAILED."""
        now = datetime.now(timezone.utc).isoformat()
        await db.execute(
            """UPDATE job_queue
               SET status = ?, completed_at = ?, error = ?, agent_response = ?
               WHERE id = ?""",
            (status, now, error or None, response_text[:8000] if response_text else None, job["id"]),
        )
        await db.commit()

        self.broadcast("agent.state_changed", {
            "agent_id": job["agent_id"],
            "status": status,
            "job_type": job["job_type"],
            "job_id": job["id"],
        })

        logger.info(f"Job {job['id']} finalized as {status}")
