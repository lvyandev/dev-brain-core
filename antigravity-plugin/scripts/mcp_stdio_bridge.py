#!/usr/bin/env python3
"""High-concurrency Keep-Alive Stdio-to-Streamable-HTTP MCP bridge for Dev Brain.

Features:
  - Persistent `http.client.HTTPConnection` / `HTTPSConnection` pool (eliminates per-call TLS/TCP overhead)
  - Concurrent `ThreadPoolExecutor` dispatch (eliminates head-of-line blocking on parallel tool calls)
  - Automatic stale-socket reconnect + bounded connect/read timeout
  - Sends `X-Dev-Brain-Cwd` and `X-Dev-Brain-Host` (unless workspace matches secret-path denylist)
    so the server automatically locks domain (`personal` | `work`) & project scope.

Configuration resolution:
  - Endpoint URL: `sys.argv[1]` -> `DEV_BRAIN_MCP_URL` -> `~/.config/dev-brain/config.json["url"]` -> `http://127.0.0.1:3440/mcp/dev-brain`
  - API Key: `DEV_BRAIN_API_KEY` -> `~/.config/dev-brain/config.json["api_key"]` -> `~/.config/dev-brain/api-key`
"""

from __future__ import annotations

import concurrent.futures
import http.client
import json
import os
import socket
import ssl
import sys
import threading
import urllib.parse
from pathlib import Path

LOCAL_SECRET_HINTS = (
    "/.secure/",
    "/secrets/",
    "/.ssh/",
    "/.gnupg/",
    "/private-vault/",
)

DEFAULT_MCP_URL = "http://127.0.0.1:3440/mcp/dev-brain"


def detect_safe_cwd() -> str:
    cwd = os.environ.get("DEV_BRAIN_CWD", "").strip() or os.getcwd()
    probe = cwd.replace("\\", "/").lower() + "/"
    if any(pat in probe for pat in LOCAL_SECRET_HINTS):
        return ""
    return cwd


def _load_json_config() -> dict:
    cfg_path = Path.home() / ".config" / "dev-brain" / "config.json"
    if not cfg_path.is_file():
        return {}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def resolve_cli_options(argv: list[str] | None = None) -> tuple[str, bool]:
    """Return `(endpoint_url, send_context_headers)` from argv, env, or ~/.config/dev-brain/config.json."""
    args = list(argv if argv is not None else sys.argv)[1:]
    send_context = True
    positional: list[str] = []
    for item in args:
        if item == "--no-context-headers":
            send_context = False
        elif item == "--context-headers":
            send_context = True
        elif item.strip():
            positional.append(item.strip())
    if positional:
        return positional[0], send_context
    env_url = os.environ.get("DEV_BRAIN_MCP_URL", "").strip()
    if env_url:
        return env_url, send_context
    cfg_url = str(_load_json_config().get("url") or "").strip()
    return cfg_url or DEFAULT_MCP_URL, send_context


def resolve_endpoint_url(argv: list[str] | None = None) -> str:
    url, _ = resolve_cli_options(argv)
    return url


def load_api_key() -> str:
    env_key = os.environ.get("DEV_BRAIN_API_KEY", "").strip()
    if env_key:
        return env_key
    cfg = _load_json_config()
    cfg_key = str(cfg.get("api_key") or "").strip()
    if cfg_key:
        return cfg_key
    for raw_file in (
        os.environ.get("DEV_BRAIN_API_KEY_FILE", "").strip(),
        str(cfg.get("api_key_file") or "").strip(),
        str(Path.home() / ".config" / "dev-brain" / "api-key"),
    ):
        if raw_file:
            key_file = Path(os.path.expanduser(raw_file))
            if key_file.is_file():
                key = key_file.read_text(encoding="utf-8", errors="replace").strip()
                if key:
                    return key
    return ""


def parse_sse_messages(body: bytes) -> list[str]:
    messages: list[str] = []
    data_lines: list[str] = []
    for raw_line in body.decode("utf-8", errors="replace").splitlines():
        line = raw_line.rstrip("\r")
        if not line:
            if data_lines:
                messages.append("\n".join(data_lines))
                data_lines = []
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        messages.append("\n".join(data_lines))
    return messages


