"""Patch OpenCode models registry to add local vLLM models and override API URL."""
import json
import os

models_path = os.path.expanduser("~/.cache/opencode/models.json")
if not os.path.exists(models_path):
    print(f"models.json not found at {models_path}, skipping patch")
    exit(0)

with open(models_path) as f:
    data = json.load(f)

local_llm_endpoint = os.environ.get("LOCAL_LLM_ENDPOINT", "http://100.119.136.97:8083/v1")

# Override the nvidia provider API URL to point to local vLLM
nvidia = data.setdefault("nvidia", {
    "id": "nvidia",
    "env": ["NVIDIA_API_KEY"],
    "npm": "@ai-sdk/openai-compatible",
    "api": local_llm_endpoint,
    "name": "Nvidia (Local vLLM)",
    "doc": "https://docs.api.nvidia.com/nim/"
})
# Override API URL for existing nvidia provider
nvidia["api"] = local_llm_endpoint
models = nvidia.setdefault("models", {})

local_models = [
    "nvidia/Qwen3.6-35B-A3B-NVFP4",
]

for model_id in local_models:
    models[model_id] = {
        "id": model_id,
        "name": f"Local vLLM: {model_id}",
        "family": "qwen",
        "attachment": False,
        "reasoning": True,
        "tool_call": True,
        "temperature": True,
        "release_date": "2025-01-01",
        "last_updated": "2026-01-01",
        "modalities": {
            "input": ["text"],
            "output": ["text"]
        },
        "open_weights": True,
        "limit": {
            "context": 131072,
            "output": 8192
        },
        "cost": {
            "input": 0,
            "output": 0
        }
    }

with open(models_path, "w") as f:
    json.dump(data, f)

print(f"Patched {models_path}: added {local_models}")
