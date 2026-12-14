#!/usr/bin/env sh
set -eu
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PY_BIN="${ROOT_DIR}/mcp_server/.venv/bin/python"
if [ ! -x "${PY_BIN}" ]; then
  if command -v uv >/dev/null 2>&1; then
    uv sync --directory "${ROOT_DIR}/mcp_server" --frozen >&2
  else
    echo "Error: ${PY_BIN} missing. Run ${ROOT_DIR}/scripts/install.sh first." >&2
    exit 1
  fi
fi
exec "${PY_BIN}" "${ROOT_DIR}/mcp_server/server.py"