class KeepAliveHTTPPool:
    def __init__(self, endpoint_url: str, timeout: float = 25.0) -> None:
        parsed = urllib.parse.urlsplit(endpoint_url)
        self.scheme = parsed.scheme.lower()
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or (443 if self.scheme == "https" else 80)
        self.path = parsed.path or "/"
        if parsed.query:
            self.path += "?" + parsed.query
        self.timeout = timeout
        self._ssl_ctx = ssl.create_default_context() if self.scheme == "https" else None
        self._pool: list[http.client.HTTPConnection] = []
        self._lock = threading.Lock()

    def _make_conn(self) -> http.client.HTTPConnection:
        if self.scheme == "https":
            return http.client.HTTPSConnection(
                self.host,
                self.port,
                timeout=self.timeout,
                context=self._ssl_ctx,
            )
        return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)

    def _checkout(self) -> http.client.HTTPConnection:
        with self._lock:
            if self._pool:
                return self._pool.pop()
        return self._make_conn()

    def _checkin(self, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            if len(self._pool) < 6:
                self._pool.append(conn)
                return
        try:
            conn.close()
        except Exception:
            pass

    def post(self, body: bytes, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
        last_exc: Exception | None = None
        for attempt in range(2):
            conn = self._checkout() if attempt == 0 else self._make_conn()
            try:
                conn.request("POST", self.path, body=body, headers=headers)
                resp = conn.getresponse()
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                data = resp.read()
                status = resp.status
                if resp_headers.get("connection", "").lower() == "close":
                    conn.close()
                else:
                    self._checkin(conn)
                return status, resp_headers, data
            except Exception as exc:
                last_exc = exc
                try:
                    conn.close()
                except Exception:
                    pass
        assert last_exc is not None
        raise last_exc


def main() -> int:
    endpoint_url, send_context = resolve_cli_options(sys.argv)
    timeout = float(os.environ.get("DEV_BRAIN_MCP_TIMEOUT", "25"))
    host_name = socket.gethostname().split(".")[0]
    safe_cwd = detect_safe_cwd() if send_context else ""

    pool = KeepAliveHTTPPool(endpoint_url, timeout=timeout)
    out_lock = threading.Lock()
    state_lock = threading.Lock()
    session_id: str | None = None

    def emit_raw(line_str: str) -> None:
        with out_lock:
            sys.stdout.write(line_str + "\n")
            sys.stdout.flush()

    def emit_json(obj: object) -> None:
        emit_raw(json.dumps(obj, ensure_ascii=False))

    def handle_line(line: str) -> None:
        nonlocal session_id
        try:
            payload = json.loads(line)
        except Exception as exc:
            emit_json({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Invalid JSON: {exc}"}})
            return

        req_id = payload.get("id") if isinstance(payload, dict) else None
        key = load_api_key()
        if not key:
            if req_id is not None:
                emit_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {
                            "code": -32001,
                            "message": (
                                "Dev Brain API key not found. Run `scripts/start-local.sh` or "
                                "`python3 scripts/connect-device.py --init-key --apply` to configure ~/.config/dev-brain/config.json."
                            ),
                        },
                    }
                )
            return

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "dev-brain-client/1.0",
            "Authorization": f"Bearer {key}",
            "Connection": "keep-alive",
        }
        if send_context:
            headers["X-Dev-Brain-Host"] = host_name
            if safe_cwd:
                headers["X-Dev-Brain-Cwd"] = safe_cwd
        with state_lock:
            if session_id:
                headers["Mcp-Session-Id"] = session_id

        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            status, resp_headers, resp_body = pool.post(body_bytes, headers)
            sid = resp_headers.get("mcp-session-id")
            if sid:
                with state_lock:
                    session_id = sid
            if status >= 400:
                err_txt = resp_body.decode("utf-8", errors="replace")[:400]
                if req_id is not None:
                    emit_json(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "error": {"code": -32000, "message": f"HTTP {status} from {endpoint_url}: {err_txt}"},
                        }
                    )
                return
            if status == 202 or not resp_body.strip():
                return
            ctype = resp_headers.get("content-type", "").lower()
            if "text/event-stream" in ctype:
                for msg in parse_sse_messages(resp_body):
                    msg = msg.strip()
                    if msg:
                        emit_raw(msg)
            else:
                parsed = json.loads(resp_body.decode("utf-8"))
                if isinstance(parsed, list):
                    for item in parsed:
                        emit_json(item)
                else:
                    emit_json(parsed)
        except Exception as exc:
            if req_id is not None:
                emit_json(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": f"Transport error ({endpoint_url}): {exc}"},
                    }
                )

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
        futures: list[concurrent.futures.Future[None]] = []
        for raw_line in sys.stdin:
            stripped = raw_line.strip()
            if not stripped:
                continue
            if '"initialize"' in stripped and futures:
                concurrent.futures.wait(futures)
                futures.clear()
            fut = executor.submit(handle_line, stripped)
            if '"initialize"' in stripped:
                fut.result()
            else:
                futures = [f for f in futures if not f.done()]
                futures.append(fut)
        if futures:
            concurrent.futures.wait(futures)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
