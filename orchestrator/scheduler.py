"""APScheduler-based job scheduler for the SOC orchestrator."""

import logging
import os
import uuid
from datetime import datetime, timezone, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI

from db import get_db

logger = logging.getLogger(__name__)

PATROL_INTERVAL = int(os.environ.get("PATROL_CRON_INTERVAL_SECONDS", "300"))
JOB_TIMEOUT_MINUTES = int(os.environ.get("JOB_TIMEOUT_MINUTES", "15"))


async def _create_patrol_jobs() -> None:
    """
    For each enabled asset with no RUNNING job in job_queue, create a
    LOW priority (3) PENDING patrol job.
    If an asset already has a RUNNING job, still creates a PENDING job (queued).
    """
    async with get_db() as db:
        async with db.execute(
            "SELECT id, section_id FROM assets WHERE enabled = 1"
        ) as cur:
            assets = await cur.fetchall()

        now = datetime.now(timezone.utc).isoformat()
        created = 0

        for asset in assets:
            asset_id = asset["id"]
            agent_id = f"l1-{asset_id}"

            # Check for existing RUNNING jobs
            async with db.execute(
                "SELECT COUNT(*) as cnt FROM job_queue WHERE agent_id = ? AND status = 'RUNNING'",
                (agent_id,),
            ) as cur:
                row = await cur.fetchone()
            running_count = row["cnt"] if row else 0

            # Check for existing PENDING jobs to avoid unbounded queue growth
            async with db.execute(
                "SELECT COUNT(*) as cnt FROM job_queue WHERE agent_id = ? AND status = 'PENDING'",
                (agent_id,),
            ) as cur:
                row = await cur.fetchone()
            pending_count = row["cnt"] if row else 0

            # Only queue if fewer than 2 pending (prevent queue flood)
            if pending_count < 2:
                job_id = str(uuid.uuid4())
                await db.execute(
                    """INSERT INTO job_queue (id, agent_id, job_type, priority, status, created_at)
                       VALUES (?, ?, 'patrol', 3, 'PENDING', ?)""",
                    (job_id, agent_id, now),
                )
                created += 1

        await db.commit()
        if created:
            logger.info(f"Patrol scheduler: created {created} patrol jobs")


async def _process_summary_requests() -> None:
    """
    Check for unprocessed SUMMARY_UPDATE_REQUESTED items and create
    HIGH priority jobs for the relevant L2/L3 agents.
    """
    async with get_db() as db:
        async with db.execute(
            "SELECT * FROM summary_requests WHERE processed = 0 ORDER BY requested_at ASC"
        ) as cur:
            requests = await cur.fetchall()

        if not requests:
            return

        now = datetime.now(timezone.utc).isoformat()
        for req in requests:
            level = req["level"]
            scope_id = req["scope_id"]

            if level == 2:
                agent_id = f"l2-{scope_id}"
                job_type = "summarize"
            elif level == 3:
                agent_id = "l3-global"
                job_type = "summarize"
            else:
                # Unknown level, skip
                await db.execute(
                    "UPDATE summary_requests SET processed = 1 WHERE id = ?",
                    (req["id"],),
                )
                continue

            # Check if there's already a pending summarize job for this agent
            async with db.execute(
                "SELECT COUNT(*) as cnt FROM job_queue WHERE agent_id = ? AND job_type = 'summarize' AND status = 'PENDING'",
                (agent_id,),
            ) as cur:
                row = await cur.fetchone()
            if row and row["cnt"] > 0:
                # Already queued, just mark processed
                await db.execute(
                    "UPDATE summary_requests SET processed = 1 WHERE id = ?",
                    (req["id"],),
                )
                continue

            # Create HIGH priority summarize job
            job_id = str(uuid.uuid4())
            await db.execute(
                """INSERT INTO job_queue (id, agent_id, job_type, priority, status, created_at)
                   VALUES (?, ?, ?, 1, 'PENDING', ?)""",
                (job_id, agent_id, job_type, now),
            )
            await db.execute(
                "UPDATE summary_requests SET processed = 1 WHERE id = ?",
                (req["id"],),
            )
            logger.info(f"Created summarize job {job_id} for agent {agent_id} (level={level}, scope={scope_id})")

        await db.commit()


