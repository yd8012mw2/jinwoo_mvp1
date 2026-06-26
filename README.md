# AI-SOC — AI-Powered Security Operations Center

AI-SOC is a self-contained, Docker-based platform that uses a tiered LLM pipeline to autonomously triage, investigate, and escalate security alerts. Three services work together in a private network:

| Service | Port | Role |
|---|---|---|
| **opencode** | 4096 | Stateful AI coding/reasoning agent (OpenCode server) |
| **orchestrator** | 8080 | Core SOC brain — schedules patrol jobs, dispatches workers, manages the alert DB |
| **pixel-office** | 9090 | Real-time WebSocket front-end for human analysts |

## Architecture

```
[Alerts / Events]
        │
        ▼
 orchestrator (FastAPI + APScheduler)
  ├─ L1 worker  → local LLM (e.g. qwen2.5:14b)   fast triage
  ├─ L2 worker  → local LLM (e.g. qwen2.5:32b)   deeper analysis
  └─ L3 worker  → OpenAI GPT-4o                   complex / high-severity
        │
        ▼
  opencode-server  (persistent AI session)
        │
        ▼
  pixel-office  (WebSocket UI — analyst dashboard)
```

## Prerequisites

- Docker & Docker Compose v2
- A reachable **local LLM endpoint** (e.g. [Ollama](https://ollama.com)) serving an OpenAI-compatible API
- An **OpenAI API key** for L3 escalations (optional but recommended)

## Quick Start

**1. Clone & configure**

```bash
git clone <repo-url> ai-soc
cd ai-soc
cp .env.example .env
```

Edit `.env` and fill in the required values:

```dotenv
# Local LLM (Ollama or any OpenAI-compatible endpoint)
LOCAL_LLM_ENDPOINT=http://<your-ollama-host>:11434/v1
LOCAL_LLM_MODEL_L1=qwen2.5:14b
LOCAL_LLM_MODEL_L2=qwen2.5:32b

# OpenAI (L3 escalation)
OPENAI_API_KEY=sk-...
OPENAI_MODEL_L3=gpt-4o

# Secrets — change before production use
OPENCODE_SERVER_PASSWORD=change-me-in-production
SOC_DB_ENCRYPTION_KEY=change-me-32-bytes-minimum-secret
```

**2. Start the stack**

```bash
docker compose up --build
```

Services start in dependency order: opencode → orchestrator → pixel-office.

**3. Open the analyst dashboard**

```
http://localhost:9090
```

## Configuration Reference

All runtime knobs live in `.env`. Key settings:

| Variable | Default | Description |
|---|---|---|
| `ORCHESTRATOR_WORKER_COUNT` | `10` | Parallel investigation workers |
| `PATROL_CRON_INTERVAL_SECONDS` | `300` | How often the patrol job scans for new alerts |
| `PERMISSION_REQUEST_TIMEOUT_SECONDS` | `300` | How long to wait for analyst approval on sensitive actions |
| `SOC_DB_PATH` | `/data/soc.db` | SQLite database path (inside the `soc-data` volume) |

## Project Layout

```
ai-soc/
├── opencode-server/      # OpenCode AI agent server (Docker + config)
├── orchestrator/         # FastAPI SOC orchestrator (Python)
│   ├── main.py           # App entry-point, API routes
│   ├── worker.py         # LLM worker pool
│   ├── scheduler.py      # APScheduler patrol jobs
│   ├── db.py             # Encrypted SQLite helpers
│   ├── permission_manager.py
│   └── web/              # Embedded orchestrator UI assets
├── pixel-office/         # Real-time analyst dashboard (Node/Fastify + WebSocket)
│   └── adapter/          # WebSocket ↔ SSE bridge
├── docker-compose.yml
├── .env.example          # Template — copy to .env and fill in secrets
└── init-test.sh          # Smoke-test helper script
```

## Development

**Run orchestrator locally (without Docker):**

```bash
cd orchestrator
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --reload --port 8080
```

**Run pixel-office locally:**

```bash
cd pixel-office
npm install
npm start
```

## Security Notes

- `.env` is listed in `.gitignore` — **never commit it**.
- Change `OPENCODE_SERVER_PASSWORD` and `SOC_DB_ENCRYPTION_KEY` before any non-local deployment.
- The internal `soc-net` bridge network isolates services from the host by default.

## License

MIT
