"""Summarization agent for compacting overflowing summaries."""

import logging
from datetime import datetime, timezone

import aiosqlite

logger = logging.getLogger(__name__)


class SummarizationAgent:
    """Handles compaction of overflowing summaries using the Summarization agent."""

    async def compact_summary(
        self,
        db: aiosqlite.Connection,
        session_manager,
        prompt_builder,
        level: int,
        scope_id: str,
    ) -> str | None:
        """
        Read the overflowing summary for (level, scope_id), dispatch the
        Summarization Agent session with a compact prompt, and write the
        result back to the summaries table.

        Returns the compacted summary content or None on failure.
        """
        # Read the overflowing summary
        async with db.execute(
            """SELECT content FROM summaries
               WHERE level = ? AND scope_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (level, scope_id),
        ) as cur:
            row = await cur.fetchone()

        if row is None:
            logger.warning(f"No summary found for level={level} scope={scope_id} — nothing to compact")
            return None

        overflowing_content = row["content"]

        # Fetch recent notes for context (if L1 scope)
        recent_notes = []
        if level == 1:
            async with db.execute(
                """SELECT created_at, severity, content FROM notes
                   WHERE asset_id = ?
                   ORDER BY created_at DESC LIMIT 20""",
                (scope_id,),
            ) as cur:
                rows = await cur.fetchall()
            recent_notes = [dict(r) for r in rows]
        elif level == 2:
            # Section notes
            async with db.execute(
                """SELECT created_at, severity, content FROM notes
                   WHERE section_id = ?
                   ORDER BY created_at DESC LIMIT 20""",
                (scope_id,),
            ) as cur:
                rows = await cur.fetchall()
            recent_notes = [dict(r) for r in rows]

        # Build the summarization prompt
        prompt = await prompt_builder.build_summarization_prompt(
            overflowing_content,
            recent_notes=recent_notes if recent_notes else None,
        )

        # Dispatch to summarization agent
        try:
            result = await session_manager.dispatch_message(db, "summarization", prompt)
        except Exception as exc:
            logger.error(f"Summarization agent dispatch failed for {level}/{scope_id}: {exc}")
            return None

        # Extract the response text
        compacted = ""
        if isinstance(result, dict):
            # Try common response fields
            compacted = (
                result.get("content")
                or result.get("response")
                or result.get("message")
                or result.get("text")
                or ""
            )
            # Handle nested message objects
            if isinstance(compacted, list) and compacted:
                first = compacted[0]
                if isinstance(first, dict):
                    compacted = first.get("text", first.get("content", ""))
                else:
                    compacted = str(first)
        elif isinstance(result, str):
            compacted = result

        if not compacted:
            logger.warning(f"Summarization agent returned empty response for {level}/{scope_id}")
            return None

        # Truncate to 4000 chars
        if len(compacted) > 4000:
            compacted = compacted[:4000]

        # Write the compacted summary
        now = datetime.now(timezone.utc).isoformat()
        await db.execute(
            """INSERT INTO summaries (level, scope_id, content, job_id)
               VALUES (?, ?, ?, ?)""",
            (level, scope_id, compacted, "summarization"),
        )
        await db.commit()

        logger.info(f"Compacted summary for level={level} scope={scope_id}: {len(overflowing_content)} → {len(compacted)} chars")
        return compacted
