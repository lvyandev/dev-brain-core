#!/usr/bin/env bash
set -euo pipefail

KB_DIR="${DEV_BRAIN_KB_DIR:-/kb}"
DATA_DIR="${DEV_BRAIN_DATA_DIR:-/data}"

mkdir -p "$KB_DIR" "$DATA_DIR"

if [ -z "$(find "$KB_DIR" -mindepth 1 -maxdepth 1 2>/dev/null)" ]; then
  cp -r /app/kb-template/. "$KB_DIR/"
  echo "[dev-brain] Seeded starter KB into $KB_DIR"
fi

if [ "$(id -u)" = "0" ]; then
  chown -R devbrain:devbrain "$DATA_DIR" "$KB_DIR"
  export HOME=/home/devbrain
  exec python3 -c '
import os, pwd, sys
pw = pwd.getpwnam("devbrain")
os.initgroups(pw.pw_name, pw.pw_gid)
os.setgid(pw.pw_gid)
os.setuid(pw.pw_uid)
os.execvp(sys.argv[1], sys.argv[1:])
' python3 /app/server/dev_mcp_server.py
fi

exec python3 /app/server/dev_mcp_server.py
