#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
EXTRA_ARGS=()

while [ "$#" -gt 0 ]; do
  case "$1" in
    --no-doc-mcps)
      EXTRA_ARGS+=("--no-doc-mcps")
      shift
      ;;
    --overlay)
      if [ "$#" -lt 2 ]; then
        echo "Error: --overlay requires a path" >&2
        exit 2
      fi
      EXTRA_ARGS+=("--overlay" "$2")
      shift 2
      ;;
    --banner)
      if [ "$#" -lt 2 ]; then
        echo "Error: --banner requires text" >&2
        exit 2
      fi
      EXTRA_ARGS+=("--banner" "$2")
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--no-doc-mcps] [--overlay <manifest.json>] [--banner <text>]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

exec python3 "$REPO_ROOT/scripts/connect-device.py" --install-antigravity-only "${EXTRA_ARGS[@]}"
