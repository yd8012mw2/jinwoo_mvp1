#!/bin/bash
set -e

COMPOSE="docker compose -f docker-compose.yml -f docker-compose.override.yml"

echo "=== AI SOC Test Init ==="
echo ""

echo "[1/5] DB 초기화..."
$COMPOSE run --rm orchestrator python cli.py init-db

echo "[2/5] 섹션 등록..."
$COMPOSE run --rm orchestrator python cli.py add-section \
  --id linux-servers \
  --name "Linux Servers" \
  --description "Linux application and test servers"

echo "[3/5] 테스트 에셋 등록..."
$COMPOSE run --rm orchestrator python cli.py add-asset \
  --id asset-linux-01 \
  --name "linux-server-01" \
  --ip "linux-server-01" \
  --type linux \
  --section-id linux-servers

$COMPOSE run --rm orchestrator python cli.py add-asset \
  --id asset-linux-02 \
  --name "linux-server-02" \
  --ip "linux-server-02" \
  --type linux \
  --section-id linux-servers

echo "[4/5] SSH 자격증명 등록..."
$COMPOSE run --rm orchestrator python cli.py add-credential \
  --asset-id asset-linux-01 \
  --username soc_agent \
  --auth-type key \
  --key-file /run/secrets/soc_test_key \
  --port 22

$COMPOSE run --rm orchestrator python cli.py add-credential \
  --asset-id asset-linux-02 \
  --username soc_agent \
  --auth-type key \
  --key-file /run/secrets/soc_test_key \
  --port 22

echo "[5/5] 에셋 목록 확인..."
$COMPOSE run --rm orchestrator python cli.py list-assets

echo ""
echo "=== 초기화 완료 ==="
echo "Web UI:       http://localhost:8080/ui"
echo "Pixel Office: http://localhost:9090"
echo "Chat View:    http://localhost:9090/chat"
echo "Projector:    http://localhost:9090/projector"
