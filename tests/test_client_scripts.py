#!/usr/bin/env python3
"""Integration tests for OSS client bridge, SessionStart hook, connect-device.py, and backup.py."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = REPO_ROOT / "server"
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from dev_mcp_server import ApiKeyVerifier, DevMCPApp, KBStore, MemoryStore, ProjectRegistry, make_handler

BRIDGE_SCRIPT = REPO_ROOT / "antigravity-plugin" / "scripts" / "mcp_stdio_bridge.py"
HOOK_SCRIPT = REPO_ROOT / "antigravity-plugin" / "hooks" / "session_start.py"
CONNECT_SCRIPT = REPO_ROOT / "scripts" / "connect-device.py"
BACKUP_SCRIPT = REPO_ROOT / "server" / "backup.py"


class TestClientScriptsAndBackup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        kb_dir = self.root / "kb"
        (kb_dir / "rules").mkdir(parents=True)
        (kb_dir / "docs" / "infrastructure").mkdir(parents=True)
        (kb_dir / "skills" / "example-sop").mkdir(parents=True)
        (kb_dir / "rules" / "AGENTS.md").write_text("# L0 Baseline\n\nVerify via readback.\n", encoding="utf-8")
        (kb_dir / "docs" / "infrastructure" / "getting-started.md").write_text("# Getting Started\n", encoding="utf-8")
        (kb_dir / "skills" / "example-sop" / "SKILL.md").write_text(
            "---\nname: example-sop\ndescription: Example SOP skill.\n---\n\n# Example SOP\n",
            encoding="utf-8",
        )

        self.mem = MemoryStore(str(self.root / "data" / "dev_memory.db"))
        self.registry = ProjectRegistry(str(self.root / "data" / "project_registry.json"))
        self.kb = KBStore(str(kb_dir), str(self.root / "data" / "dev_kb.db"), registry=self.registry)
        self.api_key = "db_test_key_0123456789abcdef"
        self.verifier = ApiKeyVerifier(
            auth_mode="static",
            static_tokens={self.api_key},
        )
        self.app = DevMCPApp(self.mem, self.kb, self.registry, self.verifier, panel_mode="loopback")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.app))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        self.fake_home = self.root / "home"
        self.fake_home.mkdir()
        self.ws_dir = self.fake_home / "Workspace" / "demo-app"
        self.ws_dir.mkdir(parents=True)
        self.secret_dir = self.fake_home / ".secure" / "secrets"
        self.secret_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _write_home_config(self, url: str | None = None, api_key: str | None = None) -> None:
        cfg_dir = self.fake_home / ".config" / "dev-brain"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        payload = {}
        if url is not None:
            payload["url"] = url
        if api_key is not None:
            payload["api_key"] = api_key
        (cfg_dir / "config.json").write_text(json.dumps(payload), encoding="utf-8")

    def _base_env(self) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("DEV_BRAIN_") and k != "ANTIGRAVITY_PLUGINS_DIR"}
        env["HOME"] = str(self.fake_home)
        return env

    def test_mcp_stdio_bridge_end_to_end(self) -> None:
        mcp_url = f"http://127.0.0.1:{self.port}/mcp/dev-brain"
        self._write_home_config(url=mcp_url, api_key=self.api_key)

        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "memory_write",
                    "arguments": {"project_id": "work/demo-app", "content": "Demo app runs on port 8080."},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "memory_search", "arguments": {"query": "8080"}},
            },
        ]
        by_id: dict[int, dict] = {}
        proc = subprocess.Popen(
            [sys.executable, str(BRIDGE_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(self.ws_dir),
            env=self._base_env(),
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            for req in requests:
                proc.stdin.write(json.dumps(req) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                self.assertTrue(line.strip(), f"Expected JSON-RPC reply for id={req['id']}")
                reply = json.loads(line)
                by_id[reply["id"]] = reply
            proc.stdin.close()
            proc.wait(timeout=10)
            self.assertEqual(proc.returncode, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()

        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "dev-brain")
        tool_names = [t["name"] for t in by_id[2]["result"]["tools"]]
        self.assertIn("brain_bootstrap", tool_names)
        self.assertIn("kb_read", tool_names)

        write_res = json.loads(by_id[3]["result"]["content"][0]["text"])
        self.assertEqual(write_res["domain"], "work")
        self.assertEqual(write_res["project_id"], "work/demo-app")

        search_res = json.loads(by_id[4]["result"]["content"][0]["text"])
        self.assertEqual(len(search_res), 1)
        self.assertIn("8080", search_res[0]["content"])

        # Secret CWD is suppressed by bridge (X-Dev-Brain-Cwd omitted -> no secret isolation error)
        sec_req = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "brain_bootstrap", "arguments": {}}}
        proc_sec = subprocess.run(
            [sys.executable, str(BRIDGE_SCRIPT)],
            input=json.dumps(sec_req) + "\n",
            text=True,
            capture_output=True,
            cwd=str(self.secret_dir),
            env=self._base_env(),
            timeout=10,
            check=True,
        )
        sec_reply = json.loads(proc_sec.stdout.strip())
        sec_boot = json.loads(sec_reply["result"]["content"][0]["text"])
        self.assertIsNone(sec_boot["resolved_scope"]["project_id"])

        # Missing API key returns clear -32001 JSON-RPC error
        empty_home = self.root / "empty_home"
        empty_home.mkdir()
        env_nokey = self._base_env()
        env_nokey["HOME"] = str(empty_home)
        proc_nokey = subprocess.run(
            [sys.executable, str(BRIDGE_SCRIPT)],
            input=json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}}) + "\n",
            text=True,
            capture_output=True,
            env=env_nokey,
            timeout=10,
            check=True,
        )
        err_reply = json.loads(proc_nokey.stdout.strip())
        self.assertEqual(err_reply["error"]["code"], -32001)

    def test_session_start_hook_normal_secret_and_unreachable(self) -> None:
        mcp_url = f"http://127.0.0.1:{self.port}/mcp/dev-brain"
        self._write_home_config(url=mcp_url, api_key=self.api_key)

        # 1. Normal workspace injects <dev-brain-session-brief>
        p1 = subprocess.run(
            [sys.executable, str(HOOK_SCRIPT)],
            input=json.dumps({"workspacePaths": [str(self.ws_dir)]}),
            text=True,
            capture_output=True,
            env=self._base_env(),
            timeout=10,
            check=True,
        )
        out1 = json.loads(p1.stdout)
        sys_msg = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<dev-brain-session-brief>", sys_msg)
        self.assertIn("work/demo-app", sys_msg)

        # 2. Secret path returns {}
        p2 = subprocess.run(
            [sys.executable, str(HOOK_SCRIPT)],
            input=json.dumps({"workspacePaths": [str(self.secret_dir)]}),
            text=True,
            capture_output=True,
            env=self._base_env(),
            timeout=10,
            check=True,
        )
        self.assertEqual(json.loads(p2.stdout), {})

        # 3. Unreachable server fails silently with {}
        env_down = self._base_env()
        env_down["DEV_BRAIN_MCP_URL"] = "http://127.0.0.1:1/mcp/dev-brain"
        p3 = subprocess.run(
            [sys.executable, str(HOOK_SCRIPT)],
            input=json.dumps({"workspacePaths": [str(self.ws_dir)]}),
            text=True,
            capture_output=True,
            env=env_down,
            timeout=10,
            check=True,
        )
        self.assertEqual(json.loads(p3.stdout), {})

    def test_connect_device_dry_run_apply_and_idempotency(self) -> None:
        # Prepare fake client directories and pre-existing user configs
        (self.fake_home / ".gemini" / "antigravity").mkdir(parents=True)
        (self.fake_home / ".gemini" / "settings.json").write_text(
            json.dumps({"theme": "dark"}) + "\n", encoding="utf-8"
        )
        (self.fake_home / ".gemini" / "GEMINI.md").write_text("# My Gemini Rules\nKeep me.\n", encoding="utf-8")

        (self.fake_home / ".claude").mkdir(parents=True)
        (self.fake_home / ".claude.json").write_text(
            json.dumps({"mcpServers": {"custom-tool": {"command": "echo"}}}) + "\n", encoding="utf-8"
        )
        (self.fake_home / ".claude" / "CLAUDE.md").write_text("# User Claude Rules\nDo not delete.\n", encoding="utf-8")

        (self.fake_home / ".codex").mkdir(parents=True)
        (self.fake_home / ".codex" / "config.toml").write_text(
            '[mcp_servers.existing]\nurl = "https://example.com/mcp"\n', encoding="utf-8"
        )
        (self.fake_home / ".codex" / "AGENTS.md").write_text("# User Codex Rules\nStay intact.\n", encoding="utf-8")

        (self.fake_home / ".cursor").mkdir(parents=True)
        (self.fake_home / ".cursor" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"other": {"command": "true"}}}) + "\n", encoding="utf-8"
        )

        # 1. Dry-run makes zero writes
        dry = subprocess.run(
            [sys.executable, str(CONNECT_SCRIPT), "--init-key"],
            text=True,
            capture_output=True,
            env=self._base_env(),
            timeout=15,
            check=True,
        )
        self.assertIn("DRY-RUN", dry.stdout)
        self.assertFalse((self.fake_home / ".config" / "dev-brain" / "config.json").exists())

        # 2. Apply creates config, shared bridge, plugin, and updates all clients preserving existing rules
        target_url = f"http://127.0.0.1:{self.port}/mcp/dev-brain"
        apply1 = subprocess.run(
            [sys.executable, str(CONNECT_SCRIPT), "--apply", "--url", target_url, "--init-key"],
            text=True,
            capture_output=True,
            env=self._base_env(),
            timeout=20,
            check=True,
        )
        self.assertIn("APPLIED", apply1.stdout)

        cfg_path = self.fake_home / ".config" / "dev-brain" / "config.json"
        self.assertTrue(cfg_path.is_file())
        self.assertEqual(stat.S_IMODE(cfg_path.stat().st_mode), 0o600)
        cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg_data["url"], target_url)
        self.assertTrue(cfg_data["api_key"].startswith("db_"))

        bridge_dst = self.fake_home / ".local" / "share" / "dev-brain" / "mcp_stdio_bridge.py"
        self.assertTrue(bridge_dst.is_file())
        self.assertTrue(os.access(bridge_dst, os.X_OK))

        agy_plugin = self.fake_home / ".gemini" / "config" / "plugins" / "dev-brain"
        agy_mcp = json.loads((agy_plugin / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("dev-brain", agy_mcp["mcpServers"])
        self.assertNotIn("__PLUGIN_DIR__", json.dumps(agy_mcp))

        claude_json = json.loads((self.fake_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("custom-tool", claude_json["mcpServers"])
        self.assertIn("dev-brain", claude_json["mcpServers"])
        self.assertIn("context7", claude_json["mcpServers"])

        claude_md = (self.fake_home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("# User Claude Rules", claude_md)
        self.assertIn("<!-- dev-brain:start -->", claude_md)

        gem_settings = json.loads((self.fake_home / ".gemini" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(gem_settings["theme"], "dark")
        self.assertIn("dev-brain", gem_settings["mcpServers"])
        gem_md = (self.fake_home / ".gemini" / "GEMINI.md").read_text(encoding="utf-8")
        self.assertIn("# My Gemini Rules", gem_md)
        self.assertIn("<!-- dev-brain:start -->", gem_md)

        codex_toml = (self.fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.existing]", codex_toml)
        self.assertIn("[mcp_servers.dev-brain]", codex_toml)
        codex_md = (self.fake_home / ".codex" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("# User Codex Rules", codex_md)
        self.assertIn("<!-- dev-brain:start -->", codex_md)

        cursor_json = json.loads((self.fake_home / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
        self.assertIn("other", cursor_json["mcpServers"])
        self.assertIn("dev-brain", cursor_json["mcpServers"])

        # 3. Re-running --apply is idempotent (no duplicate marker blocks or lost rules)
        backup_dir = self.fake_home / ".local" / "share" / "dev-brain" / "backups"
        bak_count_before = len(list(backup_dir.glob("*")))
        subprocess.run(
            [sys.executable, str(CONNECT_SCRIPT), "--apply", "--url", target_url],
            text=True,
            capture_output=True,
            env=self._base_env(),
            timeout=20,
            check=True,
        )
        bak_count_after = len(list(backup_dir.glob("*")))
        self.assertEqual(bak_count_before, bak_count_after)

        claude_md_2 = (self.fake_home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertEqual(claude_md_2.count("<!-- dev-brain:start -->"), 1)
        self.assertIn("Do not delete.", claude_md_2)

    def test_backup_script_creates_verified_archive(self) -> None:
        self.mem.write_memory("shared", "Backup test entry.", domain="personal")
        out_dir = self.root / "backups"
        proc = subprocess.run(
            [
                sys.executable,
                str(BACKUP_SCRIPT),
                "--data-dir",
                str(self.root / "data"),
                "--kb-dir",
                str(self.root / "kb"),
                "--out-dir",
                str(out_dir),
                "--keep",
                "2",
            ],
            text=True,
            capture_output=True,
            timeout=15,
            check=True,
        )
        self.assertIn("OK backup=", proc.stdout)
        latest = out_dir / "latest.tar.gz"
        self.assertTrue(latest.is_symlink())
        target = latest.resolve()
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        with tarfile.open(target, "r:gz") as tf:
            names = set(tf.getnames())
        self.assertIn("data/dev_memory.db", names)
        self.assertIn("data/dev_kb.db", names)
        self.assertIn("data/project_registry.json", names)
        self.assertIn("kb/rules/AGENTS.md", names)

    def test_bridge_api_key_file_and_no_context_headers(self) -> None:
        key_file = self.fake_home / ".config" / "custom-key"
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text(self.api_key + "\n", encoding="utf-8")
        cfg_dir = self.fake_home / ".config" / "dev-brain"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "config.json").write_text(
            json.dumps({"url": f"http://127.0.0.1:{self.port}/mcp/dev-brain", "api_key_file": "~/.config/custom-key"}),
            encoding="utf-8",
        )

        # 1. With --no-context-headers inside Workspace/demo-app, server sees no X-Dev-Brain-Cwd
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "brain_bootstrap", "arguments": {}}}
        proc = subprocess.run(
            [sys.executable, str(BRIDGE_SCRIPT), "--no-context-headers", f"http://127.0.0.1:{self.port}/mcp/dev-brain"],
            input=json.dumps(req) + "\n",
            text=True,
            capture_output=True,
            cwd=str(self.ws_dir),
            env=self._base_env(),
            timeout=10,
            check=True,
        )
        reply = json.loads(proc.stdout.strip())
        boot = json.loads(reply["result"]["content"][0]["text"])
        self.assertIsNone(boot["resolved_scope"]["project_id"])

        # 2. SessionStart hook also reads api_key_file cleanly
        hook_proc = subprocess.run(
            [sys.executable, str(HOOK_SCRIPT)],
            input=json.dumps({"workspacePaths": [str(self.ws_dir)]}),
            text=True,
            capture_output=True,
            env=self._base_env(),
            timeout=10,
            check=True,
        )
        hook_out = json.loads(hook_proc.stdout)
        self.assertIn("work/demo-app", hook_out["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_connect_device_and_installer_with_overlay(self) -> None:
        (self.fake_home / ".gemini" / "antigravity").mkdir(parents=True)
        (self.fake_home / ".claude").mkdir(parents=True)
        (self.fake_home / ".claude.json").write_text('{"mcpServers":{}}\n', encoding="utf-8")
        (self.fake_home / ".codex").mkdir(parents=True)
        (self.fake_home / ".gemini" / "settings.json").write_text("{}\n", encoding="utf-8")
        (self.fake_home / ".cursor").mkdir(parents=True)

        key_file = self.fake_home / ".config" / "overlay-key"
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text("ov_test_key_999\n", encoding="utf-8")

        ov_dir = self.root / "overlay_bundle"
        (ov_dir / "skills" / "custom-ops").mkdir(parents=True)
        (ov_dir / "skills" / "custom-ops" / "SKILL.md").write_text("---\nname: custom-ops\ndescription: Custom SOP.\n---\n", encoding="utf-8")
        (ov_dir / "agents").mkdir(parents=True)
        (ov_dir / "agents" / "helper-worker.md").write_text("# Helper Worker\n", encoding="utf-8")
        (ov_dir / "scripts").mkdir(parents=True)
        (ov_dir / "scripts" / "extra_tool.py").write_text("#!/usr/bin/env python3\nprint('ok')\n", encoding="utf-8")
        (ov_dir / "sibling-plugin").mkdir(parents=True)
        (ov_dir / "sibling-plugin" / "plugin.json").write_text('{"name":"sibling-plugin"}\n', encoding="utf-8")
        (ov_dir / "EXTRA_AGENTS.md").write_text("## Overlay Rules\nUse overlay conventions.\n", encoding="utf-8")

        manifest = ov_dir / "overlay.json"
        manifest.write_text(
            json.dumps(
                {
                    "default_url": f"http://127.0.0.1:{self.port}/mcp/dev-brain",
                    "api_key_file": "~/.config/overlay-key",
                    "pass_url_arg": True,
                    "extra_mcps": {
                        "extra-search": {
                            "transport": "stdio_bridge",
                            "url": f"http://127.0.0.1:{self.port}/mcp/search",
                            "context_headers": False,
                        },
                        "extra-http": {
                            "transport": "http",
                            "url": "https://example.invalid/mcp",
                        },
                    },
                    "extra_shared_scripts": ["scripts/extra_tool.py"],
                    "agents_md_mode": "append",
                    "agents_md_prepend": "> **Host Banner**: Test-Mac",
                    "agents_md_files": ["EXTRA_AGENTS.md"],
                    "antigravity": {
                        "extra_skills": ["skills/custom-ops"],
                        "extra_plugin_files": [
                            {"src": "agents/helper-worker.md", "dest": "agents/helper-worker.md"},
                        ],
                        "sibling_plugins": ["sibling-plugin"],
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        subprocess.run(
            [sys.executable, str(CONNECT_SCRIPT), "--apply", "--overlay", str(manifest)],
            text=True,
            capture_output=True,
            env=self._base_env(),
            timeout=20,
            check=True,
        )

        cfg = json.loads((self.fake_home / ".config" / "dev-brain" / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["api_key_file"], "~/.config/overlay-key")
        self.assertNotIn("api_key", cfg)

        extra_shared = self.fake_home / ".local" / "share" / "dev-brain" / "extra_tool.py"
        self.assertTrue(extra_shared.is_file())
        self.assertTrue(os.access(extra_shared, os.X_OK))

        agy_base = self.fake_home / ".gemini" / "config" / "plugins"
        agy_dev = agy_base / "dev-brain"
        self.assertTrue((agy_dev / "skills" / "custom-ops" / "SKILL.md").is_file())
        self.assertTrue((agy_dev / "agents" / "helper-worker.md").is_file())
        self.assertTrue((agy_base / "sibling-plugin" / "plugin.json").is_file())
        agy_rules = (agy_dev / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("Test-Mac", agy_rules)
        self.assertIn("Use overlay conventions.", agy_rules)
        agy_mcp = json.loads((agy_dev / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("extra-search", agy_mcp["mcpServers"])
        self.assertIn("--no-context-headers", agy_mcp["mcpServers"]["extra-search"]["args"])
        self.assertIn("extra-http", agy_mcp["mcpServers"])

        claude_json = json.loads((self.fake_home / ".claude.json").read_text(encoding="utf-8"))
        self.assertIn("extra-search", claude_json["mcpServers"])
        self.assertIn("extra-http", claude_json["mcpServers"])
        claude_md = (self.fake_home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("Test-Mac", claude_md)
        self.assertIn("Use overlay conventions.", claude_md)

        codex_toml = (self.fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.extra-search]", codex_toml)
        self.assertIn("[mcp_servers.extra-http]", codex_toml)

        # Standalone install-antigravity-plugin.sh with --overlay --no-doc-mcps
        installer = REPO_ROOT / "scripts" / "install-antigravity-plugin.sh"
        subprocess.run(
            ["bash", str(installer), "--overlay", str(manifest), "--no-doc-mcps"],
            text=True,
            capture_output=True,
            env=self._base_env(),
            timeout=15,
            check=True,
        )
        agy_mcp_nodoc = json.loads((agy_dev / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("dev-brain", agy_mcp_nodoc["mcpServers"])
        self.assertIn("extra-search", agy_mcp_nodoc["mcpServers"])
        self.assertNotIn("docs-context7", agy_mcp_nodoc["mcpServers"])


if __name__ == "__main__":
    unittest.main()
