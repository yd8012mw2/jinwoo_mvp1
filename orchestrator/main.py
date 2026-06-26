"""AI SOC Orchestrator - Main FastAPI application."""

import asyncio
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, AsyncGenerator

import httpx
from fastapi import FastAPI, HTTPException, Query
from starlette.requests import Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

import db as db_module
from db import get_db, init_db
from session_manager import SessionManager
from prompt_builder import PromptBuilder
from output_parser import OutputParser
from permission_manager import PermissionManager
from worker import WorkerPool
from scheduler import init_scheduler

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ── Configuration ──────────────────────────────────────────────────────────────

OPENCODE_URL = os.environ.get("OPENCODE_SERVER_URL", "http://opencode:4096")
WORKER_COUNT = int(os.environ.get("ORCHESTRATOR_WORKER_COUNT", "10"))
DB_PATH_ENV = os.environ.get("SOC_DB_PATH", "/data/soc.db")
db_module.DB_PATH = DB_PATH_ENV

# ── SSE event broadcast ────────────────────────────────────────────────────────

_sse_subscribers: list[asyncio.Queue] = []


def broadcast(event_type: str, data: Any) -> None:
    """Broadcast an SSE event to all connected clients."""
    payload = {"event": event_type, "data": data}
    dead = []
    for q in _sse_subscribers:
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            dead.append(q)
    for q in dead:
        try:
            _sse_subscribers.remove(q)
        except ValueError:
            pass


# ── Shared state ───────────────────────────────────────────────────────────────

_http_client: httpx.AsyncClient | None = None
_session_manager: SessionManager | None = None
_worker_pool: WorkerPool | None = None


# ── Lifespan ───────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator:
    global _http_client, _session_manager, _worker_pool

    # Initialize DB
    await init_db(DB_PATH_ENV)
    logger.info("Database initialized")

    # HTTP client (shared)
    _http_client = httpx.AsyncClient()

    # Session manager
    _session_manager = SessionManager(OPENCODE_URL, _http_client)

    # Ensure all agent sessions exist
    async with get_db() as db:
        await _session_manager.ensure_all_sessions(db)
    logger.info("Agent sessions ensured")

    # Prompt builder and output parser
    prompt_builder = PromptBuilder()
    output_parser = OutputParser()

    # Worker pool
    _worker_pool = WorkerPool(
        max_workers=WORKER_COUNT,
        session_manager=_session_manager,
        prompt_builder=prompt_builder,
        output_parser=output_parser,
        broadcast=broadcast,
    )
    await _worker_pool.start()
    logger.info(f"Worker pool started with {WORKER_COUNT} workers")

    # Permission manager — polls OpenCode and handles HITL routing
    permission_mgr = PermissionManager(_session_manager, broadcast)
    await permission_mgr.start()
    app.state.permission_manager = permission_mgr
    app.state.session_manager = _session_manager
    app.state.worker_pool = _worker_pool

    # Start scheduler directly in lifespan (not via deprecated @app.on_event)
    _scheduler = app.state.scheduler
    _scheduler.start()
    logger.info(f"Scheduler started (patrol every {os.environ.get('PATROL_CRON_INTERVAL_SECONDS', 300)}s)")

    yield

    # Shutdown
    logger.info("Shutting down...")
    _scheduler.shutdown(wait=False)
    await permission_mgr.stop()
    await _worker_pool.stop()
    await _http_client.aclose()


# ── App factory ────────────────────────────────────────────────────────────────

