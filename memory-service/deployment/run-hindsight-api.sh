#!/bin/zsh
# Run the pinned Hindsight API for the formal memory service against its own
# isolated embedded PostgreSQL database and pinned local models.
set -euo pipefail
unset all_proxy ALL_PROXY http_proxy HTTP_PROXY https_proxy HTTPS_PROXY

# Resolve the external runtime root without a machine path.  This script is
# executed straight from the checkout by launchd, so it derives the infra root
# from its own location: the repository may be standalone (<infra>/memory-service)
# or merged (<infra>/agent-baton/memory-service).
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
# Merged layout: <infra>/agent-baton/memory-service, so REPO_ROOT/../lib is the
# baton library.  Standalone layout: <infra>/memory-service, where it is not.
if [ -f "$REPO_ROOT/../lib/baton_core.py" ]; then
  INFRA_ROOT="$(cd "$REPO_ROOT/../.." && pwd)"
else
  INFRA_ROOT="$(cd "$REPO_ROOT/.." && pwd)"
fi
STATE="$INFRA_ROOT/memory-service-hindsight-formal"
VENV="$STATE/venv"
MODELS="$STATE/models"

export HOME="$STATE/home"
export XDG_CACHE_HOME="$HOME/.cache"
export XDG_CONFIG_HOME="$HOME/.config"
export XDG_DATA_HOME="$HOME/.local/share"
export HF_HOME="$STATE/home/hf-cache"
mkdir -p "$HF_HOME" "$XDG_CACHE_HOME" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME"
chmod 700 "$HF_HOME" "$XDG_CACHE_HOME" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME"

export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1

export HINDSIGHT_API_DATABASE_URL="pg0://hindsight-m6"
export HINDSIGHT_API_EMBEDDINGS_PROVIDER=onnx
export HINDSIGHT_API_EMBEDDINGS_ONNX_MODEL_ID=intfloat/multilingual-e5-small
export HINDSIGHT_API_EMBEDDINGS_ONNX_MODEL_PATH="$MODELS/e5/onnx/model.onnx"
export HINDSIGHT_API_EMBEDDINGS_ONNX_TOKENIZER_NAME_OR_PATH="$MODELS/e5/onnx"
export HINDSIGHT_API_EMBEDDINGS_ONNX_BATCH_SIZE=32
export HINDSIGHT_API_RERANKER_PROVIDER=onnx
export HINDSIGHT_API_RERANKER_ONNX_MODEL_ID=hindsight-ai/hs-rerank-1
export HINDSIGHT_API_RERANKER_ONNX_MODEL_PATH="$MODELS/rerank/onnx/model.onnx"
export HINDSIGHT_API_RERANKER_ONNX_TOKENIZER_NAME_OR_PATH="$MODELS/rerank"
export HINDSIGHT_API_RERANKER_ONNX_BATCH_SIZE=32
export HINDSIGHT_API_RERANKER_MAX_CANDIDATES=12
export HINDSIGHT_API_OTEL_TRACES_ENABLED=false
export HINDSIGHT_API_LLM_PROVIDER=none

exec "$VENV/bin/hindsight-api" --host 127.0.0.1 --port 8899 --no-access-log
