#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
PLUGINS_DIR="${HOME}/.gemini/config/plugins"
TARGET_LINK="${PLUGINS_DIR}/antigravity-codex-deck"
MCP_CONFIG="${HOME}/.gemini/config/mcp_config.json"

echo "[1/4] Checking Python environment (uv)..."
if ! command -v uv >/dev/null 2>&1; then
  echo "Error: 'uv' is required. Install it from https://docs.astral.sh/uv/" >&2
  exit 1
fi
uv sync --directory "${REPO_DIR}/mcp_server" --frozen

echo "[2/4] Checking Codex Monitor UI bundle..."
if [ ! -f "${REPO_DIR}/mcp_server/ui/dist/monitor.html" ]; then
  if command -v npm >/dev/null 2>&1; then
    npm --prefix "${REPO_DIR}/mcp_server/ui" ci
    npm --prefix "${REPO_DIR}/mcp_server/ui" run build
  else
    echo "Error: monitor.html missing and 'npm' not found to build it." >&2
    exit 1
  fi
fi

echo "[3/4] Checking Codex CLI binary..."
if [ -n "${CODEX_BIN:-}" ] && [ -x "${CODEX_BIN}" ]; then
  echo "Found Codex CLI via CODEX_BIN: ${CODEX_BIN}"
elif command -v codex >/dev/null 2>&1; then
  echo "Found Codex CLI: $(command -v codex)"
elif [ -x "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex" ]; then
  echo "Found bundled ChatGPT.app Codex CLI."
else
  echo "Warning: 'codex' CLI not found on PATH. Install via 'npm i -g @openai/codex' or set CODEX_BIN." >&2
fi

echo "[4/4] Linking Antigravity plugin -> ${TARGET_LINK}"
mkdir -p "${PLUGINS_DIR}"
if [ -e "${TARGET_LINK}" ] && [ ! -L "${TARGET_LINK}" ]; then
  echo "Error: ${TARGET_LINK} exists and is not a symlink. Please move or remove it first." >&2
  exit 1
fi
ln -sfn "${REPO_DIR}" "${TARGET_LINK}"

if [ -f "${MCP_CONFIG}" ] && grep -q '"codex-worker"' "${MCP_CONFIG}" 2>/dev/null; then
  echo "Note: Found legacy 'codex-worker' entry in ${MCP_CONFIG}."
  echo "      Remove it if you want the plugin bundle to manage the server exclusively."
fi

echo "Done! Restart or refresh Antigravity Plugins/MCP Servers to activate antigravity-codex-deck."
