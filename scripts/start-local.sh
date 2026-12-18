#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${DEV_BRAIN_PORT:-3440}"
HOST="${DEV_BRAIN_HOST:-127.0.0.1}"
DATA_DIR="${DEV_BRAIN_DATA_DIR:-$HOME/.local/share/dev-brain/data}"
KB_DIR="${DEV_BRAIN_KB_DIR:-$HOME/.local/share/dev-brain/kb}"
PANEL_MODE="${DEV_BRAIN_PANEL_MODE:-loopback}"
CONFIG_DIR="$HOME/.config/dev-brain"
CONFIG_FILE="$CONFIG_DIR/config.json"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 not found. Python 3.11+ is required." >&2
  exit 1
fi

if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)'; then
  PY_VER="$(python3 -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
  echo "Error: Python 3.11+ required (found $PY_VER)." >&2
  exit 1
fi

mkdir -p "$CONFIG_DIR" "$DATA_DIR" "$KB_DIR"
chmod 700 "$CONFIG_DIR"

API_KEY="${DEV_BRAIN_API_KEY:-}"
if [ -z "$API_KEY" ]; then
  API_KEY="$(python3 - "$CONFIG_FILE" "http://${HOST}:${PORT}/mcp/dev-brain" <<'PY'
import json
import os
import secrets
import sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
default_url = sys.argv[2]
cfg = {}
if cfg_path.is_file():
    try:
        loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            cfg = loaded
    except Exception:
        cfg = {}

changed = False
if not str(cfg.get("url") or "").strip():
    cfg["url"] = default_url
    changed = True
if not str(cfg.get("api_key") or "").strip():
    cfg["api_key"] = "db_" + secrets.token_hex(16)
    changed = True

if changed or not cfg_path.is_file():
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(cfg_path, 0o600)

print(cfg["api_key"])
PY
)"
fi

if [ -z "$(find "$KB_DIR" -mindepth 1 -maxdepth 1 2>/dev/null)" ]; then
  cp -a "$REPO_ROOT/kb-template/." "$KB_DIR/"
  echo "[dev-brain] Seeded starter KB into $KB_DIR"
fi

echo "[dev-brain] Config:      $CONFIG_FILE"
echo "[dev-brain] Data dir:    $DATA_DIR"
echo "[dev-brain] KB dir:      $KB_DIR"
echo "[dev-brain] MCP URL:     http://${HOST}:${PORT}/mcp/dev-brain"
echo "[dev-brain] Web Console: http://${HOST}:${PORT}/panel (mode=${PANEL_MODE})"

export DEV_BRAIN_HOST="$HOST"
export DEV_BRAIN_PORT="$PORT"
export DEV_BRAIN_DATA_DIR="$DATA_DIR"
export DEV_BRAIN_KB_DIR="$KB_DIR"
export DEV_BRAIN_AUTH_MODE="${DEV_BRAIN_AUTH_MODE:-static}"
export DEV_BRAIN_PANEL_MODE="$PANEL_MODE"
export DEV_BRAIN_API_KEY="$API_KEY"

exec python3 "$REPO_ROOT/server/dev_mcp_server.py"
