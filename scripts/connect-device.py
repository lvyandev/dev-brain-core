#!/usr/bin/env python3
"""Idempotent multi-agent client configurator for Dev Brain (`connect-device.py`).

Configures detected coding agents on the current machine (dry-run by default; pass `--apply` to write):
  - Shared config (`~/.config/dev-brain/config.json`, 0600)
  - Shared runtime bridge (`~/.local/share/dev-brain/mcp_stdio_bridge.py`, 0755)
  - Antigravity IDE / `agy` CLI (`~/.gemini/config/plugins/dev-brain`)
  - Claude Code (`~/.claude.json`, `~/.claude/CLAUDE.md`)
  - Codex (`~/.codex/config.toml`, `~/.codex/AGENTS.md`)
  - Gemini CLI (`~/.gemini/settings.json`, `~/.gemini/GEMINI.md`)
  - Cursor (`~/.cursor/mcp.json`)

Optional `--overlay <manifest.json>` (or `DEV_BRAIN_OVERLAY`) extends:
  - `default_url`, `api_key_file`, `extra_mcps`, `extra_shared_scripts`
  - `agents_md_mode` (`append` | `replace`), `agents_md_files`, `agents_md_prepend`
  - `antigravity` extra skills, plugin files, sibling plugins, and legacy cleanup

All instruction-file updates are strictly fenced inside `<!-- dev-brain:start --> ... <!-- dev-brain:end -->`
marker blocks so existing user rules and custom workflows are never overwritten.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import stat
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MCP_URL = "http://127.0.0.1:3440/mcp/dev-brain"
ALL_CLIENTS = ("antigravity", "claude", "codex", "gemini", "cursor")

DOC_MCPS = {
    "context7": ("https://mcp.context7.com/mcp", "Up-to-date library documentation and code examples (Context7)."),
    "deepwiki": ("https://mcp.deepwiki.com/mcp", "Public GitHub repository codebase structure and Q&A (DeepWiki)."),
    "microsoft-learn": ("https://learn.microsoft.com/api/mcp", "Official Microsoft / .NET / Azure documentation."),
    "cloudflare-docs": ("https://docs.mcp.cloudflare.com/mcp", "Official Cloudflare Workers / Pages / DNS documentation."),
}

MARKER_START = "<!-- dev-brain:start -->"
MARKER_END = "<!-- dev-brain:end -->"


@dataclass
class OverlayConfig:
    """Optional external overlay manifest resolved relative to its JSON file."""

    base_dir: Path = REPO_ROOT
    default_url: str = ""
    api_key_file: str = ""
    pass_url_arg: bool = False
    extra_mcps: dict[str, dict[str, Any]] = field(default_factory=dict)
    extra_shared_scripts: list[Path] = field(default_factory=list)
    agents_md_mode: str = "append"
    agents_md_files: list[Path] = field(default_factory=list)
    agents_md_prepend: str = ""
    antigravity: dict[str, Any] = field(default_factory=dict)


def _resolve_overlay_path(base_dir: Path, raw: str) -> Path:
    p = Path(os.path.expanduser(raw.strip()))
    return p if p.is_absolute() else (base_dir / p).resolve()


def load_overlay(path: str | Path | None) -> OverlayConfig:
    if not path:
        return OverlayConfig()
    fp = Path(os.path.expanduser(str(path))).resolve()
    if not fp.is_file():
        raise FileNotFoundError(f"Overlay manifest not found: {fp}")
    raw = json.loads(fp.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Overlay manifest must be a JSON object: {fp}")

    base = fp.parent
    extra_mcps: dict[str, dict[str, Any]] = {}
    for name, spec in (raw.get("extra_mcps") or {}).items():
        if isinstance(spec, dict) and str(name).strip():
            extra_mcps[str(name).strip()] = dict(spec)

    mode = str(raw.get("agents_md_mode") or "append").strip().lower()
    if mode not in ("append", "replace"):
        mode = "append"

    return OverlayConfig(
        base_dir=base,
        default_url=str(raw.get("default_url") or "").strip(),
        api_key_file=str(raw.get("api_key_file") or "").strip(),
        pass_url_arg=bool(raw.get("pass_url_arg", False)),
        extra_mcps=extra_mcps,
        extra_shared_scripts=[
            _resolve_overlay_path(base, str(p))
            for p in (raw.get("extra_shared_scripts") or [])
            if str(p).strip()
        ],
        agents_md_mode=mode,
        agents_md_files=[
            _resolve_overlay_path(base, str(p))
            for p in (raw.get("agents_md_files") or [])
            if str(p).strip()
        ],
        agents_md_prepend=str(raw.get("agents_md_prepend") or "").strip(),
        antigravity=dict(raw.get("antigravity") or {}),
    )


def backup_file(fp: Path, new_text: str | None = None) -> None:
    if not fp.is_file():
        return
    if new_text is not None:
        try:
            if fp.read_text(encoding="utf-8") == new_text:
                return
        except Exception:
            pass
    backup_dir = Path.home() / ".local" / "share" / "dev-brain" / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(backup_dir, 0o700)
    try:
        rel = fp.resolve().relative_to(Path.home().resolve())
        safe_prefix = "__".join(rel.parts)
    except ValueError:
        safe_prefix = fp.name
    safe_prefix = re.sub(r"[^A-Za-z0-9._-]+", "_", safe_prefix)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    bak = backup_dir / f"{safe_prefix}.bak-dev-brain-{stamp}"
    shutil.copy2(fp, bak)
    os.chmod(bak, 0o600)
    existing = sorted(
        backup_dir.glob(f"{safe_prefix}.bak-dev-brain-*"),
        key=lambda item: (item.stat().st_mtime, item.name),
        reverse=True,
    )
    for old in existing[3:]:
        old.unlink(missing_ok=True)


def compose_l0_markdown(overlay: OverlayConfig, extra_prepend: str = "") -> str:
    base_rules = (REPO_ROOT / "antigravity-plugin" / "rules" / "AGENTS.md").read_text(encoding="utf-8").strip()
    parts: list[str] = []
    if extra_prepend.strip():
        parts.append(extra_prepend.strip())
    if overlay.agents_md_prepend:
        parts.append(overlay.agents_md_prepend)

    extra_bodies = [p.read_text(encoding="utf-8").strip() for p in overlay.agents_md_files if p.is_file()]
    if overlay.agents_md_mode == "replace" and extra_bodies:
        parts.extend(extra_bodies)
    else:
        parts.append(base_rules)
        parts.extend(extra_bodies)
    return "\n\n".join(p for p in parts if p).strip() + "\n"


def load_authoritative_l0(overlay: OverlayConfig, extra_prepend: str = "") -> str:
    body = compose_l0_markdown(overlay, extra_prepend=extra_prepend).strip()
    return f"{MARKER_START}\n{body}\n{MARKER_END}\n"


def upsert_marker_section(existing_text: str, marker_block: str) -> str:
    text = existing_text
    if MARKER_START in text and MARKER_END in text:
        s = text.index(MARKER_START)
        e = text.index(MARKER_END) + len(MARKER_END)
        replaced = text[:s].rstrip() + "\n\n" + marker_block.strip() + "\n" + text[e:].lstrip("\n")
        return replaced.strip() + "\n"
    if not text.strip():
        return marker_block
    return text.rstrip() + "\n\n---\n\n" + marker_block


def sync_config(
    apply: bool,
    url: str | None,
    api_key: str | None,
    init_key: bool,
    overlay: OverlayConfig,
) -> tuple[str, str, str]:
    cfg_dir = Path.home() / ".config" / "dev-brain"
    cfg_path = cfg_dir / "config.json"
    existing: dict[str, object] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            existing = {}

    eff_url = (
        (url or "").strip()
        or str(existing.get("url") or "").strip()
        or overlay.default_url
        or DEFAULT_MCP_URL
    )
    eff_key = (api_key or "").strip() or str(existing.get("api_key") or "").strip()
    eff_key_file = str(existing.get("api_key_file") or "").strip() or overlay.api_key_file
    generated = False
    if not eff_key and not eff_key_file and init_key:
        eff_key = "db_" + secrets.token_hex(16)
        generated = True

    if not eff_key and not eff_key_file:
        return (
            eff_url,
            "",
            "WARNING — no API key configured (pass --api-key <KEY> or --init-key)",
        )

    payload: dict[str, object] = {**existing, "url": eff_url}
    if eff_key:
        payload["api_key"] = eff_key
    elif eff_key_file:
        payload["api_key_file"] = eff_key_file
    new_text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    if apply:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(cfg_dir, 0o700)
        backup_file(cfg_path, new_text)
        cfg_path.write_text(new_text, encoding="utf-8")
        os.chmod(cfg_path, 0o600)
        tag = "generated & saved 0600" if generated else "saved 0600"
        return eff_url, eff_key or eff_key_file, f"{tag} -> {cfg_path} (url={eff_url})"

    tag = "would generate & save" if generated else "would save"
    return eff_url, eff_key or eff_key_file, f"{tag} -> {cfg_path} (url={eff_url})"


def install_shared_bridge(apply: bool, overlay: OverlayConfig) -> tuple[Path, str]:
    shared_dir = Path.home() / ".local" / "share" / "dev-brain"
    sources = [
        REPO_ROOT / "antigravity-plugin" / "scripts" / "mcp_stdio_bridge.py",
        *overlay.extra_shared_scripts,
    ]
    missing = [str(s) for s in sources if not s.is_file()]
    if missing:
        raise FileNotFoundError(f"Missing shared script source(s): {', '.join(missing)}")
    dst = shared_dir / "mcp_stdio_bridge.py"
    if apply:
        shared_dir.mkdir(parents=True, exist_ok=True)
        for src in sources:
            out = shared_dir / src.name
            shutil.copy2(src, out)
            os.chmod(out, 0o755)
        extra_note = f" (+{len(overlay.extra_shared_scripts)} overlay scripts)" if overlay.extra_shared_scripts else ""
        return dst, f"installed bridge -> {dst}{extra_note}"
    return dst, f"would install bridge -> {dst}"


def _build_stdio_args(bridge_cmd_path: str, url: str, context_headers: bool) -> list[str]:
    args = [bridge_cmd_path]
    if not context_headers:
        args.append("--no-context-headers")
    if url:
        args.append(url)
    return args


def _extra_mcp_entry_json(spec: dict[str, Any], bridge_cmd_path: str, style: str) -> dict[str, Any]:
    transport = str(spec.get("transport") or "http").strip().lower()
    url = str(spec.get("url") or "").strip()
    if transport == "stdio_bridge":
        ctx_hdrs = bool(spec.get("context_headers", False))
        entry: dict[str, Any] = {
            "command": "python3",
            "args": _build_stdio_args(bridge_cmd_path, url, ctx_hdrs),
        }
        if style == "claude":
            entry["type"] = "stdio"
        return entry
    entry = {"url": url}
    if style == "claude":
        entry["type"] = "http"
    return entry


def _copy_skill_dir(src_skill: Path, dest_skills_root: Path) -> None:
    target = dest_skills_root / src_skill.name
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(src_skill, target)


def install_antigravity_plugin(
    *,
    include_docs: bool,
    overlay: OverlayConfig,
    eff_url: str = "",
    extra_prepend: str = "",
) -> Path:
    src_dir = REPO_ROOT / "antigravity-plugin"
    target_base = Path(os.environ.get("ANTIGRAVITY_PLUGINS_DIR", "").strip() or (Path.home() / ".gemini" / "config" / "plugins"))
    target_base.mkdir(parents=True, exist_ok=True)

    agy_ov = overlay.antigravity
    for old_name in agy_ov.get("remove_legacy_plugins") or []:
        old_dir = target_base / str(old_name).strip()
        if old_dir.is_dir():
            shutil.rmtree(old_dir)

    dest = target_base / "dev-brain"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src_dir, dest)
    (dest / "mcp_config.template.json").unlink(missing_ok=True)

    # Compose L0 AGENTS.md inside the installed plugin
    composed_rules = compose_l0_markdown(overlay, extra_prepend=extra_prepend)
    (dest / "rules").mkdir(parents=True, exist_ok=True)
    (dest / "rules" / "AGENTS.md").write_text(composed_rules, encoding="utf-8")

    # Apply overlay plugin metadata, hooks, skills, and extra files
    base_ov = overlay.base_dir
    for key, rel_dest, is_exec in (
        ("plugin_json", "plugin.json", False),
        ("hooks_json", "hooks.json", False),
        ("session_start_hook", "hooks/session_start.py", True),
    ):
        raw_src = str(agy_ov.get(key) or "").strip()
        if raw_src:
            src_fp = _resolve_overlay_path(base_ov, raw_src)
            dst_fp = dest / rel_dest
            dst_fp.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_fp, dst_fp)
            if is_exec:
                os.chmod(dst_fp, 0o755)

    skills_root = dest / "skills"
    skills_root.mkdir(parents=True, exist_ok=True)
    for raw_bundle in agy_ov.get("extra_skills_dirs") or []:
        bundle_dir = _resolve_overlay_path(base_ov, str(raw_bundle))
        if bundle_dir.is_dir():
            for child in sorted(bundle_dir.iterdir()):
                if child.is_dir() and (child / "SKILL.md").is_file():
                    _copy_skill_dir(child, skills_root)
    for raw_skill in agy_ov.get("extra_skills") or []:
        s_dir = _resolve_overlay_path(base_ov, str(raw_skill))
        if s_dir.is_dir():
            _copy_skill_dir(s_dir, skills_root)

    for item in agy_ov.get("extra_plugin_files") or []:
        if not isinstance(item, dict):
            continue
        raw_s = str(item.get("src") or "").strip()
        raw_d = str(item.get("dest") or "").strip().lstrip("/")
        if not raw_s or not raw_d or ".." in Path(raw_d).parts:
            continue
        src_fp = _resolve_overlay_path(base_ov, raw_s)
        dst_fp = dest / raw_d
        dst_fp.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_fp, dst_fp)
        if item.get("executable"):
            os.chmod(dst_fp, 0o755)

    # Generate mcp_config.json from template + overlay extra_mcps
    tpl_raw = (src_dir / "mcp_config.template.json").read_text(encoding="utf-8")
    tpl_raw = tpl_raw.replace("__PLUGIN_DIR__", str(dest))
    mcp_data = json.loads(tpl_raw)
    servers = mcp_data.setdefault("mcpServers", {})
    if not include_docs:
        servers = {k: v for k, v in servers.items() if k == "dev-brain"}
        mcp_data["mcpServers"] = servers

    plugin_bridge = str(dest / "scripts" / "mcp_stdio_bridge.py")
    if overlay.pass_url_arg and (eff_url or overlay.default_url):
        servers["dev-brain"] = {
            "command": "python3",
            "args": [plugin_bridge, eff_url or overlay.default_url],
        }
    for name, spec in overlay.extra_mcps.items():
        servers[name] = _extra_mcp_entry_json(spec, plugin_bridge, style="antigravity")

    (dest / "mcp_config.json").write_text(json.dumps(mcp_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Ensure executable permissions on plugin scripts and hooks
    for folder_name in ("scripts", "hooks"):
        folder = dest / folder_name
        if folder.is_dir():
            for fp in folder.rglob("*.py"):
                mode = fp.stat().st_mode
                os.chmod(fp, mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    # Install sibling plugins (e.g. session-handoff)
    for raw_sib in agy_ov.get("sibling_plugins") or []:
        sib_src = _resolve_overlay_path(base_ov, str(raw_sib))
        if sib_src.is_dir():
            sib_dst = target_base / sib_src.name
            if sib_dst.exists():
                shutil.rmtree(sib_dst)
            shutil.copytree(sib_src, sib_dst)

    return dest


def configure_antigravity(
    apply: bool,
    include_docs: bool,
    overlay: OverlayConfig,
    eff_url: str = "",
    extra_prepend: str = "",
) -> str:
    home = Path.home()
    custom_plugins_dir = os.environ.get("ANTIGRAVITY_PLUGINS_DIR", "").strip()
    has_agy = (
        (home / ".gemini" / "antigravity").is_dir()
        or (custom_plugins_dir and Path(custom_plugins_dir).is_dir())
        or shutil.which("agy") is not None
        or (home / ".local" / "bin" / "agy").is_file()
    )
    if not has_agy:
        return "Antigravity: skipped (not installed)"
    if not apply:
        target_base = Path(custom_plugins_dir) if custom_plugins_dir else (home / ".gemini" / "config" / "plugins")
        return f"Antigravity: would install plugin -> {target_base / 'dev-brain'}"
    dest = install_antigravity_plugin(
        include_docs=include_docs,
        overlay=overlay,
        eff_url=eff_url,
        extra_prepend=extra_prepend,
    )
    sibs = [Path(str(s)).name for s in (overlay.antigravity.get("sibling_plugins") or [])]
    extra_msg = f" + sibling({', '.join(sibs)})" if sibs else ""
    return f"Antigravity: installed `dev-brain` plugin -> {dest}{extra_msg}"


def configure_claude_code(
    apply: bool,
    bridge_path: Path,
    l0_block: str,
    include_docs: bool,
    overlay: OverlayConfig,
    eff_url: str,
) -> str:
    home = Path.home()
    claude_dir = home / ".claude"
    claude_json = home / ".claude.json"
    if not claude_json.is_file() and not claude_dir.is_dir():
        return "Claude Code: skipped (not installed)"

    data = json.loads(claude_json.read_text(encoding="utf-8")) if claude_json.is_file() else {}
    servers = data.setdefault("mcpServers", {})
    servers["dev-brain"] = {
        "type": "stdio",
        "command": "python3",
        "args": [str(bridge_path), *([eff_url] if overlay.pass_url_arg and eff_url else [])],
    }
    for name, spec in overlay.extra_mcps.items():
        servers[name] = _extra_mcp_entry_json(spec, str(bridge_path), style="claude")
    if include_docs:
        for name, (url, _) in DOC_MCPS.items():
            servers[name] = {"type": "http", "url": url}

    claude_md = claude_dir / "CLAUDE.md"
    for item in (claude_dir.iterdir() if claude_dir.is_dir() else []):
        if item.name.lower() == "claude.md":
            claude_md = item
            break

    existing_md = claude_md.read_text(encoding="utf-8") if claude_md.is_file() else ""
    new_md = upsert_marker_section(existing_md, l0_block)

    if apply:
        claude_text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        backup_file(claude_json, claude_text)
        claude_json.write_text(claude_text, encoding="utf-8")
        claude_dir.mkdir(parents=True, exist_ok=True)
        backup_file(claude_md, new_md)
        claude_md.write_text(new_md, encoding="utf-8")
        return f"Claude Code: synced MCP config in {claude_json.name} & updated {claude_md.name}"
    return f"Claude Code: would update {claude_json} & {claude_md}"


def _remove_toml_section(raw: str, header: str) -> str:
    pat = re.compile(rf"(?ms)^\[{re.escape(header)}\]\n.*?(?=^\[|\Z)")
    return pat.sub("", raw)


def configure_codex(
    apply: bool,
    bridge_path: Path,
    l0_block: str,
    include_docs: bool,
    overlay: OverlayConfig,
    eff_url: str,
) -> str:
    codex_dir = Path.home() / ".codex"
    cfg_path = codex_dir / "config.toml"
    if not codex_dir.is_dir():
        return "Codex: skipped (not installed)"

    raw = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
    managed = ["mcp_servers.dev-brain", *(f"mcp_servers.{name}" for name in overlay.extra_mcps)]
    if include_docs:
        managed.extend(f"mcp_servers.{name}" for name in DOC_MCPS)

    cleaned = raw
    for sec in managed:
        cleaned = _remove_toml_section(cleaned, sec)

    dev_args = [str(bridge_path), *([eff_url] if overlay.pass_url_arg and eff_url else [])]
    additions = [
        f'[mcp_servers.dev-brain]\ncommand = "python3"\nargs = {json.dumps(dev_args)}',
    ]
    for name, spec in overlay.extra_mcps.items():
        entry = _extra_mcp_entry_json(spec, str(bridge_path), style="codex")
        if "command" in entry:
            additions.append(
                f'[mcp_servers.{name}]\ncommand = {json.dumps(entry["command"])}\nargs = {json.dumps(entry["args"])}'
            )
        else:
            additions.append(f'[mcp_servers.{name}]\nurl = {json.dumps(entry["url"])}')
    if include_docs:
        for name, (url, _) in DOC_MCPS.items():
            additions.append(f'[mcp_servers.{name}]\nurl = "{url}"')

    prefix = cleaned.rstrip()
    new_raw = (prefix + "\n\n" if prefix else "") + "\n\n".join(additions) + "\n"

    agents_md = codex_dir / "AGENTS.md"
    existing_md = agents_md.read_text(encoding="utf-8") if agents_md.is_file() else ""
    new_md = upsert_marker_section(existing_md, l0_block)

    if apply:
        backup_file(cfg_path, new_raw)
        cfg_path.write_text(new_raw, encoding="utf-8")
        backup_file(agents_md, new_md)
        agents_md.write_text(new_md, encoding="utf-8")
        return f"Codex: synced MCPs in {cfg_path.name} & updated {agents_md.name}"
    return f"Codex: would update {cfg_path} & {agents_md}"


def configure_gemini_cli(
    apply: bool,
    bridge_path: Path,
    l0_block: str,
    include_docs: bool,
    overlay: OverlayConfig,
    eff_url: str,
) -> str:
    home = Path.home()
    gem_settings = home / ".gemini" / "settings.json"
    if not gem_settings.is_file() and shutil.which("gemini") is None:
        return "Gemini CLI: skipped (not installed)"

    data = json.loads(gem_settings.read_text(encoding="utf-8")) if gem_settings.is_file() else {}
    servers = data.setdefault("mcpServers", {})
    servers["dev-brain"] = {
        "command": "python3",
        "args": [str(bridge_path), *([eff_url] if overlay.pass_url_arg and eff_url else [])],
    }
    for name, spec in overlay.extra_mcps.items():
        servers[name] = _extra_mcp_entry_json(spec, str(bridge_path), style="gemini")
    if include_docs:
        for name, (url, _) in DOC_MCPS.items():
            servers[name] = {"url": url}

    gem_md = home / ".gemini" / "GEMINI.md"
    existing_md = gem_md.read_text(encoding="utf-8") if gem_md.is_file() else ""
    new_md = upsert_marker_section(existing_md, l0_block)

    if apply:
        gem_settings.parent.mkdir(parents=True, exist_ok=True)
        gem_text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        backup_file(gem_settings, gem_text)
        gem_settings.write_text(gem_text, encoding="utf-8")
        backup_file(gem_md, new_md)
        gem_md.write_text(new_md, encoding="utf-8")
        return f"Gemini CLI: synced MCPs in {gem_settings.name} & updated {gem_md.name}"
    return f"Gemini CLI: would update {gem_settings} & {gem_md}"


def configure_cursor(
    apply: bool,
    bridge_path: Path,
    include_docs: bool,
    overlay: OverlayConfig,
    eff_url: str,
) -> str:
    cursor_dir = Path.home() / ".cursor"
    if not cursor_dir.is_dir():
        return "Cursor: skipped (not installed)"

    cmcp = cursor_dir / "mcp.json"
    cdata = json.loads(cmcp.read_text(encoding="utf-8")) if cmcp.is_file() else {}
    cservers = cdata.setdefault("mcpServers", {})
    cservers["dev-brain"] = {
        "command": "python3",
        "args": [str(bridge_path), *([eff_url] if overlay.pass_url_arg and eff_url else [])],
    }
    for name, spec in overlay.extra_mcps.items():
        cservers[name] = _extra_mcp_entry_json(spec, str(bridge_path), style="cursor")
    if include_docs:
        for name, (url, _) in DOC_MCPS.items():
            cservers[name] = {"url": url}

    if apply:
        cmcp_text = json.dumps(cdata, ensure_ascii=False, indent=2) + "\n"
        backup_file(cmcp, cmcp_text)
        cmcp.write_text(cmcp_text, encoding="utf-8")
        return f"Cursor: connected `dev-brain` in {cmcp}"
    return f"Cursor: would update {cmcp}"


def parse_clients(raw: str) -> set[str]:
    cleaned = (raw or "all").strip().lower()
    if cleaned in ("", "all"):
        return set(ALL_CLIENTS)
    selected = {c.strip() for c in cleaned.split(",") if c.strip()}
    unknown = selected - set(ALL_CLIENTS)
    if unknown:
        raise ValueError(f"Unknown client(s): {', '.join(sorted(unknown))}. Valid: {', '.join(ALL_CLIENTS)}")
    return selected


def main() -> int:
    ap = argparse.ArgumentParser(description="Configure coding agents on this device for Dev Brain.")
    ap.add_argument("--apply", action="store_true", help="Apply changes (default is dry-run).")
    ap.add_argument("--url", default="", help=f"Dev Brain MCP endpoint URL (default: {DEFAULT_MCP_URL}).")
    ap.add_argument("--api-key", default="", help="Dev Brain API key to save in ~/.config/dev-brain/config.json.")
    ap.add_argument("--init-key", action="store_true", help="Generate a random API key if none exists yet.")
    ap.add_argument("--no-doc-mcps", action="store_true", help="Do not configure public doc MCPs (context7/deepwiki/etc.).")
    ap.add_argument("--clients", default="all", help="Comma-separated clients (antigravity,claude,codex,gemini,cursor) or 'all'.")
    ap.add_argument("--overlay", default=os.environ.get("DEV_BRAIN_OVERLAY", ""), help="Optional overlay manifest JSON path.")
    ap.add_argument("--banner", default="", help="Optional markdown banner prepended to synced instruction files.")
    ap.add_argument("--install-antigravity-only", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    try:
        overlay = load_overlay(args.overlay or None)
    except Exception as exc:
        sys.stderr.write(f"Error loading overlay: {exc}\n")
        return 2

    include_docs = not args.no_doc_mcps

    if args.install_antigravity_only:
        dest = install_antigravity_plugin(
            include_docs=include_docs,
            overlay=overlay,
            eff_url=args.url or overlay.default_url,
            extra_prepend=args.banner,
        )
        print(f"Installed Dev Brain Antigravity plugin into {dest}")
        return 0

    try:
        clients = parse_clients(args.clients)
    except ValueError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 2

    l0_block = load_authoritative_l0(overlay, extra_prepend=args.banner)

    report: list[str] = []
    eff_url, _, cfg_msg = sync_config(args.apply, args.url or None, args.api_key or None, args.init_key, overlay)
    report.append("Config: " + cfg_msg)
    bridge_dst, br_msg = install_shared_bridge(args.apply, overlay)
    report.append("Shared Bridge: " + br_msg)

    if "antigravity" in clients:
        report.append(configure_antigravity(args.apply, include_docs, overlay, eff_url=eff_url, extra_prepend=args.banner))
    if "claude" in clients:
        report.append(configure_claude_code(args.apply, bridge_dst, l0_block, include_docs, overlay, eff_url))
    if "codex" in clients:
        report.append(configure_codex(args.apply, bridge_dst, l0_block, include_docs, overlay, eff_url))
    if "gemini" in clients:
        report.append(configure_gemini_cli(args.apply, bridge_dst, l0_block, include_docs, overlay, eff_url))
    if "cursor" in clients:
        report.append(configure_cursor(args.apply, bridge_dst, include_docs, overlay, eff_url))

    mode = "APPLIED" if args.apply else "DRY-RUN"
    print(f"=== Dev-Brain Device Setup ({mode}) ===")
    for line in report:
        print(" -", line)
    if not args.apply:
        print("Tip: re-run with `--apply` to write changes.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