app = FastAPI(
    title="AI SOC Orchestrator",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Initialize scheduler (wires startup/shutdown hooks)
init_scheduler(app)

# ── Pydantic models ────────────────────────────────────────────────────────────

class PermissionResponse(BaseModel):
    response: str  # "approve" or "reject"
    operator_id: str = "operator"
    rejection_reason: str | None = None


class HitlMessage(BaseModel):
    target_agent_id: str
    message: str
    operator_id: str = "operator"
    priority: str = "high"


class SettingUpdate(BaseModel):
    value: str


class AssetCreate(BaseModel):
    id: str
    name: str
    ip_address: str
    asset_type: str
    section_id: str
    enabled: int = 1


class SectionCreate(BaseModel):
    id: str
    name: str
    description: str = ""


class PreservedPromptUpdate(BaseModel):
    content: str
    updated_by: str = "operator"
    level: int = 1


# ── SSE endpoint ───────────────────────────────────────────────────────────────

@app.get("/api/events")
async def sse_events(request: Request) -> EventSourceResponse:
    """SSE stream for real-time updates."""
    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    _sse_subscribers.append(queue)

    async def event_generator():
        try:
            # Send a connected event
            yield {"event": "connected", "data": json.dumps({"status": "connected"})}
            while True:
                if await request.is_disconnected():
                    break
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield {
                        "event": item["event"],
                        "data": json.dumps(item["data"]),
                    }
                except asyncio.TimeoutError:
                    # Keepalive ping
                    yield {"event": "ping", "data": json.dumps({"ts": datetime.now(timezone.utc).isoformat()})}
        finally:
            try:
                _sse_subscribers.remove(queue)
            except ValueError:
                pass

    return EventSourceResponse(event_generator())


# ── Agent sessions ─────────────────────────────────────────────────────────────

@app.get("/api/agents")
async def list_agents():
    async with get_db() as db:
        async with db.execute("SELECT * FROM agent_sessions ORDER BY level, scope_id") as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Assets ─────────────────────────────────────────────────────────────────────

@app.get("/api/assets")
async def list_assets():
    async with get_db() as db:
        async with db.execute("SELECT * FROM assets ORDER BY section_id, name") as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@app.post("/api/assets", status_code=201)
async def create_asset(body: AssetCreate):
    async with get_db() as db:
        await db.execute(
            """INSERT INTO assets (id, name, ip_address, asset_type, section_id, enabled)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (body.id, body.name, body.ip_address, body.asset_type, body.section_id, body.enabled),
        )
        await db.commit()
    # Ensure sessions for new asset
    if _session_manager:
        async with get_db() as db:
            await _session_manager.ensure_all_sessions(db)
    return {"id": body.id, "status": "created"}


@app.put("/api/assets/{asset_id}")
async def update_asset(asset_id: str, body: AssetCreate):
    async with get_db() as db:
        await db.execute(
            """UPDATE assets SET name=?, ip_address=?, asset_type=?, section_id=?, enabled=?
               WHERE id=?""",
            (body.name, body.ip_address, body.asset_type, body.section_id, body.enabled, asset_id),
        )
        await db.commit()
    return {"id": asset_id, "status": "updated"}


@app.delete("/api/assets/{asset_id}")
async def delete_asset(asset_id: str):
    async with get_db() as db:
        await db.execute("UPDATE assets SET enabled=0 WHERE id=?", (asset_id,))
        await db.commit()
    return {"id": asset_id, "status": "disabled"}


# ── Sections ───────────────────────────────────────────────────────────────────

@app.get("/api/sections")
async def list_sections():
    async with get_db() as db:
        async with db.execute("SELECT * FROM sections ORDER BY name") as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


@app.post("/api/sections", status_code=201)
async def create_section(body: SectionCreate):
    async with get_db() as db:
        await db.execute(
            "INSERT INTO sections (id, name, description) VALUES (?, ?, ?)",
            (body.id, body.name, body.description),
        )
        await db.commit()
    return {"id": body.id, "status": "created"}


@app.put("/api/sections/{section_id}")
async def update_section(section_id: str, body: SectionCreate):
    async with get_db() as db:
        await db.execute(
            "UPDATE sections SET name=?, description=? WHERE id=?",
            (body.name, body.description, section_id),
        )
        await db.commit()
    return {"id": section_id, "status": "updated"}


# ── Notes ──────────────────────────────────────────────────────────────────────

@app.get("/api/notes")
async def list_notes(
    limit: int = Query(50, le=500),
    severity: str = Query(""),
    asset_id: str = Query(""),
    section_id: str = Query(""),
):
    conditions = []
    params: list[Any] = []
    if severity:
        conditions.append("severity = ?")
        params.append(severity)
    if asset_id:
        conditions.append("asset_id = ?")
        params.append(asset_id)
    if section_id:
        conditions.append("section_id = ?")
        params.append(section_id)

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    params.append(limit)

    async with get_db() as db:
        async with db.execute(
            f"SELECT * FROM notes {where} ORDER BY created_at DESC LIMIT ?", params
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Summaries ──────────────────────────────────────────────────────────────────

@app.get("/api/summaries")
async def list_summaries(
    level: int = Query(0),
    scope_id: str = Query(""),
):
    conditions = []
    params: list[Any] = []
    if level:
        conditions.append("level = ?")
        params.append(level)
    if scope_id:
        conditions.append("scope_id = ?")
        params.append(scope_id)

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    async with get_db() as db:
        async with db.execute(
            f"SELECT * FROM summaries {where} ORDER BY created_at DESC LIMIT 100",
            params,
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Permissions ────────────────────────────────────────────────────────────────

@app.get("/api/permissions")
async def list_permissions(status: str = Query("PENDING")):
    async with get_db() as db:
        if status:
            async with db.execute(
                "SELECT * FROM permission_requests WHERE status = ? ORDER BY created_at DESC",
                (status,),
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with db.execute(
                "SELECT * FROM permission_requests ORDER BY created_at DESC LIMIT 100"
            ) as cur:
                rows = await cur.fetchall()
    return [dict(r) for r in rows]


@app.post("/api/permissions/{perm_id}/respond")
async def respond_permission(perm_id: str, body: PermissionResponse):
    pm: PermissionManager = app.state.permission_manager
    async with get_db() as db:
        result = await pm.respond_to_permission(
            db,
            perm_id,
            body.response,
            body.operator_id,
            body.rejection_reason,
        )
    return result


# ── HITL Messages ──────────────────────────────────────────────────────────────

@app.post("/api/messages", status_code=202)
async def send_message(body: HitlMessage):
    """Create a HITL message and queue a HIGH priority operator_message job."""
    job_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()

    async with get_db() as db:
        # Insert HITL message record
        await db.execute(
            """INSERT INTO hitl_messages
               (target_agent_id, message, operator_id, priority, job_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (body.target_agent_id, body.message, body.operator_id, body.priority, job_id, now),
        )

        # Create HIGH priority job
        payload = json.dumps({
            "message": body.message,
            "operator_id": body.operator_id,
        })
        await db.execute(
            """INSERT INTO job_queue (id, agent_id, job_type, priority, status, payload, created_at)
               VALUES (?, ?, 'operator_message', 1, 'PENDING', ?, ?)""",
            (job_id, body.target_agent_id, payload, now),
        )
        await db.commit()

    broadcast("hitl.message_queued", {
        "job_id": job_id,
        "target_agent_id": body.target_agent_id,
        "message": body.message,
        "operator_id": body.operator_id,
    })

    return {"job_id": job_id, "status": "queued"}


@app.get("/api/messages/{job_id}")
async def get_message_status(job_id: str):
    """Get status and agent response for a HITL message job."""
    async with get_db() as db:
        async with db.execute(
            "SELECT * FROM job_queue WHERE id = ?", (job_id,)
        ) as cur:
            row = await cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return dict(row)


# ── Settings ───────────────────────────────────────────────────────────────────

@app.get("/api/settings")
async def get_settings():
    async with get_db() as db:
        async with db.execute("SELECT * FROM system_settings") as cur:
            rows = await cur.fetchall()
    return {r["key"]: r["value"] for r in rows}


@app.put("/api/settings/{key}")
async def update_setting(key: str, body: SettingUpdate):
    now = datetime.now(timezone.utc).isoformat()
    async with get_db() as db:
        await db.execute(
            "INSERT OR REPLACE INTO system_settings (key, value, updated_at) VALUES (?, ?, ?)",
            (key, body.value, now),
        )
        await db.commit()

    broadcast("settings.updated", {"key": key, "value": body.value})
    return {"key": key, "value": body.value}


# ── Jobs ───────────────────────────────────────────────────────────────────────

@app.get("/api/jobs")
async def list_jobs(
    status: str = Query(""),
    agent_id: str = Query(""),
    limit: int = Query(100, le=500),
):
    conditions = []
    params: list[Any] = []
    if status:
        conditions.append("status = ?")
        params.append(status)
    if agent_id:
        conditions.append("agent_id = ?")
        params.append(agent_id)

    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    params.append(limit)

    async with get_db() as db:
        async with db.execute(
            f"SELECT * FROM job_queue {where} ORDER BY created_at DESC LIMIT ?", params
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Audit log ──────────────────────────────────────────────────────────────────

@app.get("/api/audit")
async def list_audit(limit: int = Query(100, le=500)):
    async with get_db() as db:
        async with db.execute(
            "SELECT * FROM action_audit ORDER BY created_at DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
    return [dict(r) for r in rows]


# ── Preserved prompts ──────────────────────────────────────────────────────────

@app.get("/api/preserved-prompts/{scope_id}")
async def get_preserved_prompt(scope_id: str):
    async with get_db() as db:
        async with db.execute(
            "SELECT * FROM preserved_prompts WHERE scope_id = ?", (scope_id,)
        ) as cur:
            row = await cur.fetchone()
    if row is None:
        return {"scope_id": scope_id, "content": "", "level": 1, "updated_at": None, "updated_by": None}
    return dict(row)


@app.put("/api/preserved-prompts/{scope_id}")
async def update_preserved_prompt(scope_id: str, body: PreservedPromptUpdate):
    if len(body.content) > 4000:
        raise HTTPException(status_code=400, detail="Content exceeds 4000 character limit")

    now = datetime.now(timezone.utc).isoformat()
    async with get_db() as db:
        await db.execute(
            """INSERT OR REPLACE INTO preserved_prompts (scope_id, level, content, updated_at, updated_by)
               VALUES (?, ?, ?, ?, ?)""",
            (scope_id, body.level, body.content, now, body.updated_by),
        )
        await db.commit()
    return {"scope_id": scope_id, "status": "updated"}


# ── OpenCode permission webhook (kept for compatibility) ───────────────────────

@app.post("/api/opencode/permission")
async def opencode_permission_event(event_data: dict):
    """Legacy webhook endpoint for push-based permission events (not currently used)."""
    return {"status": "received"}


# ── Static files (Web UI) ──────────────────────────────────────────────────────

import os as _os
_web_dir = _os.path.join(_os.path.dirname(__file__), "web")
if _os.path.isdir(_web_dir):
    app.mount("/ui", StaticFiles(directory=_web_dir, html=True), name="web")


# ── Health check ───────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)
