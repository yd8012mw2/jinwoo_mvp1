#!/bin/bash
set -e

# Force OpenCode to initialize and download models.json
# by running a quick warm-up (get the models list)
if [ ! -f "$HOME/.cache/opencode/models.json" ]; then
  echo "[entrypoint] Warming up OpenCode models registry..."
  timeout 30 opencode models --refresh 2>/dev/null || true
fi

# Patch models registry to add our local vLLM models
if [ -f "$HOME/.cache/opencode/models.json" ]; then
  python3 /app/patch_models.py
else
  echo "[entrypoint] WARNING: models.json not found, skipping patch"
fi

# Start OpenCode server
exec opencode serve --port "${OPENCODE_PORT:-4096}" --hostname "${OPENCODE_HOSTNAME:-0.0.0.0}" --print-logs
