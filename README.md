# jinwoo_mvp1 — AI 기반 보안 관제 센터 (Security Operations Center)

jinwoo_mvp1은 LLM 파이프라인을 활용해 보안 경보를 자율적으로 탐지·분석·에스컬레이션하는 Docker 기반 플랫폼입니다.  
세 개의 서비스가 내부 전용 네트워크(`soc-net`)에서 함께 동작합니다.

| 서비스 | 포트 | 역할 |
|---|---|---|
| **opencode** | 4096 | AI 에이전트 세션 서버 (OpenCode). 로컬 LLM에 연결되어 에이전트가 SSH·파일·DB 도구를 실행 |
| **orchestrator** | 8080 | SOC 핵심 엔진. 패트롤 스케줄러, LLM 워커 풀, 암호화된 SQLite DB 관리 |
| **pixel-office** | 9090 | 애널리스트용 실시간 WebSocket 대시보드 |

## 아키텍처

```
[보안 에셋 (서버, 호스트 등)]
        │  SSH / 에이전트 도구
        ▼
  opencode-server  ──── 로컬 LLM (vLLM / Ollama)
        ▲
        │  OpenCode API (세션 생성·실행)
        │
  orchestrator (FastAPI + APScheduler)
   ├─ patrol scheduler  → 주기적 에셋 점검 (기본: 5분)
   ├─ L1 에이전트  → 에셋 단위 1차 트리아지
   ├─ L2 에이전트  → 섹션(에셋 그룹) 단위 종합 분석
   └─ L3 에이전트  → 전사(全社) 단위 상위 종합·에스컬레이션
        │  ※ L1/L2/L3는 역할·스코프(에셋→섹션→전사) 계층 구분이며,
        │    세 레벨 모두 opencode.json에 설정된 동일한 로컬 LLM을 사용합니다.
        │
        │  SSE 스트림
        ▼
  pixel-office  (WebSocket 대시보드)
        │
        ▼
  [보안 애널리스트]
```

---

## 사전 준비