async def _cleanup_stuck_jobs() -> None:
    """Reset RUNNING jobs older than JOB_TIMEOUT_MINUTES to FAILED."""
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=JOB_TIMEOUT_MINUTES)).isoformat()
    async with get_db() as db:
        async with db.execute(
            "SELECT id, agent_id, job_type, started_at FROM job_queue WHERE status = 'RUNNING' AND started_at < ?",
            (cutoff,),
        ) as cur:
            stuck = await cur.fetchall()

        if not stuck:
            return

        now = datetime.now(timezone.utc).isoformat()
        for job in stuck:
            await db.execute(
                "UPDATE job_queue SET status = 'FAILED', completed_at = ?, error = ? WHERE id = ?",
                (now, f"Timed out after {JOB_TIMEOUT_MINUTES}m (stuck since {job['started_at']})", job["id"]),
            )
            logger.warning(
                f"Timed out stuck job {job['id']} agent={job['agent_id']} type={job['job_type']} started={job['started_at']}"
            )
        await db.commit()
        logger.info(f"Cleaned up {len(stuck)} stuck RUNNING jobs")


async def _check_summary_overflow() -> None:
    """Detect summaries exceeding 4000 chars and queue compact jobs."""
    async with get_db() as db:
        async with db.execute(
            """SELECT id, level, scope_id, content FROM summaries
               WHERE length(content) > 4000
               ORDER BY created_at DESC"""
        ) as cur:
            overflows = await cur.fetchall()

        if not overflows:
            return

        now = datetime.now(timezone.utc).isoformat()
        seen: set[str] = set()

        for row in overflows:
            key = f"{row['level']}:{row['scope_id']}"
            if key in seen:
                continue
            seen.add(key)

            # Check if compact job already pending
            async with db.execute(
                "SELECT COUNT(*) as cnt FROM job_queue WHERE agent_id='summarization' AND job_type='compact' AND status='PENDING'",
            ) as cur:
                cnt_row = await cur.fetchone()
            if cnt_row and cnt_row["cnt"] > 0:
                continue

            job_id = str(uuid.uuid4())
            payload = f'{{"level": {row["level"]}, "scope_id": "{row["scope_id"]}"}}'
            await db.execute(
                """INSERT INTO job_queue (id, agent_id, job_type, priority, status, payload, created_at)
                   VALUES (?, 'summarization', 'compact', 1, 'PENDING', ?, ?)""",
                (job_id, payload, now),
            )
            logger.info(f"Summary overflow ({len(row['content'])} chars) detected for L{row['level']} {row['scope_id']} — queued compact job")

        await db.commit()


def init_scheduler(app: FastAPI) -> AsyncIOScheduler:
    """
    Build the scheduler and attach it to app.state.
    The lifespan function calls scheduler.start() / scheduler.shutdown().
    """
    scheduler = AsyncIOScheduler()

    scheduler.add_job(
        _create_patrol_jobs,
        trigger="interval",
        seconds=PATROL_INTERVAL,
        id="patrol",
        name="SOC Patrol Job Creator",
        replace_existing=True,
        max_instances=1,
    )

    scheduler.add_job(
        _process_summary_requests,
        trigger="interval",
        seconds=30,
        id="summary_processor",
        name="Summary Request Processor",
        replace_existing=True,
        max_instances=1,
    )

    scheduler.add_job(
        _check_summary_overflow,
        trigger="interval",
        seconds=60,
        id="summary_overflow",
        name="Summary Overflow Detector",
        replace_existing=True,
        max_instances=1,
    )

    scheduler.add_job(
        _cleanup_stuck_jobs,
        trigger="interval",
        seconds=120,
        id="stuck_job_cleanup",
        name="Stuck Job Timeout Cleaner",
        replace_existing=True,
        max_instances=1,
    )

    # Store on app.state so lifespan can start/stop it
    app.state.scheduler = scheduler
    return scheduler