- **Docker** 및 **Docker Compose v2** (`docker compose version`으로 확인)
- **로컬 LLM 서버**: OpenAI API 호환 엔드포인트 (예: [Ollama](https://ollama.com), vLLM)  
  → 모든 OpenCode 에이전트(L1/L2/L3)와 권한 검토(`permission_manager`)가 이 서버를 사용합니다

> **참고**: `.env`의 `OPENAI_*` 변수는 현재 코드에서 사용되지 않습니다(향후 L3 상용 모델 에스컬레이션 확장용으로 예약). 지금은 모든 레벨이 위 로컬 LLM 하나로 동작하므로 OpenAI API 키 없이도 셋업이 가능합니다.

---

## 빠른 시작

### 1단계 — 저장소 클론 및 환경 설정

```bash
git clone <repo-url> jinwoo_mvp1
cd jinwoo_mvp1
cp .env.example .env
```

`.env` 파일을 열어 아래 값을 설정합니다.

```dotenv
# ─── 로컬 LLM (OpenAI API 호환 서버) ───────────────────────────────
# Ollama 예시: http://192.168.1.100:11434/v1
# vLLM 예시:   http://192.168.1.100:8000/v1
LOCAL_LLM_ENDPOINT=http://<내-LLM-서버-주소>:11434/v1
LOCAL_LLM_API_KEY=not-required        # Ollama는 불필요, vLLM은 토큰 입력
LOCAL_LLM_MODEL_L1=qwen2.5:14b       # permission_manager 직접 호출용 모델
LOCAL_LLM_MODEL_L2=qwen2.5:32b       # (현재 미사용, 향후 확장용)
# 참고: L1/L2/L3 에이전트가 실제로 추론에 쓰는 모델은 opencode.json에서 설정합니다.

# ─── OpenAI (현재 미사용 — 향후 L3 상용 모델 에스컬레이션용 예약) ──────
OPENAI_API_KEY=sk-...
OPENAI_MODEL_L3=gpt-4o

# ─── OpenCode 서버 인증 ──────────────────────────────────────────────
OPENCODE_SERVER_USERNAME=soc
OPENCODE_SERVER_PASSWORD=강력한-비밀번호로-바꾸세요
OPENCODE_SERVER_URL=http://opencode:4096   # Docker 내부 통신용, 변경 불필요

# ─── SOC 데이터베이스 ────────────────────────────────────────────────
SOC_DB_PATH=/data/soc.db
SOC_DB_ENCRYPTION_KEY=32바이트-이상의-비밀키로-바꾸세요

# ─── 오케스트레이터 설정 ─────────────────────────────────────────────
ORCHESTRATOR_WORKER_COUNT=10
PATROL_CRON_INTERVAL_SECONDS=300
PERMISSION_REQUEST_TIMEOUT_SECONDS=300
```

### 2단계 — OpenCode 모델 설정 확인

`opencode-server/opencode.json`에서 에이전트가 사용할 LLM 모델이 설정됩니다.  
기본값은 NVIDIA vLLM 기반 Qwen3 모델로 하드코딩되어 있습니다.  
**자신의 환경에 맞게 `model` 및 `provider` 항목을 수정하세요.**

```json
{
  "model": "nvidia/nvidia/Qwen3.6-35B-A3B-NVFP4",   // ← 자신의 LLM 모델 ID로 변경 (<provider>/<model-id> 형식)
  "provider": {
    "nvidia": {
      "name": "Local vLLM",
      "apiKey": "${LOCAL_LLM_API_KEY}",
      "baseURL": "${LOCAL_LLM_ENDPOINT}"       // .env의 LOCAL_LLM_ENDPOINT를 참조
    }
  }
}
```

> **참고**: `entrypoint.sh`가 시작 시 `patch_models.py`를 실행해 OpenCode의 모델 레지스트리에 로컬 모델을 자동 등록합니다.

> ⚠️ **중요 — 모델을 바꿀 땐 두 파일을 함께 수정하세요.**
> OpenCode는 `opencode.json`의 `model`이 모델 레지스트리에 등록되어 있어야 인식합니다. 그 등록을 담당하는 것이 `patch_models.py`입니다. 따라서 모델/프로바이더를 변경하려면:
> 1. `opencode.json`의 `model`·`provider` 수정
> 2. `opencode-server/patch_models.py`의 `local_models` 리스트(등록할 모델 ID)와 provider 정의(`nvidia` 블록)를 **동일하게** 수정
>
> 두 곳이 어긋나면 `opencode.json`이 가리키는 모델이 레지스트리에 없어 에이전트 호출이 실패합니다. 특히 **Ollama 등 다른 프로바이더로 전환할 때는** `nvidia` 프로바이더 정의 자체를 새 프로바이더로 재작성해야 합니다.

### 3단계 — 스택 시작

> **주의**: 이 디렉터리에 `docker-compose.override.yml`이 존재하기 때문에, `docker compose up`을 그냥 실행하면 Docker Compose가 override 파일을 **자동으로 병합**합니다 (테스트용 가상 서버 2대 포함). 테스트 서버 없이 프로덕션 서비스만 띄우려면 아래처럼 파일을 명시하세요.

```bash
# 프로덕션 — 테스트 서버 제외
docker compose -f docker-compose.yml up --build -d
```

서비스 기동 순서: **opencode** (헬스체크 통과) → **orchestrator** → **pixel-office**

opencode 컨테이너는 첫 빌드 시 인터넷에서 OpenCode 바이너리 설치, GitHub 클론, npm 패키지 설치를 수행하므로 **초기 빌드에 5~15분**이 소요될 수 있습니다.

기동 상태 확인:
```bash
docker compose -f docker-compose.yml ps
docker compose -f docker-compose.yml logs -f orchestrator
```

### 4단계 — 데이터베이스 초기화 및 에셋 등록

스택이 처음 실행되면 **반드시** DB를 초기화하고 모니터링할 에셋을 등록해야 합니다.

> ⚠️ **패트롤 SSH 동작 방식 — 현재 구현의 전제와 한계를 먼저 읽으세요.**
>
> L1 패트롤 에이전트는 에셋에 접속할 때 **고정된 단일 SSH 키와 고정 사용자명으로** 접속합니다 (`prompt_builder.py`):
> ```
> ssh -i ${SOC_AGENT_SSH_KEY:-/root/.ssh/soc_agent_key} ... soc_agent@<asset-ip>
> ```
> 따라서 현재 코드에서는 다음 제약이 있습니다:
> - 사용자명은 **`soc_agent`로 고정** (아래 `--username` 값은 패트롤 SSH에 반영되지 않음)
> - 포트는 **22로 고정** (`--port` 미반영), 인증은 **키 방식만** 동작 (`--auth-type password` 미동작)
> - 에이전트는 `SOC_AGENT_SSH_KEY`가 가리키는 **단일 키 파일 하나**만 사용 (에셋별 `--key-file` 미반영)
> - DB에 저장된 자격증명을 복호화하는 MCP 도구(`soc_get_ssh_credential`)는 존재하지만, 현재 패트롤 프롬프트가 이를 호출하지 않습니다
>
> 즉 아래 `add-credential` 명령으로 등록한 자격증명은 **현재 패트롤 SSH 인증에는 사용되지 않습니다**(향후 연동 예정). 실제 패트롤이 동작하려면 아래 두 조건을 만족해야 합니다:
> 1. **opencode 컨테이너에 SSH 개인키를 마운트**하고 `SOC_AGENT_SSH_KEY` 환경변수로 그 경로를 지정 — 기본 `docker-compose.yml`에는 이 마운트가 없습니다(테스트용 `docker-compose.override.yml`에만 존재). 프로덕션에서는 아래 "프로덕션 SSH 키 설정"을 따라 직접 추가하세요.
> 2. 모든 대상 에셋이 **동일한 사용자명(`soc_agent`)·동일 키·22번 포트**로 접속을 허용해야 합니다.
>
> **프로덕션 SSH 키 설정** — `docker-compose.yml`의 `opencode` 서비스에 다음을 추가합니다:
> ```yaml
>   opencode:
>     volumes:
>       - soc-data:/data
>       - /path/to/your/soc_agent_key:/root/.ssh/soc_agent_key:ro   # ← 추가
>     environment:
>       - SOC_AGENT_SSH_KEY=/root/.ssh/soc_agent_key                 # ← 추가
> ```
> (테스트 환경은 `docker-compose.override.yml`이 이 설정을 자동으로 제공하므로 별도 작업이 필요 없습니다.)

```bash
# DB 스키마 초기화
docker compose -f docker-compose.yml run --rm orchestrator python cli.py init-db

# 에셋 그룹(섹션) 생성
docker compose -f docker-compose.yml run --rm orchestrator python cli.py add-section \
  --id my-servers \
  --name "My Servers" \
  --description "운영 서버 그룹"

# 모니터링 대상 에셋 등록
docker compose -f docker-compose.yml run --rm orchestrator python cli.py add-asset \
  --id asset-web-01 \
  --name "web-server-01" \
  --ip 192.168.1.10 \
  --type linux \
  --section-id my-servers

# SSH 자격증명 등록 — 키 인증 (호스트의 키 파일을 컨테이너에 마운트)
docker compose -f docker-compose.yml run --rm \
  -v /path/to/your/ssh_private_key:/tmp/soc_key:ro \
  orchestrator python cli.py add-credential \
  --asset-id asset-web-01 \
  --username soc_agent \
  --auth-type key \
  --key-file /tmp/soc_key \
  --port 22

# SSH 자격증명 등록 — 패스워드 인증 (대화형 입력)
docker compose -f docker-compose.yml run --rm orchestrator python cli.py add-credential \
  --asset-id asset-web-01 \
  --username soc_agent \
  --auth-type password \
  --port 22

# 등록된 에셋 목록 확인
docker compose -f docker-compose.yml run --rm orchestrator python cli.py list-assets
```

### 5단계 — 대시보드 접속

| URL | 설명 |
|---|---|
| `http://localhost:9090` | 메인 애널리스트 대시보드 |
| `http://localhost:9090/chat` | AI 에이전트 채팅 뷰 |
| `http://localhost:9090/projector` | 프로젝터 모드 (대형 화면용) |
| `http://localhost:8080/ui` | 오케스트레이터 관리 UI |

---

## 테스트 환경으로 빠르게 시작하기 (권장)

실제 서버 없이 **Docker로 가상 Linux 서버 2대를 생성**해 바로 테스트할 수 있습니다.

`docker-compose.override.yml`이 디렉터리에 존재하면 `docker compose up`이 이를 **자동으로 병합**하므로, 테스트 환경은 별도 플래그 없이 바로 실행됩니다.

```bash
# 1. 테스트용 서버 포함 스택 시작 (override 자동 적용)
docker compose up --build -d

# 2. DB 초기화 + 테스트 에셋/자격증명 일괄 등록 (스크립트 한 번 실행)
./init-test.sh
```

`init-test.sh`는 아래 작업을 자동으로 수행합니다:
- DB 스키마 초기화
- `linux-servers` 섹션 생성
- `linux-server-01`, `linux-server-02` 에셋 등록
- `test-assets/soc_test_key` SSH 테스트 키 자격증명 등록
- 에셋 목록 출력

이후 `http://localhost:9090`에 접속하면 AI가 두 가상 서버를 순찰하는 것을 실시간으로 볼 수 있습니다.

---

## 설정 레퍼런스

### `.env` 전체 변수 목록

| 변수 | 기본값 | 설명 |
|---|---|---|
| `LOCAL_LLM_ENDPOINT` | — | 로컬 LLM의 OpenAI 호환 API URL (필수) |
| `LOCAL_LLM_API_KEY` | `not-required` | LLM API 키 (Ollama는 무관) |
| `LOCAL_LLM_MODEL_L1` | `qwen2.5:14b` | 권한 검토 에이전트(`permission_manager`)가 직접 호출할 때 사용하는 모델. L1/L2 에이전트의 추론 모델은 `opencode.json`에서 설정 |
| `LOCAL_LLM_MODEL_L2` | `qwen2.5:32b` | 현재 코드에서 직접 사용되지 않음 (향후 확장용) |
| `OPENAI_API_KEY` | — | **현재 코드 미사용** (향후 L3 상용 모델 에스컬레이션용 예약) |
| `OPENAI_MODEL_L3` | `gpt-4o` | **현재 코드 미사용** (향후 확장용) |
| `OPENCODE_SERVER_USERNAME` | `soc` | OpenCode 서버 접속 아이디 |
| `OPENCODE_SERVER_PASSWORD` | — | OpenCode 서버 비밀번호 (필수 변경) |
| `OPENCODE_SERVER_URL` | `http://opencode:4096` | 오케스트레이터→OpenCode 내부 URL |
| `SOC_DB_PATH` | `/data/soc.db` | SQLite DB 경로 (`soc-data` 볼륨 내) |
| `SOC_DB_ENCRYPTION_KEY` | — | DB 암호화 키 (32바이트 이상, 필수 변경) |
| `ORCHESTRATOR_WORKER_COUNT` | `10` | 동시 수행 LLM 워커 수 |
| `PATROL_CRON_INTERVAL_SECONDS` | `300` | 패트롤 주기 (초) |
| `PERMISSION_REQUEST_TIMEOUT_SECONDS` | `300` | 애널리스트 승인 대기 시간 (초) |

---

## 프로젝트 구조

```
jinwoo_mvp1/
├── opencode-server/            # OpenCode AI 에이전트 서버
│   ├── Dockerfile
│   ├── opencode.json           # OpenCode 모델·MCP 설정 (로컬 환경에 맞게 수정)
│   ├── patch_models.py         # 시작 시 모델 레지스트리에 로컬 모델 자동 등록
│   ├── entrypoint.sh           # 컨테이너 시작 스크립트
│   └── soc-mcp/
│       └── server.py           # SOC DB MCP 서버 (에이전트가 DB를 읽기 위해 사용)
├── orchestrator/               # SOC 오케스트레이터 (Python / FastAPI)
│   ├── main.py                 # API 라우트, SSE 이벤트 브로드캐스트
│   ├── worker.py               # L1/L2/L3 LLM 워커 풀
│   ├── scheduler.py            # APScheduler 패트롤 잡
│   ├── session_manager.py      # OpenCode 세션 생성·관리
│   ├── prompt_builder.py       # LLM 프롬프트 생성
│   ├── output_parser.py        # LLM 출력 파싱
│   ├── permission_manager.py   # 애널리스트 승인 요청 관리
│   ├── db.py                   # 암호화 SQLite 헬퍼
│   ├── cli.py                  # DB 초기화 및 에셋 등록 CLI
│   ├── summarization_agent.py  # 분석 요약 에이전트
│   └── web/                    # 오케스트레이터 내장 관리 UI
├── pixel-office/               # 애널리스트 대시보드 (Node.js / Fastify)
│   ├── adapter/
│   │   ├── index.js            # Fastify 서버, WebSocket 허브
│   │   ├── sse_client.js       # 오케스트레이터 SSE 구독
│   │   ├── event_mapper.js     # SSE 이벤트 → WebSocket 변환
│   │   └── rest_poller.js      # REST 폴링 보조
│   └── assets/                 # UI 스프라이트·정적 파일
├── test-assets/                # 테스트용 가상 Linux 서버 컨테이너
├── docker-compose.yml          # 기본 스택 정의
├── docker-compose.override.yml # 테스트용 가상 서버 2대 추가
├── init-test.sh                # 테스트 환경 일괄 초기화 스크립트
└── .env.example                # 환경 변수 템플릿 (→ .env로 복사 후 수정)
```

---

## 로컬 개발 (Docker 없이)

**Orchestrator 단독 실행:**

```bash
cd orchestrator
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# 환경 변수 로드 후 실행
export $(grep -v '^#' ../.env | xargs)
uvicorn main:app --reload --port 8080
```

**Pixel-Office 단독 실행:**

```bash
cd pixel-office
npm install
ORCHESTRATOR_URL=http://localhost:8080 npm start
```

---

## 보안 주의 사항

- `.env`는 `.gitignore`에 포함되어 있습니다 — **절대 커밋하지 마세요.**
- 배포 전 반드시 `OPENCODE_SERVER_PASSWORD`와 `SOC_DB_ENCRYPTION_KEY`를 강력한 값으로 변경하세요.
- `soc-net` 브릿지 네트워크는 호스트로부터 서비스를 격리합니다.
- `test-assets/soc_test_key`는 테스트 전용 SSH 키입니다. 프로덕션에서는 별도의 키를 발급하세요.

---

## 라이선스

MIT
