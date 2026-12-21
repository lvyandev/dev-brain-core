#!/usr/bin/env python3
"""Standalone lightweight Streamable HTTP MCP server & Web Console backend for cross-device dev-brain.

Key capabilities:
  - Dual-environment strict isolation (`domain = 'personal' | 'work'`) + secret-path fail-closed denylist:
    - `personal`: `global` (user), `shared`, and registered personal repos
    - `work`: workspace repos (`~/Workspace/...` -> `work/<repo>`) strictly separated from `personal` & Git/KB
    - `local-isolated`: fail-closed block for credential/vault/OS-secret paths (`/.secure/`, `/secrets/`, etc.)
  - Authoritative ProjectRegistry resolving client `cwd` / `project_id` with cross-domain guardrails
  - Zero cross-domain or cross-project overlay pollution on `kb_read` / `skill_get` / `memory_search` / `auto-recall`
  - Full lifecycle CRUD: in-place `memory_update` / restore, domain-scoped `user_profile`, `note_upsert`, inline KB save & rollback
  - Loopback `/internal/auto-recall` (<5ms) & built-in Web Console (`/panel`)

Zero external dependencies: Python 3.11+ standard library + SQLite FTS5.
"""

from __future__ import annotations

import contextlib
import difflib
import errno
import hashlib
import json
import os
import re
import resource
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from panel_ui import (
    BRIDGE_SHIM_JS,
    PANEL_CSS,
    PANEL_ICON_SVG,
    PANEL_JS,
    render_bridge_shim_js,
    render_panel_html,
    render_panel_login_html,
)

PROTOCOL_VERSION = "2025-03-26"
SERVER_VERSION = "1.0.0"

CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
ASCII_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9._:/#-]*", re.I)

CJK_STOP_BIGRAMS = {
    "请问", "帮我", "看看", "怎么", "如何", "什么", "为什", "么没", "一下", "现在",
    "这个", "那个", "可以", "需要", "我们", "你们", "问题", "是不", "不是", "有没",
    "没有", "如果", "因为", "所以", "但是", "然后", "已经", "还是", "或者", "以及",
    "进行", "使用", "一个", "一些", "当前", "查看", "检查", "确认", "处理", "里边",
}

DEFAULT_PASSWORD_PLACEHOLDERS = (
    "vault", "redacted", "<", "${", "*", "none", "null", "empty", "string", "bool",
    "boolean", "int", "number", "required", "optional", "hidden", "masked",
    "无", "暂无", "见 vault", "托管", "stored",
)


def _build_password_literal_pattern(extra_placeholders: tuple[str, ...] = ()) -> re.Pattern[str]:
    escaped = [r"见\s*vault" if w == "见 vault" else re.escape(w) for w in (*DEFAULT_PASSWORD_PLACEHOLDERS, *extra_placeholders) if w]
    alt = "|".join(escaped)
    return re.compile(
        rf"(?i)(?:password|passwd|pwd|登录密码|测试密码|密码)\s*[:=：]\s*(?!(?:{alt})\b)[^\s'\"`<>()（）,，;；]{{6,}}"
    )


SECRET_PATTERNS = [
    ("openai/api sk- key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("github token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("github pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("tavily key", re.compile(r"\btvly-[A-Za-z0-9_-]{16,}")),
    ("xai key", re.compile(r"\bxai-[A-Za-z0-9_-]{16,}")),
    ("private key block", re.compile(r"BEGIN (?:RSA |OPENSSH |EC |DSA )?PRIVATE KEY")),
    ("raw bearer token", re.compile(r"Bearer\s+(?!<|\$|\{)[A-Za-z0-9._-]{24,}")),
    ("bot token", re.compile(r"\b\d{8,11}:[A-Za-z0-9_-]{30,}\b")),
    ("plaintext password literal", _build_password_literal_pattern()),
]

VALID_CATEGORIES = {
    "PROJECT_RULES",
    "ARCHITECTURE",
    "CONSTRAINTS",
    "CONFIG_VALUES",
    "NAMING",
    "TROUBLESHOOTING",
    "DECISION",
}

ALLOWED_WRITE_PREFIXES = ("rules/", "docs/infrastructure/", "skills/")

LEGACY_COMPANY_ISOLATED_PATTERNS = {
    "/workspace/",
    "/ideaprojects/",
    "/work-company/",
    "/company/",
    "/corp/",
}

DEFAULT_ISOLATED_PATTERNS = [
    "/.secure/",
    "/secrets/",
    "/.ssh/",
    "/.gnupg/",
    "/private-vault/",
]


def build_work_root_regexes(roots_raw: str | None = None) -> tuple[re.Pattern[str], re.Pattern[str]]:
    raw = roots_raw if roots_raw is not None else os.environ.get("DEV_BRAIN_WORK_ROOTS", "workspace,ideaprojects,work-company")
    roots = [re.escape(r.strip().strip("/").lower()) for r in raw.split(",") if r.strip().strip("/")]
    if not roots:
        roots = ["workspace", "ideaprojects", "work-company"]
    joined = "|".join(roots)
    return (
        re.compile(rf"(?:^|/)(?:{joined})/([^/]+)", re.I),
        re.compile(rf"(?:^|/)(?:{joined})/?$", re.I),
    )


WORK_ROOT_SUBDIR_RE, WORK_ROOT_BARE_RE = build_work_root_regexes()

DEFAULT_WORK_PROJECTS = [
    {
        "project_id": "work/shared",
        "domain": "work",
        "label": "Work Shared Baseline (work/shared)",
        "patterns": ["work/shared", "work/work-shared", "work/global", "work-shared"],
        "doc_patterns": [],
        "inherits_infra": False,
    },
]


def _pattern_matches_path(pat: str, norm_target: str) -> bool:
    """Match a project pattern cleanly on path segment boundaries."""
    p_clean = pat.strip().replace("\\", "/").lower().rstrip("/")
    if not p_clean or not norm_target:
        return False
    idx = norm_target.find(p_clean)
    while idx != -1:
        before_ok = idx == 0 or norm_target[idx - 1] in ("/", ":", "\\") or p_clean.startswith("/")
        after_pos = idx + len(p_clean)
        after_ok = after_pos == len(norm_target) or norm_target[after_pos] == "/"
        if before_ok and after_ok:
            return True
        idx = norm_target.find(p_clean, idx + 1)
    return False


def infer_domain_for_project_id(project_id: str | None) -> str:
    low = (project_id or "").strip().lower()
    if low.startswith("work/") or low in ("work-shared", "work-global"):
        return "work"
    return "personal"


DEFAULT_PROJECTS = [
    {
        "project_id": "shared",
        "domain": "personal",
        "label": "Personal Shared Baseline (shared)",
        "patterns": ["shared", "shared-infra", "default"],
        "doc_patterns": [],
        "inherits_infra": True,
    },
]

DEFAULT_DOC_PATTERNS_BY_ID = {p["project_id"]: list(p.get("doc_patterns", [])) for p in DEFAULT_PROJECTS}


def now_ms() -> int:
    return int(time.time() * 1000)


def utc_date_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def get_rss_bytes() -> int:
    ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports bytes; Linux reports kilobytes
    return int(ru if sys.platform == "darwin" else ru * 1024)


def normalize_content(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip())


def content_hash(text: str) -> str:
    return hashlib.sha256(normalize_content(text).encode("utf-8")).hexdigest()


def check_secret(
    text: str,
    patterns: list[tuple[str, re.Pattern[str]]] | tuple[tuple[str, re.Pattern[str]], ...] | None = None,
) -> str | None:
    for label, pat in (patterns if patterns is not None else SECRET_PATTERNS):
        if pat.search(text):
            return label
    return None


CJK_PARTICLES = set("的了着吗呢吧啊呀哦哈")

# Lightweight domain synonym groups for query-time FTS broad expansion
DOMAIN_SYNONYM_GROUPS: list[tuple[str, ...]] = [
    ("proxy", "代理", "http_proxy", "https_proxy", "socks"),
    ("backup", "备份", "snapshot", "快照", "灾备"),
    ("panel", "面板", "console", "控制台", "ui"),
    ("nginx", "caddy", "反代", "reverse-proxy", "ingress"),
    ("docker", "container", "容器", "compose", "dockerfile"),
    ("secret", "vault", "密钥", "凭据", "token"),
    ("auth", "login", "鉴权", "认证", "oauth"),
    ("db", "database", "sqlite", "postgres", "数据库"),
]

LOW_SIGNAL_EXACT = {
    "hi", "hello", "hey", "ok", "okay", "yes", "no", "go", "continue", "proceed",
    "jixu", "jx", "thanks", "thx", "good", "nice", "done", "next",
    "你好", "您好", "在吗", "继续", "继续吧", "继续开发", "推进", "好的", "好", "行",
    "可以", "确认", "确定", "执行", "开始", "谢谢", "收到", "明白", "看看", "帮我看看",
    "再看看", "检查一下", "试一下", "再来", "没问题",
}

DEFAULT_PERSONAL_CWD_DENY_TERMS = (
    "个人", "私密", "简历", "薪资", "报销", "工资", "合同", "汇报", "private", "resume", "salary",
)
DEFAULT_DEV_CWD_DIR_NAMES = ("projects", "src", "code", "repos", "dev", "github", "dev-brain")


def build_personal_cwd_deny_regex(extra_terms: tuple[str, ...] = ()) -> re.Pattern[str]:
    terms = [re.escape(t.strip()) for t in (*DEFAULT_PERSONAL_CWD_DENY_TERMS, *extra_terms) if t and t.strip()]
    alt = "|".join(terms)
    return re.compile(
        rf"/(?:desktop|documents|downloads|pictures|movies|music|library|applications)/|{alt}",
        re.I,
    )


def build_dev_cwd_allow_regex(extra_prefixes: tuple[str, ...] = ()) -> re.Pattern[str]:
    dirs = [re.escape(d.strip().strip("/")) for d in (*DEFAULT_DEV_CWD_DIR_NAMES, *extra_prefixes) if d and d.strip("/")]
    joined = "|".join(dirs)
    return re.compile(
        rf"^(?:/opt/|/root/|/srv/|/var/www/|/users/[^/]+/(?:{joined})(?:/|$)|/home/[^/]+/(?:{joined})(?:/|$))",
        re.I,
    )


PERSONAL_CWD_DENY_RE = build_personal_cwd_deny_regex()
DEV_CWD_ALLOW_RE = build_dev_cwd_allow_regex()


def sanitize_unregistered_cwd(
    cwd: str,
    *,
    allow_re: re.Pattern[str] = DEV_CWD_ALLOW_RE,
    deny_re: re.Pattern[str] = PERSONAL_CWD_DENY_RE,
) -> str:
    """Only keep unregistered cwd hints under explicit dev roots; redact personal dirs like Desktop."""
    clean = (cwd or "").strip().replace("\\", "/")[:120]
    if not clean:
        return ""
    if deny_re.search(clean):
        return ""
    if allow_re.search(clean):
        return clean
    return ""


@dataclass
class ServerOverrides:
    """Optional external override configuration loaded from `DEV_BRAIN_EXT_CONFIG`."""

    default_shared_project_id: str = "shared"
    default_shared_label: str = ""
    default_shared_aliases: tuple[str, ...] = ("shared", "shared-infra", "default")
    default_work_shared_project_id: str = "work/shared"
    default_work_shared_label: str = ""
    default_work_shared_aliases: tuple[str, ...] = ("work/shared", "work/global", "work-global", "work-shared")
    default_projects: list[dict[str, Any]] | None = None
    default_work_projects: list[dict[str, Any]] | None = None
    extra_isolated_patterns: tuple[str, ...] = ()
    extra_legacy_company_patterns: tuple[str, ...] = ()
    extra_domain_synonym_groups: tuple[tuple[str, ...], ...] = ()
    extra_secret_patterns: tuple[tuple[str, re.Pattern[str]], ...] = ()
    extra_password_placeholder_words: tuple[str, ...] = ()
    extra_dev_cwd_prefixes: tuple[str, ...] = ()
    extra_personal_cwd_deny_terms: tuple[str, ...] = ()
    auth_mode: str = ""
    verify_url: str = ""
    caller_keys_path: str = ""
    panel_mode: str = ""
    work_roots: str = ""
    panel_bridge_envelope: str = "devBrain"
    panel_brand_title: str = "开发大脑"
    panel_footer_note: str = ""
    secret_patterns: tuple[tuple[str, re.Pattern[str]], ...] = field(init=False)
    synonym_groups: tuple[tuple[str, ...], ...] = field(init=False)
    personal_cwd_deny_re: re.Pattern[str] = field(init=False)
    dev_cwd_allow_re: re.Pattern[str] = field(init=False)
    shared_aliases_set: frozenset[str] = field(init=False)
    work_shared_aliases_set: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        self.default_shared_project_id = (self.default_shared_project_id or "shared").strip() or "shared"
        if not self.default_shared_label:
            self.default_shared_label = f"Personal Shared Baseline ({self.default_shared_project_id})"
        self.default_work_shared_project_id = (self.default_work_shared_project_id or "work/shared").strip() or "work/shared"
        if not self.default_work_shared_label:
            self.default_work_shared_label = f"Work Shared Baseline ({self.default_work_shared_project_id})"

        self.shared_aliases_set = frozenset(
            {self.default_shared_project_id.lower(), *(a.strip().lower() for a in self.default_shared_aliases if a.strip())}
        )
        self.work_shared_aliases_set = frozenset(
            {self.default_work_shared_project_id.lower(), *(a.strip().lower() for a in self.default_work_shared_aliases if a.strip())}
        )

        if self.extra_password_placeholder_words:
            base_patterns = [
                (
                    label,
                    _build_password_literal_pattern(self.extra_password_placeholder_words)
                    if label == "plaintext password literal"
                    else pat,
                )
                for label, pat in SECRET_PATTERNS
            ]
        else:
            base_patterns = list(SECRET_PATTERNS)
        self.secret_patterns = tuple([*base_patterns, *self.extra_secret_patterns])
        self.synonym_groups = tuple([*DOMAIN_SYNONYM_GROUPS, *self.extra_domain_synonym_groups])
        self.personal_cwd_deny_re = (
            build_personal_cwd_deny_regex(self.extra_personal_cwd_deny_terms)
            if self.extra_personal_cwd_deny_terms
            else PERSONAL_CWD_DENY_RE
        )
        self.dev_cwd_allow_re = (
            build_dev_cwd_allow_regex(self.extra_dev_cwd_prefixes)
            if self.extra_dev_cwd_prefixes
            else DEV_CWD_ALLOW_RE
        )

    def check_secret(self, text: str) -> str | None:
        return check_secret(text, self.secret_patterns)

    def effective_default_projects(self) -> list[dict[str, Any]]:
        if self.default_projects is not None:
            return [dict(p) for p in self.default_projects if isinstance(p, dict)]
        return [
            {
                "project_id": self.default_shared_project_id,
                "domain": "personal",
                "label": self.default_shared_label,
                "patterns": sorted(self.shared_aliases_set),
                "doc_patterns": [],
                "inherits_infra": True,
            }
        ]

    def effective_default_work_projects(self) -> list[dict[str, Any]]:
        if self.default_work_projects is not None:
            return [dict(p) for p in self.default_work_projects if isinstance(p, dict)]
        return [
            {
                "project_id": self.default_work_shared_project_id,
                "domain": "work",
                "label": self.default_work_shared_label,
                "patterns": sorted(self.work_shared_aliases_set),
                "doc_patterns": [],
                "inherits_infra": False,
            }
        ]

    def doc_patterns_by_id(self) -> dict[str, list[str]]:
        return {
            str(p.get("project_id") or "").strip(): [str(x).strip() for x in (p.get("doc_patterns") or []) if str(x).strip()]
            for p in self.effective_default_projects()
            if str(p.get("project_id") or "").strip()
        }


def load_server_overrides(path: str | Path | None = None) -> ServerOverrides:
    """Load optional server overrides JSON (`DEV_BRAIN_EXT_CONFIG`); returns defaults when unset."""
    if not path:
        return ServerOverrides()
    fp = Path(os.path.expanduser(str(path)))
    if not fp.is_file():
        raise FileNotFoundError(f"DEV_BRAIN_EXT_CONFIG not found: {fp}")
    raw = json.loads(fp.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"DEV_BRAIN_EXT_CONFIG must be a JSON object: {fp}")

    def _str_tuple(key: str, default: tuple[str, ...]) -> tuple[str, ...]:
        val = raw.get(key)
        if val is None:
            return default
        if not isinstance(val, list):
            raise ValueError(f"Invalid list for {key} in {fp}")
        return tuple(str(x).strip() for x in val if str(x).strip())

    syn_groups: list[tuple[str, ...]] = []
    for grp in raw.get("extra_domain_synonym_groups") or []:
        if isinstance(grp, list):
            clean = tuple(str(x).strip() for x in grp if str(x).strip())
            if clean:
                syn_groups.append(clean)

    extra_secrets: list[tuple[str, re.Pattern[str]]] = []
    for item in raw.get("extra_secret_patterns") or []:
        if isinstance(item, dict):
            lbl = str(item.get("label") or "").strip()
            pat = str(item.get("pattern") or "").strip()
            if lbl and pat:
                extra_secrets.append((lbl, re.compile(pat)))

    def_projs = raw.get("default_projects")
    def_work_projs = raw.get("default_work_projects")
    return ServerOverrides(
        default_shared_project_id=str(raw.get("default_shared_project_id") or "shared").strip(),
        default_shared_label=str(raw.get("default_shared_label") or "").strip(),
        default_shared_aliases=_str_tuple("default_shared_aliases", ("shared", "shared-infra", "default")),
        default_work_shared_project_id=str(raw.get("default_work_shared_project_id") or "work/shared").strip(),
        default_work_shared_label=str(raw.get("default_work_shared_label") or "").strip(),
        default_work_shared_aliases=_str_tuple(
            "default_work_shared_aliases",
            ("work/shared", "work/global", "work-global", "work-shared"),
        ),
        default_projects=def_projs if isinstance(def_projs, list) else None,
        default_work_projects=def_work_projs if isinstance(def_work_projs, list) else None,
        extra_isolated_patterns=_str_tuple("extra_isolated_patterns", ()),
        extra_legacy_company_patterns=_str_tuple("extra_legacy_company_patterns", ()),
        extra_domain_synonym_groups=tuple(syn_groups),
        extra_secret_patterns=tuple(extra_secrets),
        extra_password_placeholder_words=_str_tuple("extra_password_placeholder_words", ()),
        extra_dev_cwd_prefixes=_str_tuple("extra_dev_cwd_prefixes", ()),
        extra_personal_cwd_deny_terms=_str_tuple("extra_personal_cwd_deny_terms", ()),
        auth_mode=str(raw.get("auth_mode") or "").strip(),
        verify_url=str(raw.get("verify_url") or "").strip(),
        caller_keys_path=str(raw.get("caller_keys_path") or "").strip(),
        panel_mode=str(raw.get("panel_mode") or "").strip(),
        work_roots=str(raw.get("work_roots") or "").strip(),
        panel_bridge_envelope=str(raw.get("panel_bridge_envelope") or "devBrain").strip() or "devBrain",
        panel_brand_title=str(raw.get("panel_brand_title") or "开发大脑").strip() or "开发大脑",
        panel_footer_note=str(raw.get("panel_footer_note") or "").strip(),
    )


def is_low_signal_query(query: str) -> bool:
    """Return True for greetings/short ack commands that should NOT trigger memory injection."""
    q = (query or "").strip()
    if not q:
        return True
    norm = re.sub(r"[\s,，.。!！?？~～;；:：、]+", "", q).lower()
    if not norm or norm in LOW_SIGNAL_EXACT:
        return True
    if len(norm) <= 3 and not re.search(r"[a-z0-9]{2,}", norm):
        return True
    broad = tokenize_for_fts(q, drop_stopwords=True).split()
    if not broad:
        return True
    # Single generic CJK bigram with no ASCII technical identifier in a short prompt
    if len(q) <= 8 and len(broad) <= 1 and not ASCII_TOKEN_RE.search(q):
        return True
    return False


def _expand_synonyms(
    query_lower: str,
    tokens: list[str],
    synonym_groups: list[tuple[str, ...]] | tuple[tuple[str, ...], ...] = DOMAIN_SYNONYM_GROUPS,
) -> list[str]:
    extras: list[str] = []
    tok_set = set(tokens)
    for grp in synonym_groups:
        if any(term in query_lower or term in tok_set for term in grp):
            for term in grp:
                for sub in tokenize_for_fts(term, drop_stopwords=True).split():
                    if sub not in tok_set and sub not in extras:
                        extras.append(sub)
    return extras


def tokenize_for_fts(text: str, drop_stopwords: bool = False) -> str:
    """Emit lowercase ASCII identifiers + CJK bigrams/unigrams for fast FTS5 retrieval."""
    ascii_tokens: list[str] = []
    cjk_tokens: list[str] = []
    lower = text.lower()
    for m in ASCII_TOKEN_RE.finditer(lower):
        tok = m.group(0).strip("._:/#-")
        if not tok:
            continue
        ascii_tokens.append(tok)
        parts = [p for p in re.split(r"[._:/#-]+", tok) if p]
        if len(parts) > 1:
            ascii_tokens.extend(parts)
    for m in CJK_RUN_RE.finditer(text):
        run = m.group(0)
        if len(run) == 1:
            if not (drop_stopwords and run in CJK_PARTICLES):
                cjk_tokens.append(run)
        else:
            for i in range(len(run) - 1):
                bg = run[i : i + 2]
                if drop_stopwords and (bg in CJK_STOP_BIGRAMS or any(ch in CJK_PARTICLES for ch in bg)):
                    continue
                cjk_tokens.append(bg)
    return " ".join(ascii_tokens + cjk_tokens)


def build_fts_queries(
    query: str,
    synonym_groups: list[tuple[str, ...]] | tuple[tuple[str, ...], ...] = DOMAIN_SYNONYM_GROUPS,
) -> tuple[str, str]:
    strict_tokens = tokenize_for_fts(query, drop_stopwords=False).split()
    broad_tokens = tokenize_for_fts(query, drop_stopwords=True).split() or strict_tokens
    syn_tokens = _expand_synonyms(query.lower(), broad_tokens, synonym_groups=synonym_groups)

    def dedup(seq: list[str], cap: int = 80) -> list[str]:
        seen: list[str] = []
        for tok in seq:
            safe = tok.replace('"', "")
            if safe and safe not in seen:
                seen.append(safe)
        return seen[:cap]

    s_list = dedup(strict_tokens, 16)
    b_list = dedup(broad_tokens + syn_tokens, 80)
    strict_q = " AND ".join(f'"{t}"' for t in s_list) if s_list else ""
    broad_q = " OR ".join(f'"{t}"' for t in b_list) if b_list else ""
    return strict_q, broad_q


def parse_skill_frontmatter(raw: str) -> tuple[str, str]:
    if not raw.startswith("---"):
        return "", ""
    parts = raw.split("---", 2)
    if len(parts) < 3:
        return "", ""
    fm = parts[1]
    nm = re.search(r"^name:\s*(.+)$", fm, re.M)
    name = nm.group(1).strip().strip('"').strip("'") if nm else ""
    dm = re.search(r"^description:\s*>?-?\s*\n?(.*?)(?:\n[a-z_-]+:|\Z)", fm, re.S | re.M)
    desc = " ".join(dm.group(1).split()).strip('"').strip("'") if dm else ""
    return name, desc


def insert_into_markdown_section(prev_content: str, heading: str, addition: str) -> str:
    """Insert `addition` at the end of `heading`'s section (before the next same/higher heading)."""
    clean_heading = heading.strip()
    if not clean_heading.startswith("#"):
        clean_heading = f"## {clean_heading}"
    m_lvl = re.match(r"^(#+)\s+", clean_heading)
    target_level = len(m_lvl.group(1)) if m_lvl else 2
    addition = addition.strip()
    if not prev_content.strip():
        return f"{clean_heading}\n\n{addition}\n"

    lines = prev_content.splitlines()
    # Strip trailing empty headings at same target_level so repeated writes don't leave hollow headers
    stripped_lines = list(lines)
    while stripped_lines and not stripped_lines[-1].strip():
        stripped_lines.pop()
    if stripped_lines and re.match(rf"^#{{{target_level}}}\s+\S", stripped_lines[-1].strip()):
        lines = stripped_lines[:-1]
        prev_content = "\n".join(lines)

    sec_idx = -1
    for idx, line in enumerate(lines):
        if line.strip() == clean_heading:
            sec_idx = idx
            break
    if sec_idx < 0:
        return prev_content.rstrip() + f"\n\n{clean_heading}\n\n{addition}\n"

    insert_at = len(lines)
    in_fence = False
    for idx in range(sec_idx + 1, len(lines)):
        stripped = lines[idx].strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        hm = re.match(r"^(#+)\s+\S", stripped)
        if hm and len(hm.group(1)) <= target_level:
            insert_at = idx
            break

    before = "\n".join(lines[:insert_at]).rstrip()
    after = "\n".join(lines[insert_at:]).lstrip("\n")
    if after:
        return f"{before}\n\n{addition}\n\n{after.rstrip()}\n"
    return f"{before}\n\n{addition}\n"


class ProjectRegistry:
    """Authoritative project resolver & dual-domain (`personal` vs `work`) isolation gate."""

    SCHEMA_VERSION = 2

    def __init__(
        self,
        path: str,
        work_roots: str | None = None,
        ext_config: ServerOverrides | None = None,
    ) -> None:
        self.ext = ext_config or ServerOverrides()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self.isolated_patterns: list[str] = []
        self.projects: list[dict[str, Any]] = []
        self.schema_version = self.SCHEMA_VERSION
        eff_work_roots = work_roots if work_roots is not None else (os.environ.get("DEV_BRAIN_WORK_ROOTS") or self.ext.work_roots or None)
        self.work_root_subdir_re, self.work_root_bare_re = build_work_root_regexes(eff_work_roots)
        self._load_or_seed()

    def _infer_domain(self, project_id: str | None) -> str:
        low = (project_id or "").strip().lower()
        if low in self.ext.work_shared_aliases_set:
            return "work"
        return infer_domain_for_project_id(project_id)

    def _normalize_project_entry(self, item: dict[str, Any]) -> dict[str, Any] | None:
        pid = str(item.get("project_id") or "").strip()
        if not pid:
            return None
        raw_dom = str(item.get("domain") or "").strip().lower()
        dom = "work" if (raw_dom == "work" or self._infer_domain(pid) == "work") else "personal"
        raw_doc_pats = item.get("doc_patterns")
        if dom == "work":
            doc_pats = []
        elif raw_doc_pats is None:
            doc_pats = list(self.ext.doc_patterns_by_id().get(pid, []))
        else:
            doc_pats = [str(x).strip() for x in raw_doc_pats if str(x).strip()]
        return {
            "project_id": pid,
            "domain": dom,
            "label": str(item.get("label") or pid).strip(),
            "patterns": [str(x).strip() for x in (item.get("patterns") or []) if str(x).strip()],
            "doc_patterns": doc_pats,
            "inherits_infra": False if dom == "work" else bool(item.get("inherits_infra", False)),
        }

    def _load_or_seed(self) -> None:
        base_iso = [*DEFAULT_ISOLATED_PATTERNS, *self.ext.extra_isolated_patterns]
        seed_projects = self.ext.effective_default_projects()
        seed_work_projects = self.ext.effective_default_work_projects()
        legacy_company = LEGACY_COMPANY_ISOLATED_PATTERNS | {p.lower() for p in self.ext.extra_legacy_company_patterns}
        with self._lock:
            if self.path.is_file():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                    ver = int(raw.get("schema_version") or 1)
                    iso = [str(x).strip() for x in raw.get("isolated_patterns", base_iso) if str(x).strip()]
                    loaded: list[dict[str, Any]] = []
                    for it in raw.get("projects") or seed_projects:
                        norm = self._normalize_project_entry(it) if isinstance(it, dict) else None
                        if norm:
                            loaded.append(norm)
                    if not loaded:
                        loaded = [
                            n for n in (self._normalize_project_entry(p) for p in seed_projects) if n
                        ]
                    if ver < self.SCHEMA_VERSION:
                        iso_clean = [p for p in iso if p.lower() not in legacy_company]
                        for d_pat in base_iso:
                            if d_pat not in iso_clean:
                                iso_clean.append(d_pat)
                        existing_pids = {p["project_id"].lower() for p in loaded}
                        for wp in seed_work_projects:
                            if wp["project_id"].lower() not in existing_pids:
                                norm_wp = self._normalize_project_entry(wp)
                                if norm_wp:
                                    loaded.append(norm_wp)
                        self.isolated_patterns = iso_clean
                        self.projects = loaded
                        self.schema_version = self.SCHEMA_VERSION
                        self._save_unlocked()
                        return
                    self.isolated_patterns = iso
                    self.projects = loaded
                    self.schema_version = ver
                    return
                except Exception:
                    pass
            self.isolated_patterns = list(base_iso)
            self.projects = [
                n for n in (self._normalize_project_entry(p) for p in [*seed_projects, *seed_work_projects]) if n
            ]
            self.schema_version = self.SCHEMA_VERSION
            self._save_unlocked()

    def _save_unlocked(self) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {
                    "schema_version": self.SCHEMA_VERSION,
                    "isolated_patterns": self.isolated_patterns,
                    "projects": self.projects,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.path)

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return {
                "schema_version": self.schema_version,
                "isolated_patterns": list(self.isolated_patterns),
                "projects": list(self.projects),
            }

    def update_config(self, isolated_patterns: list[str], projects: list[dict[str, Any]]) -> dict[str, Any]:
        clean_iso = [str(p).strip() for p in isolated_patterns if str(p).strip()]
        clean_projs: list[dict[str, Any]] = []
        for item in projects:
            if not isinstance(item, dict):
                continue
            norm = self._normalize_project_entry(item)
            if norm:
                clean_projs.append(norm)
        with self._lock:
            self.isolated_patterns = clean_iso
            self.projects = clean_projs
            self.schema_version = self.SCHEMA_VERSION
            self._save_unlocked()
        return self.get_config()

    def domain_for_project_id(self, project_id: str | None) -> str:
        low = (project_id or "").strip().lower()
        if not low:
            return "personal"
        with self._lock:
            projs = list(self.projects)
        for p in projs:
            if p["project_id"].lower() == low:
                return p.get("domain") or self._infer_domain(p["project_id"])
        return self._infer_domain(low)

    def known_project_ids(self, extra_ids: list[str] | None = None, domain: str | None = None) -> list[str]:
        dom_filter = (domain or "").strip().lower()
        with self._lock:
            ids = [
                p["project_id"]
                for p in self.projects
                if not dom_filter or p.get("domain", "personal") == dom_filter
            ]
        if (not dom_filter or dom_filter == "personal") and "global" not in ids:
            ids.append("global")
        work_shared_pid = self.ext.default_work_shared_project_id
        if (not dom_filter or dom_filter == "work") and work_shared_pid not in ids:
            ids.append(work_shared_pid)
        for pid in extra_ids or []:
            if not pid or pid in ids:
                continue
            if dom_filter and self.domain_for_project_id(pid) != dom_filter:
                continue
            ids.append(pid)
        return ids

    def owner_project_for_doc(self, rel_path: str) -> str:
        """Resolve authoritative personal memory domain from ProjectRegistry doc_patterns."""
        low = rel_path.strip().lstrip("/").lower()
        if low.startswith("rules/") or low == "readme.md" or "knowledge-keeper" in low:
            return "global"
        with self._lock:
            projs = [p for p in self.projects if p.get("domain", "personal") == "personal"]
        for p in projs:
            for dp in p.get("doc_patterns") or []:
                if dp and dp.lower() in low:
                    return p["project_id"]
        return self.ext.default_shared_project_id

    def _normalize_probe(self, text: str) -> str:
        s = text.strip().replace("\\", "/")
        if s and not s.endswith("/"):
            return s.lower() + "/"
        return s.lower()

    def _resolve_cwd_only(self, raw_cwd: str, projs: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not raw_cwd:
            return None
        norm_cwd = raw_cwd.replace("\\", "/").lower()
        candidates: list[tuple[int, dict[str, Any], str]] = []
        for p in projs:
            for pat in p.get("patterns", []):
                p_clean = pat.strip().replace("\\", "/").lower().rstrip("/")
                if p_clean:
                    candidates.append((len(p_clean), p, pat))
        candidates.sort(key=lambda it: it[0], reverse=True)
        for _, p, pat in candidates:
            if _pattern_matches_path(pat, norm_cwd):
                dom = p.get("domain") or infer_domain_for_project_id(p["project_id"])
                return {
                    "isolated": False,
                    "registered": True,
                    "auto_scoped": False,
                    "domain": dom,
                    "project_id": p["project_id"],
                    "label": p.get("label", p["project_id"]),
                    "inherits_infra": False if dom == "work" else bool(p.get("inherits_infra", False)),
                    "reason": f"cwd matched '{pat}'",
                }
        m_sub = self.work_root_subdir_re.search(norm_cwd)
        if m_sub:
            seg = m_sub.group(1).strip().strip("/")
            if seg:
                pid = f"work/{seg}"
                return {
                    "isolated": False,
                    "registered": True,
                    "auto_scoped": True,
                    "domain": "work",
                    "project_id": pid,
                    "label": f"{seg} (Workspace Project)",
                    "inherits_infra": False,
                    "reason": f"work workspace auto-scoped '{seg}'",
                }
        if self.work_root_bare_re.search(norm_cwd):
            return {
                "isolated": False,
                "registered": True,
                "auto_scoped": True,
                "domain": "work",
                "project_id": self.ext.default_work_shared_project_id,
                "label": self.ext.default_work_shared_label,
                "inherits_infra": False,
                "reason": f"work root auto-scoped '{self.ext.default_work_shared_project_id}'",
            }
        return None

    def _resolve_pid_only(self, raw_pid: str, projs: list[dict[str, Any]]) -> dict[str, Any] | None:
        if not raw_pid:
            return None
        low_pid = raw_pid.lower()
        if low_pid in ("global", "user"):
            return {
                "isolated": False,
                "registered": True,
                "auto_scoped": False,
                "domain": "personal",
                "project_id": "global",
                "label": "Global Rules Baseline (global)",
                "inherits_infra": True,
                "reason": "explicit global",
            }
        if low_pid in self.ext.shared_aliases_set:
            return {
                "isolated": False,
                "registered": True,
                "auto_scoped": False,
                "domain": "personal",
                "project_id": self.ext.default_shared_project_id,
                "label": self.ext.default_shared_label,
                "inherits_infra": True,
                "reason": f"explicit {self.ext.default_shared_project_id}",
            }
        if low_pid in self.ext.work_shared_aliases_set:
            return {
                "isolated": False,
                "registered": True,
                "auto_scoped": False,
                "domain": "work",
                "project_id": self.ext.default_work_shared_project_id,
                "label": self.ext.default_work_shared_label,
                "inherits_infra": False,
                "reason": f"explicit {self.ext.default_work_shared_project_id}",
            }
        for p in projs:
            if p["project_id"].lower() == low_pid:
                dom = p.get("domain") or self._infer_domain(p["project_id"])
                return {
                    "isolated": False,
                    "registered": True,
                    "auto_scoped": False,
                    "domain": dom,
                    "project_id": p["project_id"],
                    "label": p.get("label", p["project_id"]),
                    "inherits_infra": False if dom == "work" else bool(p.get("inherits_infra", False)),
                    "reason": "exact project_id",
                }
        for p in projs:
            for pat in p.get("patterns", []):
                if _pattern_matches_path(pat, low_pid):
                    dom = p.get("domain") or self._infer_domain(p["project_id"])
                    return {
                        "isolated": False,
                        "registered": True,
                        "auto_scoped": False,
                        "domain": dom,
                        "project_id": p["project_id"],
                        "label": p.get("label", p["project_id"]),
                        "inherits_infra": False if dom == "work" else bool(p.get("inherits_infra", False)),
                        "reason": f"project_id matched '{pat}'",
                    }
        if low_pid.startswith("work/"):
            return {
                "isolated": False,
                "registered": True,
                "auto_scoped": True,
                "domain": "work",
                "project_id": raw_pid,
                "label": raw_pid,
                "inherits_infra": False,
                "reason": "explicit work project_id",
            }
        return {
            "isolated": False,
            "registered": False,
            "auto_scoped": False,
            "domain": "personal",
            "project_id": raw_pid,
            "label": raw_pid,
            "inherits_infra": False,
            "reason": "unregistered explicit project_id",
        }

    def resolve(self, cwd: str | None = None, explicit_project_id: str | None = None) -> dict[str, Any]:
        raw_cwd = (cwd or "").strip()
        raw_pid = (explicit_project_id or "").strip()

        with self._lock:
            iso_pats = list(self.isolated_patterns)
            projs = list(self.projects)

        for target in (raw_cwd, raw_pid):
            if not target:
                continue
            norm = self._normalize_probe(target)
            for pat in iso_pats:
                p_low = pat.lower()
                if p_low and (p_low in norm or p_low in target.lower()):
                    return {
                        "isolated": True,
                        "registered": False,
                        "auto_scoped": False,
                        "domain": "isolated",
                        "cwd_domain": "isolated",
                        "cross_domain_conflict": False,
                        "project_id": None,
                        "label": "local-isolated",
                        "inherits_infra": False,
                        "reason": f"matched isolated pattern '{pat}'",
                    }

        cwd_ctx = self._resolve_cwd_only(raw_cwd, projs)
        pid_ctx = self._resolve_pid_only(raw_pid, projs)
        cwd_dom = cwd_ctx["domain"] if cwd_ctx else ""

        if cwd_ctx and pid_ctx:
            conflict = cwd_ctx["domain"] != pid_ctx["domain"]
            out = dict(pid_ctx)
            out["cwd_domain"] = cwd_dom
            out["cwd_project_id"] = cwd_ctx["project_id"]
            out["cross_domain_conflict"] = conflict
            if conflict:
                out["reason"] = (
                    f"cross-domain conflict: workspace domain is '{cwd_dom}' ('{cwd_ctx['project_id']}'), "
                    f"while target project '{pid_ctx['project_id']}' belongs to '{pid_ctx['domain']}'"
                )
            return out

        if pid_ctx:
            out = dict(pid_ctx)
            out["cwd_domain"] = cwd_dom
            out["cross_domain_conflict"] = False
            return out

        if cwd_ctx:
            out = dict(cwd_ctx)
            out["cwd_domain"] = cwd_dom
            out["cross_domain_conflict"] = False
            return out

        return {
            "isolated": False,
            "registered": False,
            "auto_scoped": False,
            "domain": "personal",
            "cwd_domain": "",
            "cross_domain_conflict": False,
            "project_id": None,
            "label": "",
            "inherits_infra": False,
            "reason": "unregistered cwd" if raw_cwd else "no project context",
        }


class ApiKeyVerifier:
    """Verifies Bearer keys statically or via an upstream verification endpoint and maps key hash -> caller name."""

    def __init__(
        self,
        auth_mode: str = "static",
        verify_url: str = "",
        caller_keys_path: str = "",
        static_tokens: set[str] | None = None,
        static_key_names: dict[str, str] | None = None,
        ttl_seconds: int = 60,
    ) -> None:
        raw_mode = (auth_mode or "static").strip().lower()
        self.auth_mode = "static" if raw_mode == "static" else "bearer_verify"
        self.verify_url = verify_url
        self.caller_keys_path = Path(caller_keys_path) if caller_keys_path else None
        self.static_tokens = static_tokens or set()
        self.static_key_names = static_key_names or {}
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[bool, float]] = {}
        self._key_names: dict[str, str] = {}
        self._key_names_loaded_at: float | None = None

    def _refresh_caller_names(self) -> None:
        now = time.monotonic()
        if self._key_names_loaded_at is not None and (now - self._key_names_loaded_at < 60.0):
            return
        self._key_names_loaded_at = now
        if not self.caller_keys_path or not self.caller_keys_path.is_file():
            return
        try:
            raw = json.loads(self.caller_keys_path.read_text(encoding="utf-8"))
            items = raw if isinstance(raw, list) else raw.get("keys", [])
            mapping: dict[str, str] = {}
            for item in items:
                if isinstance(item, dict):
                    sec = str(item.get("secret") or item.get("key") or "").strip()
                    nm = str(item.get("name") or item.get("id") or "").strip()
                    if sec and nm:
                        mapping[hashlib.sha256(sec.encode("utf-8")).hexdigest()] = nm
            with self._lock:
                self._key_names = mapping
        except Exception:
            pass

    def caller_name_for(self, token: str) -> str:
        token = token.strip()
        if not token:
            return "anonymous"
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        if digest in self.static_key_names:
            return self.static_key_names[digest]
        self._refresh_caller_names()
        with self._lock:
            if digest in self._key_names:
                return self._key_names[digest]
        if token in self.static_tokens:
            return "static-key"
        return f"key:{digest[:6]}"

    def verify(self, token: str) -> bool:
        token = token.strip()
        if not token:
            return False
        if self.auth_mode == "static":
            return any(secrets.compare_digest(token, t) for t in self.static_tokens)
        if any(secrets.compare_digest(token, t) for t in self.static_tokens):
            return True
        if not self.verify_url:
            return False

        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(digest)
            if hit and hit[1] > now:
                return hit[0]

        ok = False
        req = urllib.request.Request(
            self.verify_url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                ok = resp.status == 200
        except urllib.error.HTTPError:
            ok = False
        except Exception:
            return False

        ttl = self.ttl_seconds if ok else 5
        with self._lock:
            self._cache[digest] = (ok, now + ttl)
            if len(self._cache) > 256:
                expired = [k for k, (_, exp) in self._cache.items() if exp <= now]
                for k in expired:
                    self._cache.pop(k, None)
        return ok


class MemoryStore:
    def __init__(self, db_path: str, ext_config: ServerOverrides | None = None) -> None:
        self.db_path = db_path
        self.ext = ext_config or ServerOverrides()
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._log_inserts = 0
        self._init_db()

    def _raw_connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextlib.contextmanager
    def _connect(self):
        conn = self._raw_connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    domain TEXT NOT NULL DEFAULT 'personal',
                    project_id TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'PROJECT_RULES',
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    importance INTEGER NOT NULL DEFAULT 60,
                    status TEXT NOT NULL DEFAULT 'active',
                    source_host TEXT NOT NULL DEFAULT '',
                    source_legacy_id TEXT DEFAULT '',
                    archive_reason TEXT DEFAULT '',
                    tags TEXT DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(project_id, content_hash)
                );

                CREATE INDEX IF NOT EXISTS idx_memories_proj_status
                    ON memories(project_id, status, importance DESC, updated_at DESC);

                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    memory_id UNINDEXED,
                    search_text,
                    tokenize='unicode61'
                );

                CREATE TABLE IF NOT EXISTS user_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    domain TEXT NOT NULL DEFAULT 'personal',
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'preference',
                    status TEXT NOT NULL DEFAULT 'active',
                    source_host TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    UNIQUE(domain, content_hash)
                );

                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    domain TEXT NOT NULL DEFAULT 'personal',
                    project_id TEXT NOT NULL DEFAULT 'global',
                    title TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'pending',
                    source_host TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mcp_call_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    caller_name TEXT NOT NULL DEFAULT '',
                    host_hint TEXT NOT NULL DEFAULT '',
                    endpoint TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL DEFAULT '',
                    project_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ok',
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    detail TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_call_logs_ts ON mcp_call_logs(id DESC);
                """
            )
            mcols = {r["name"] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
            if "domain" not in mcols:
                conn.execute("ALTER TABLE memories ADD COLUMN domain TEXT NOT NULL DEFAULT 'personal'")
            conn.execute("UPDATE memories SET domain='work' WHERE project_id LIKE 'work/%' AND domain != 'work'")
            if "hit_count" not in mcols:
                conn.execute("ALTER TABLE memories ADD COLUMN hit_count INTEGER NOT NULL DEFAULT 0")
            if "last_recalled_at" not in mcols:
                conn.execute("ALTER TABLE memories ADD COLUMN last_recalled_at INTEGER NOT NULL DEFAULT 0")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_domain_proj_status ON memories(domain, project_id, status, importance DESC, updated_at DESC)"
            )

            ncols = {r["name"] for r in conn.execute("PRAGMA table_info(notes)").fetchall()}
            if "domain" not in ncols:
                conn.execute("ALTER TABLE notes ADD COLUMN domain TEXT NOT NULL DEFAULT 'personal'")
            conn.execute("UPDATE notes SET domain='work' WHERE project_id LIKE 'work/%' AND domain != 'work'")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_notes_domain_proj ON notes(domain, project_id, status, updated_at DESC)"
            )

            ucols = {r["name"] for r in conn.execute("PRAGMA table_info(user_memories)").fetchall()}
            if "domain" not in ucols:
                conn.executescript(
                    """
                    CREATE TABLE user_memories_v2 (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        domain TEXT NOT NULL DEFAULT 'personal',
                        content TEXT NOT NULL,
                        content_hash TEXT NOT NULL,
                        category TEXT NOT NULL DEFAULT 'preference',
                        status TEXT NOT NULL DEFAULT 'active',
                        source_host TEXT NOT NULL DEFAULT '',
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL,
                        UNIQUE(domain, content_hash)
                    );
                    INSERT INTO user_memories_v2(id, domain, content, content_hash, category, status, source_host, created_at, updated_at)
                    SELECT id, 'personal', content, content_hash, category, status, source_host, created_at, updated_at FROM user_memories;
                    DROP TABLE user_memories;
                    ALTER TABLE user_memories_v2 RENAME TO user_memories;
                    """
                )

    def log_call(
        self,
        caller_name: str,
        host_hint: str,
        endpoint: str,
        action: str,
        project_id: str,
        status: str,
        duration_ms: int,
        detail: str = "",
    ) -> None:
        ts = now_ms()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mcp_call_logs(ts, caller_name, host_hint, endpoint, action, project_id, status, duration_ms, detail)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, caller_name[:40], host_hint[:40], endpoint[:24], action[:64], (project_id or "")[:64], status[:24], int(duration_ms), detail[:180]),
            )
            self._log_inserts += 1
            if self._log_inserts >= 80:
                self._log_inserts = 0
                conn.execute(
                    "DELETE FROM mcp_call_logs WHERE id <= COALESCE((SELECT id FROM mcp_call_logs ORDER BY id DESC LIMIT 1 OFFSET 5000), 0)"
                )

    def recent_logs(self, kind: str = "", limit: int = 40) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 40), 200))
        with self._connect() as conn:
            if kind == "auto-recall":
                rows = conn.execute(
                    "SELECT * FROM mcp_call_logs WHERE endpoint='auto-recall' ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            elif kind == "mcp":
                rows = conn.execute(
                    "SELECT * FROM mcp_call_logs WHERE endpoint!='auto-recall' ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM mcp_call_logs ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def recall_stats(self) -> dict[str, int]:
        with self._connect() as conn:
            hits = conn.execute("SELECT COUNT(*) FROM mcp_call_logs WHERE endpoint='auto-recall' AND status='hit'").fetchone()[0]
            skips = conn.execute("SELECT COUNT(*) FROM mcp_call_logs WHERE endpoint='auto-recall' AND status='skip'").fetchone()[0]
            iso = conn.execute("SELECT COUNT(*) FROM mcp_call_logs WHERE status='isolated'").fetchone()[0]
        return {"hits": hits, "skips": skips, "isolated": iso}

    def recall_insights(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return aggregated non-isolated unregistered cwd hints so the user can easily register new projects."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT detail, caller_name, COUNT(*) AS hits, MAX(ts) AS last_ts
                FROM mcp_call_logs
                WHERE endpoint='auto-recall' AND status='skip' AND detail LIKE 'unregistered cwd:%'
                GROUP BY detail, caller_name
                ORDER BY last_ts DESC, hits DESC
                LIMIT ?
                """,
                (max(1, min(int(limit or 20), 50)),),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["cwd"] = d["detail"].split(":", 1)[1].strip() if ":" in d["detail"] else ""
            out.append(d)
        return out

    def list_distinct_project_ids(self, domain: str | None = None) -> list[str]:
        dom = (domain or "").strip().lower()
        with self._connect() as conn:
            if dom in ("personal", "work"):
                rows = conn.execute(
                    "SELECT DISTINCT project_id FROM memories WHERE project_id != '' AND domain = ? ORDER BY project_id ASC",
                    (dom,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT DISTINCT project_id FROM memories WHERE project_id != '' ORDER BY project_id ASC"
                ).fetchall()
        return [str(r["project_id"]) for r in rows]

    def _upsert_fts(self, conn: sqlite3.Connection, row_id: int, project_id: str, category: str, tags: str, content: str) -> None:
        conn.execute("DELETE FROM memories_fts WHERE memory_id = ?", (row_id,))
        search_text = tokenize_for_fts(f"{project_id} {category} {tags} {content}")
        conn.execute(
            "INSERT INTO memories_fts(memory_id, search_text) VALUES (?, ?)",
            (row_id, search_text),
        )

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            m_act = conn.execute("SELECT COUNT(*) FROM memories WHERE status='active'").fetchone()[0]
            m_arc = conn.execute("SELECT COUNT(*) FROM memories WHERE status='archived'").fetchone()[0]
            u_act = conn.execute("SELECT COUNT(*) FROM user_memories WHERE status='active'").fetchone()[0]
            n_open = conn.execute("SELECT COUNT(*) FROM notes WHERE status IN ('active','pending')").fetchone()[0]
            by_domain: dict[str, dict[str, int]] = {}
            for dom in ("personal", "work"):
                dm_act = conn.execute("SELECT COUNT(*) FROM memories WHERE domain=? AND status='active'", (dom,)).fetchone()[0]
                dm_arc = conn.execute("SELECT COUNT(*) FROM memories WHERE domain=? AND status='archived'", (dom,)).fetchone()[0]
                du_act = conn.execute("SELECT COUNT(*) FROM user_memories WHERE domain=? AND status='active'", (dom,)).fetchone()[0]
                dn_open = conn.execute("SELECT COUNT(*) FROM notes WHERE domain=? AND status IN ('active','pending')", (dom,)).fetchone()[0]
                by_domain[dom] = {
                    "memories_active": dm_act,
                    "memories_archived": dm_arc,
                    "user_memories_active": du_act,
                    "notes_open": dn_open,
                }
        return {
            "memories_active": m_act,
            "memories_archived": m_arc,
            "user_memories_active": u_act,
            "notes_open": n_open,
            "by_domain": by_domain,
        }

    def list_projects(self, domain: str | None = None) -> list[dict[str, Any]]:
        dom = (domain or "").strip().lower()
        where = "WHERE domain = ?" if dom in ("personal", "work") else ""
        params = (dom,) if where else ()
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT project_id, domain,
                       SUM(CASE WHEN status='active' THEN 1 ELSE 0 END) AS active_count,
                       SUM(CASE WHEN status='archived' THEN 1 ELSE 0 END) AS archived_count,
                       MAX(updated_at) AS last_updated_at
                FROM memories
                {where}
                GROUP BY project_id, domain
                ORDER BY active_count DESC, project_id ASC
                """,
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def get_by_ids(self, ids: list[int]) -> list[dict[str, Any]]:
        clean_ids = [int(i) for i in ids if str(i).isdigit()]
        if not clean_ids:
            return []
        placeholders = ",".join("?" for _ in clean_ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id, domain, project_id, category, content, importance, status, source_host, tags, updated_at FROM memories WHERE id IN ({placeholders}) ORDER BY id ASC",
                clean_ids,
            ).fetchall()
        return [dict(r) for r in rows]

    def _build_memory_where(
        self,
        project_ids: list[str] | None,
        category: str | None,
        status: str,
        domain: str | None = None,
    ) -> tuple[list[str], list[Any]]:
        where_clauses: list[str] = []
        params: list[Any] = []
        dom = (domain or "").strip().lower()
        if dom in ("personal", "work"):
            where_clauses.append("m.domain = ?")
            params.append(dom)
        if status and status != "all":
            where_clauses.append("m.status = ?")
            params.append(status)
        if project_ids is not None:
            placeholders = ",".join("?" for _ in project_ids)
            where_clauses.append(f"m.project_id IN ({placeholders})")
            params.extend(project_ids)
        if category:
            where_clauses.append("m.category = ?")
            params.append(category.upper())
        return where_clauses, params

    def record_hits(self, ids: list[int]) -> None:
        clean_ids = [int(i) for i in ids if str(i).isdigit()]
        if not clean_ids:
            return
        ts = now_ms()
        with self._lock, self._connect() as conn:
            placeholders = ",".join("?" for _ in clean_ids)
            conn.execute(
                f"UPDATE memories SET hit_count = COALESCE(hit_count, 0) + 1, last_recalled_at = ? WHERE id IN ({placeholders})",
                (ts, *clean_ids),
            )

    def search_memories_page(
        self,
        query: str,
        project_ids: list[str] | None = None,
        category: str | None = None,
        status: str = "active",
        limit: int = 10,
        offset: int = 0,
        order_by: str = "importance",
        categories: list[str] | None = None,
        min_importance: int | None = None,
        exclude_ids: list[int] | None = None,
        domain: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Strictly domain- & project-isolated memory search with pagination, hit-boost, decay, and exact total count."""
        limit = max(1, min(int(limit or 10), 100))
        offset = max(0, int(offset or 0))
        if project_ids is not None and len(project_ids) == 0:
            return [], 0
        q_clean = (query or "").strip()
        where_clauses, params = self._build_memory_where(project_ids, category, status, domain=domain)
        if categories:
            placeholders = ",".join("?" for _ in categories)
            where_clauses.append(f"m.category IN ({placeholders})")
            params.extend(c.upper() for c in categories)
        if min_importance is not None:
            where_clauses.append("m.importance >= ?")
            params.append(int(min_importance))
        clean_exc = [int(i) for i in (exclude_ids or []) if str(i).isdigit()]
        if clean_exc:
            placeholders = ",".join("?" for _ in clean_exc)
            where_clauses.append(f"m.id NOT IN ({placeholders})")
            params.extend(clean_exc)

        order_sql = (
            "m.updated_at DESC, m.importance DESC"
            if order_by == "updated"
            else "m.importance DESC, m.updated_at DESC"
        )
        now_t = now_ms()

        def score_bonus(d: dict[str, Any]) -> float:
            # Higher importance + recall hit feedback pull genuinely useful memories up;
            # low-importance ephemeral CONFIG_VALUES / TROUBLESHOOTING gently decay after 60 days.
            hits_n = min(int(d.get("hit_count") or 0), 25)
            hit_boost = hits_n * 0.04
            imp_boost = int(d.get("importance") or 60) / 200.0
            decay_penalty = 0.0
            if int(d.get("importance") or 60) < 70 and d.get("category") in ("CONFIG_VALUES", "TROUBLESHOOTING", "NAMING"):
                age_days = max(0.0, (now_t - int(d.get("updated_at") or now_t)) / 86400000.0)
                if age_days > 60.0:
                    decay_penalty = min(0.8, (age_days - 60.0) / 180.0)
            return imp_boost + hit_boost - decay_penalty

        with self._connect() as conn:
            if not q_clean:
                where_sql = ("WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
                total = conn.execute(f"SELECT COUNT(*) FROM memories m {where_sql}", params).fetchone()[0]
                rows = conn.execute(
                    f"""
                    SELECT m.id, m.domain, m.project_id, m.category, m.content, m.importance,
                           m.status, m.source_host, m.tags, m.hit_count, m.updated_at
                    FROM memories m
                    {where_sql}
                    ORDER BY {order_sql}
                    LIMIT ? OFFSET ?
                    """,
                    (*params, limit, offset),
                ).fetchall()
                return [dict(r) for r in rows], int(total)

            strict_q, broad_q = build_fts_queries(q_clean, synonym_groups=self.ext.synonym_groups)
            results_by_id: dict[int, dict[str, Any]] = {}
            target_cap = min(250, offset + limit)

            def run_fts(fts_expr: str, fetch_limit: int) -> None:
                if not fts_expr:
                    return
                extra = (" AND " + " AND ".join(where_clauses)) if where_clauses else ""
                rows = conn.execute(
                    f"""
                    SELECT m.id, m.domain, m.project_id, m.category, m.content, m.importance,
                           m.status, m.source_host, m.tags, m.hit_count, m.updated_at,
                           bm25(memories_fts) AS bm25_score
                    FROM memories_fts
                    JOIN memories m ON m.id = memories_fts.memory_id
                    WHERE memories_fts MATCH ?{extra}
                    ORDER BY bm25_score ASC, {order_sql}
                    LIMIT ?
                    """,
                    (fts_expr, *params, fetch_limit),
                ).fetchall()
                for r in rows:
                    d = dict(r)
                    mid = d["id"]
                    if mid not in results_by_id:
                        exact_bonus = -5.0 if q_clean.lower() in d["content"].lower() else 0.0
                        if order_by == "updated":
                            d["_rank"] = -d["updated_at"] / 1e9 + exact_bonus
                        else:
                            d["_rank"] = float(d.pop("bm25_score", 0.0)) + exact_bonus - score_bonus(d)
                        d.pop("bm25_score", None)
                        results_by_id[mid] = d

            run_fts(strict_q, max(30, target_cap * 2))
            if len(results_by_id) < target_cap and broad_q and broad_q != strict_q:
                run_fts(broad_q, max(40, target_cap * 2))

            if len(results_by_id) < target_cap:
                extra = (" AND " + " AND ".join(where_clauses)) if where_clauses else ""
                rows = conn.execute(
                    f"""
                    SELECT m.id, m.domain, m.project_id, m.category, m.content, m.importance,
                           m.status, m.source_host, m.tags, m.hit_count, m.updated_at
                    FROM memories m
                    WHERE m.content LIKE ?{extra}
                    ORDER BY {order_sql}
                    LIMIT ?
                    """,
                    (f"%{q_clean}%", *params, target_cap),
                ).fetchall()
                for r in rows:
                    d = dict(r)
                    mid = d["id"]
                    if mid not in results_by_id:
                        d["_rank"] = -d["updated_at"] / 1e9 if order_by == "updated" else (-2.0 - score_bonus(d))
                        results_by_id[mid] = d

            ranked = sorted(results_by_id.values(), key=lambda x: x["_rank"])
            total = len(ranked)
            page = ranked[offset : offset + limit]
            for item in page:
                item.pop("_rank", None)
            return page, total

    def search_memories(
        self,
        query: str,
        project_ids: list[str] | None = None,
        category: str | None = None,
        status: str = "active",
        limit: int = 10,
        categories: list[str] | None = None,
        min_importance: int | None = None,
        exclude_ids: list[int] | None = None,
        domain: str | None = None,
    ) -> list[dict[str, Any]]:
        """Search memories strictly constrained to `domain` and `project_ids`."""
        rows, _ = self.search_memories_page(
            query=query,
            project_ids=project_ids,
            category=category,
            status=status,
            limit=limit,
            offset=0,
            categories=categories,
            min_importance=min_importance,
            exclude_ids=exclude_ids,
            domain=domain,
        )
        return rows

    def write_memory(
        self,
        project_id: str,
        content: str,
        category: str = "PROJECT_RULES",
        importance: int = 60,
        tags: str = "",
        source_host: str = "antigravity",
        source_legacy_id: str = "",
        domain: str | None = None,
    ) -> dict[str, Any]:
        project_id = (project_id or "").strip()
        if not project_id:
            raise ValueError("project_id is required (no silent fallback to global)")
        dom = (domain or infer_domain_for_project_id(project_id)).strip().lower()
        if dom not in ("personal", "work"):
            dom = "personal"
        content = content.strip()
        if not content:
            raise ValueError("content must not be empty")
        secret_hit = self.ext.check_secret(content)
        if secret_hit:
            raise ValueError(f"Rejected potential secret ({secret_hit}) in memory content")
        cat = (category or "PROJECT_RULES").strip().upper()
        if cat not in VALID_CATEGORIES:
            cat = "PROJECT_RULES"
        imp = max(1, min(int(importance or 60), 100))
        ch = content_hash(content)
        ts = now_ms()

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id, status FROM memories WHERE project_id = ? AND content_hash = ?",
                (project_id, ch),
            ).fetchone()
            if existing:
                mid = existing["id"]
                conn.execute(
                    """
                    UPDATE memories
                    SET domain = ?, category = ?, importance = MAX(importance, ?), status = 'active',
                        tags = CASE WHEN ? != '' THEN ? ELSE tags END,
                        source_host = CASE WHEN ? != '' THEN ? ELSE source_host END,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (dom, cat, imp, tags, tags, source_host, source_host, ts, mid),
                )
                self._upsert_fts(conn, mid, project_id, cat, tags, content)
                return {"id": mid, "action": "updated", "domain": dom, "project_id": project_id, "category": cat}

            cur = conn.execute(
                """
                INSERT INTO memories(
                    domain, project_id, category, content, content_hash, importance, status,
                    source_host, source_legacy_id, tags, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)
                """,
                (dom, project_id, cat, content, ch, imp, source_host, source_legacy_id, tags, ts, ts),
            )
            mid = int(cur.lastrowid)
            self._upsert_fts(conn, mid, project_id, cat, tags, content)
            return {"id": mid, "action": "created", "domain": dom, "project_id": project_id, "category": cat}

    def move_memories(
        self,
        ids: list[int],
        target_project_id: str,
        target_domain: str | None = None,
        allow_cross_domain: bool = True,
    ) -> dict[str, Any]:
        clean_ids = [int(i) for i in ids if str(i).isdigit()]
        target_project_id = target_project_id.strip()
        dom = (target_domain or infer_domain_for_project_id(target_project_id)).strip().lower()
        if dom not in ("personal", "work"):
            dom = "personal"
        if not clean_ids or not target_project_id:
            return {"moved": 0, "merged": 0, "domain": dom, "target_project_id": target_project_id}
        moved = 0
        merged = 0
        ts = now_ms()
        with self._lock, self._connect() as conn:
            for mid in clean_ids:
                row = conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
                if not row:
                    continue
                if not allow_cross_domain and (row["domain"] or "personal") != dom:
                    raise PermissionError(
                        f"Cross-domain move blocked: memory #{mid} belongs to '{row['domain']}', target '{target_project_id}' belongs to '{dom}'."
                    )
                if row["project_id"] == target_project_id and (row["domain"] or "personal") == dom:
                    continue
                dup = conn.execute(
                    "SELECT id, importance, status FROM memories WHERE project_id=? AND content_hash=?",
                    (target_project_id, row["content_hash"]),
                ).fetchone()
                if dup:
                    new_imp = max(int(dup["importance"]), int(row["importance"]))
                    new_st = "active" if (dup["status"] == "active" or row["status"] == "active") else "archived"
                    conn.execute(
                        "UPDATE memories SET domain=?, importance=?, status=?, updated_at=? WHERE id=?",
                        (dom, new_imp, new_st, ts, dup["id"]),
                    )
                    conn.execute("DELETE FROM memories_fts WHERE memory_id=?", (mid,))
                    conn.execute("DELETE FROM memories WHERE id=?", (mid,))
                    merged += 1
                else:
                    conn.execute(
                        "UPDATE memories SET domain=?, project_id=?, updated_at=? WHERE id=?",
                        (dom, target_project_id, ts, mid),
                    )
                    self._upsert_fts(conn, mid, target_project_id, row["category"], row["tags"], row["content"])
                    moved += 1
        return {"moved": moved, "merged": merged, "domain": dom, "target_project_id": target_project_id}

    def update_memory(
        self,
        memory_id: int,
        *,
        content: str | None = None,
        category: str | None = None,
        importance: int | None = None,
        tags: str | None = None,
        project_id: str | None = None,
        domain: str | None = None,
        allow_cross_domain: bool = True,
        status: str | None = None,
        source_host: str = "",
    ) -> dict[str, Any]:
        mid = int(memory_id)
        ts = now_ms()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id=?", (mid,)).fetchone()
            if not row:
                raise ValueError(f"Memory #{mid} not found")

            new_proj = row["project_id"] if project_id is None else project_id.strip()
            if not new_proj:
                raise ValueError("project_id cannot be empty")
            cur_dom = (row["domain"] or infer_domain_for_project_id(row["project_id"])).strip().lower()
            new_dom = cur_dom if project_id is None and domain is None else (
                (domain or infer_domain_for_project_id(new_proj)).strip().lower()
            )
            if new_dom not in ("personal", "work"):
                new_dom = cur_dom
            if not allow_cross_domain and new_dom != cur_dom:
                raise PermissionError(
                    f"Cross-domain update blocked: memory #{mid} belongs to '{cur_dom}', cannot reassign to '{new_dom}'."
                )
            new_content = row["content"] if content is None else content.strip()
            if not new_content:
                raise ValueError("content must not be empty")
            secret_hit = self.ext.check_secret(new_content)
            if secret_hit:
                raise ValueError(f"Rejected potential secret ({secret_hit}) in memory content")

            new_cat = row["category"] if category is None else category.strip().upper()
            if new_cat not in VALID_CATEGORIES:
                new_cat = row["category"]
            new_imp = row["importance"] if importance is None else max(1, min(int(importance), 100))
            new_tags = row["tags"] if tags is None else tags.strip()
            new_status = row["status"] if status is None else (status if status in ("active", "archived") else row["status"])
            new_hash = content_hash(new_content)

            conflict = conn.execute(
                "SELECT id FROM memories WHERE project_id=? AND content_hash=? AND id!=?",
                (new_proj, new_hash, mid),
            ).fetchone()
            if conflict:
                raise ValueError(f"目标域 `{new_proj}` 中已存在相同内容记忆 #{conflict['id']}，请直接归档当前条目。")

            new_src = source_host.strip() or row["source_host"]
            arch_reason = "" if new_status == "active" else row["archive_reason"]
            conn.execute(
                """
                UPDATE memories
                SET domain=?, project_id=?, category=?, content=?, content_hash=?, importance=?,
                    tags=?, status=?, archive_reason=?, source_host=?, updated_at=?
                WHERE id=?
                """,
                (new_dom, new_proj, new_cat, new_content, new_hash, new_imp, new_tags, new_status, arch_reason, new_src, ts, mid),
            )
            self._upsert_fts(conn, mid, new_proj, new_cat, new_tags, new_content)
            return {
                "id": mid,
                "action": "updated",
                "domain": new_dom,
                "project_id": new_proj,
                "category": new_cat,
                "importance": new_imp,
                "tags": new_tags,
                "status": new_status,
            }

    def archive_memories(self, ids: list[int], reason: str = "") -> dict[str, Any]:
        return self._set_memories_status(ids, "archived", reason=reason)

    def restore_memories(self, ids: list[int]) -> dict[str, Any]:
        return self._set_memories_status(ids, "active", reason="")

    def _set_memories_status(self, ids: list[int], status: str, reason: str = "") -> dict[str, Any]:
        clean_ids = [int(i) for i in ids if str(i).isdigit()]
        if not clean_ids:
            return {"updated": 0, "archived": 0, "restored": 0, "ids": []}
        ts = now_ms()
        with self._lock, self._connect() as conn:
            placeholders = ",".join("?" for _ in clean_ids)
            cur = conn.execute(
                f"UPDATE memories SET status=?, archive_reason=?, updated_at=? WHERE id IN ({placeholders})",
                (status, reason.strip() if status == "archived" else "", ts, *clean_ids),
            )
            if status == "active":
                rows = conn.execute(
                    f"SELECT id, project_id, category, tags, content FROM memories WHERE id IN ({placeholders})",
                    clean_ids,
                ).fetchall()
                for r in rows:
                    self._upsert_fts(conn, r["id"], r["project_id"], r["category"], r["tags"], r["content"])
        return {
            "updated": cur.rowcount,
            "archived": cur.rowcount if status == "archived" else 0,
            "restored": cur.rowcount if status == "active" else 0,
            "ids": clean_ids,
        }

    def consolidation_candidates(
        self,
        project_id: str | None = None,
        min_importance: int = 60,
        limit: int = 15,
        domain: str | None = "personal",
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 15), 50))
        clauses = ["status = 'active'", "importance >= ?"]
        params: list[Any] = [int(min_importance or 60)]
        dom = (domain or "").strip().lower()
        if dom in ("personal", "work"):
            clauses.append("domain = ?")
            params.append(dom)
        if project_id:
            clauses.append("project_id = ?")
            params.append(project_id)
        where_sql = "WHERE " + " AND ".join(clauses)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, domain, project_id, category, content, importance, source_host, tags, updated_at
                FROM memories
                {where_sql}
                ORDER BY updated_at DESC, importance DESC
                LIMIT ?
                """,
                (*params, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_notes(
        self,
        project_ids: list[str] | None = None,
        status: str = "open",
        limit: int = 20,
        max_age_days: int | None = None,
        domain: str | None = None,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 20), 100))
        clauses: list[str] = []
        params: list[Any] = []
        dom = (domain or "").strip().lower()
        if dom in ("personal", "work"):
            clauses.append("domain = ?")
            params.append(dom)
        if project_ids:
            placeholders = ",".join("?" for _ in project_ids)
            clauses.append(f"project_id IN ({placeholders})")
            params.extend(project_ids)
        if status == "open":
            clauses.append("status IN ('active', 'pending')")
        elif status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if max_age_days is not None and max_age_days > 0:
            cutoff = now_ms() - int(max_age_days * 86400000)
            clauses.append("updated_at >= ?")
            params.append(cutoff)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, domain, project_id, title, content, status, source_host, created_at, updated_at
                FROM notes
                {where_sql}
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (*params, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_note(
        self,
        content: str,
        project_id: str = "global",
        title: str = "",
        status: str = "pending",
        note_id: int | None = None,
        source_host: str = "antigravity",
        domain: str | None = None,
    ) -> dict[str, Any]:
        content = content.strip()
        if not content:
            raise ValueError("content must not be empty")
        secret_hit = self.ext.check_secret(content)
        if secret_hit:
            raise ValueError(f"Rejected potential secret ({secret_hit}) in note content")
        dom = (domain or infer_domain_for_project_id(project_id)).strip().lower()
        if dom not in ("personal", "work"):
            dom = "personal"
        st = status if status in {"active", "pending", "done", "dismissed"} else "pending"
        ch = content_hash(f"{project_id}:{content}") if dom == "personal" else content_hash(f"work:{project_id}:{content}")
        ts = now_ms()
        with self._lock, self._connect() as conn:
            if note_id:
                conn.execute(
                    """
                    UPDATE notes SET domain=?, project_id=?, title=?, content=?, content_hash=?, status=?,
                                     source_host=?, updated_at=?
                    WHERE id=?
                    """,
                    (dom, project_id, title.strip(), content, ch, st, source_host, ts, int(note_id)),
                )
                return {"id": int(note_id), "action": "updated", "domain": dom, "project_id": project_id, "status": st}

            existing = conn.execute("SELECT id FROM notes WHERE content_hash=?", (ch,)).fetchone()
            if existing:
                nid = int(existing["id"])
                conn.execute(
                    "UPDATE notes SET domain=?, title=?, status=?, updated_at=? WHERE id=?",
                    (dom, title.strip(), st, ts, nid),
                )
                return {"id": nid, "action": "updated", "domain": dom, "project_id": project_id, "status": st}

            cur = conn.execute(
                """
                INSERT INTO notes(domain, project_id, title, content, content_hash, status, source_host, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (dom, project_id, title.strip(), content, ch, st, source_host, ts, ts),
            )
            return {"id": int(cur.lastrowid), "action": "created", "domain": dom, "project_id": project_id, "status": st}

    def dismiss_notes(self, ids: list[int], status: str = "done") -> dict[str, Any]:
        clean_ids = [int(i) for i in ids if str(i).isdigit()]
        st = status if status in {"active", "pending", "done", "dismissed"} else "done"
        if not clean_ids:
            return {"updated": 0, "ids": []}
        ts = now_ms()
        with self._lock, self._connect() as conn:
            placeholders = ",".join("?" for _ in clean_ids)
            cur = conn.execute(
                f"UPDATE notes SET status=?, updated_at=? WHERE id IN ({placeholders})",
                (st, ts, *clean_ids),
            )
            return {"updated": cur.rowcount, "status": st, "ids": clean_ids}

    def get_user_profile(self, status: str = "active", domain: str | None = "personal") -> list[dict[str, Any]]:
        dom = (domain or "").strip().lower()
        clauses: list[str] = []
        params: list[Any] = []
        if dom in ("personal", "work"):
            clauses.append("domain = ?")
            params.append(dom)
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id, domain, category, content, status, source_host, updated_at FROM user_memories {where_sql} ORDER BY id DESC",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def update_user_profile(
        self,
        action: str,
        content: str = "",
        profile_id: int | None = None,
        category: str = "preference",
        source_host: str = "antigravity",
        domain: str | None = None,
    ) -> dict[str, Any]:
        explicit_dom = (domain or "").strip().lower()
        dom = explicit_dom if explicit_dom in ("personal", "work") else "personal"
        ts = now_ms()
        with self._lock, self._connect() as conn:
            if action in ("archive", "restore"):
                if not profile_id:
                    raise ValueError(f"id is required for {action}")
                st = "archived" if action == "archive" else "active"
                cur = conn.execute(
                    "UPDATE user_memories SET status=?, updated_at=? WHERE id=?",
                    (st, ts, int(profile_id)),
                )
                return {action: cur.rowcount, "id": int(profile_id), "status": st}

            content = content.strip()
            if not content:
                raise ValueError("content must not be empty")
            secret_hit = self.ext.check_secret(content)
            if secret_hit:
                raise ValueError(f"Rejected potential secret ({secret_hit}) in user profile")
            ch = content_hash(content)

            if action == "update":
                if not profile_id:
                    raise ValueError("id is required for update")
                existing_row = conn.execute("SELECT domain FROM user_memories WHERE id=?", (int(profile_id),)).fetchone()
                if not existing_row:
                    raise ValueError(f"Preference #{profile_id} not found")
                target_dom = explicit_dom if explicit_dom in ("personal", "work") else (existing_row["domain"] or "personal")
                conflict = conn.execute(
                    "SELECT id FROM user_memories WHERE domain=? AND content_hash=? AND id!=?",
                    (target_dom, ch, int(profile_id)),
                ).fetchone()
                if conflict:
                    raise ValueError(f"已存在相同内容偏好 #{conflict['id']}")
                cur = conn.execute(
                    "UPDATE user_memories SET domain=?, content=?, content_hash=?, category=?, updated_at=? WHERE id=?",
                    (target_dom, content, ch, category.strip() or "preference", ts, int(profile_id)),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"Preference #{profile_id} not found")
                return {"id": int(profile_id), "action": "updated", "domain": target_dom}

            existing = conn.execute(
                "SELECT id FROM user_memories WHERE domain=? AND content_hash=?",
                (dom, ch),
            ).fetchone()
            if existing:
                uid = int(existing["id"])
                conn.execute(
                    "UPDATE user_memories SET status='active', category=?, updated_at=? WHERE id=?",
                    (category.strip() or "preference", ts, uid),
                )
                return {"id": uid, "action": "updated", "domain": dom}
            cur = conn.execute(
                """
                INSERT INTO user_memories(domain, content, content_hash, category, status, source_host, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'active', ?, ?, ?)
                """,
                (dom, content, ch, category.strip() or "preference", source_host, ts, ts),
            )
            return {"id": int(cur.lastrowid), "action": "created", "domain": dom}


class KBStore:
    def __init__(
        self,
        kb_dir: str,
        db_path: str,
        registry: ProjectRegistry | None = None,
        ext_config: ServerOverrides | None = None,
    ) -> None:
        self.kb_dir = Path(kb_dir).resolve()
        self.db_path = db_path
        self.registry = registry
        self.ext = ext_config or (registry.ext if registry is not None else ServerOverrides())
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()
        self.reindex()

    def _raw_connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextlib.contextmanager
    def _connect(self):
        conn = self._raw_connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kb_docs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rel_path TEXT NOT NULL UNIQUE,
                    scope TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(
                    doc_id UNINDEXED,
                    search_text,
                    tokenize='unicode61'
                );
                CREATE TABLE IF NOT EXISTS kb_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS kb_revisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rel_path TEXT NOT NULL,
                    prev_sha256 TEXT DEFAULT '',
                    new_sha256 TEXT NOT NULL,
                    reason TEXT DEFAULT '',
                    source_host TEXT DEFAULT '',
                    source_memory_ids TEXT DEFAULT '[]',
                    prev_content TEXT DEFAULT '',
                    new_content TEXT DEFAULT '',
                    created_at INTEGER NOT NULL
                );
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(kb_revisions)").fetchall()}
            if "new_content" not in cols:
                conn.execute("ALTER TABLE kb_revisions ADD COLUMN new_content TEXT DEFAULT ''")

    def _detect_scope(self, rel_path: str) -> str:
        if rel_path.startswith("rules/"):
            return "rules"
        if rel_path.startswith("docs/"):
            return "infrastructure"
        if rel_path.startswith("skills/"):
            return "skills"
        return "general"

    def owner_project_for_doc(self, rel_path: str) -> str:
        """Map each KB doc/skill to its authoritative memory domain via ProjectRegistry."""
        if self.registry is not None:
            return self.registry.owner_project_for_doc(rel_path)
        low = rel_path.strip().lstrip("/").lower()
        if low.startswith("rules/") or low == "readme.md" or "knowledge-keeper" in low:
            return "global"
        for pid, pats in self.ext.doc_patterns_by_id().items():
            for dp in pats:
                if dp and dp.lower() in low:
                    return pid
        return self.ext.default_shared_project_id

    def _extract_title(self, rel_path: str, content: str) -> str:
        for line in content.splitlines()[:30]:
            s = line.strip()
            if s.startswith("# "):
                return s[2:].strip()
        return Path(rel_path).name

    def _index_single_in_conn(self, conn: sqlite3.Connection, rel: str, raw: str, ts: int, force_fts: bool = False) -> None:
        scope = self._detect_scope(rel)
        title = self._extract_title(rel, raw)
        sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        existing = conn.execute("SELECT id, sha256 FROM kb_docs WHERE rel_path=?", (rel,)).fetchone()
        if existing:
            doc_id = int(existing["id"])
            if existing["sha256"] == sha and not force_fts:
                return
            conn.execute(
                "UPDATE kb_docs SET scope=?, title=?, content=?, sha256=?, size_bytes=?, updated_at=? WHERE id=?",
                (scope, title, raw, sha, len(raw.encode("utf-8")), ts, doc_id),
            )
            conn.execute("DELETE FROM kb_fts WHERE doc_id=?", (doc_id,))
        else:
            cur = conn.execute(
                """
                INSERT INTO kb_docs(rel_path, scope, title, content, sha256, size_bytes, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (rel, scope, title, raw, sha, len(raw.encode("utf-8")), ts),
            )
            doc_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO kb_fts(doc_id, search_text) VALUES (?, ?)",
            (doc_id, tokenize_for_fts(f"{rel} {scope} {title}\n{raw}")),
        )

    def reindex(self) -> dict[str, Any]:
        """Incremental reindex preserving stable `kb_docs.id` values."""
        allowed_exts = {".md", ".txt", ".json", ".yaml", ".yml"}
        seen_rels: set[str] = set()
        ts = now_ms()
        with self._lock, self._connect() as conn:
            if self.kb_dir.is_dir():
                for root, dirs, files in os.walk(self.kb_dir):
                    dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in {"node_modules", "__pycache__"})
                    for fname in sorted(files):
                        if fname.startswith("."):
                            continue
                        fpath = Path(root) / fname
                        if fpath.suffix.lower() not in allowed_exts:
                            continue
                        rel = fpath.relative_to(self.kb_dir).as_posix()
                        if not (rel == "README.md" or rel.startswith(("rules/", "docs/", "skills/"))):
                            continue
                        try:
                            raw = fpath.read_text(encoding="utf-8", errors="replace")
                        except Exception:
                            continue
                        if len(raw) > 1_000_000:
                            continue
                        seen_rels.add(rel)
                        self._index_single_in_conn(conn, rel, raw, ts)

            existing_rows = conn.execute("SELECT id, rel_path FROM kb_docs").fetchall()
            for r in existing_rows:
                if r["rel_path"] not in seen_rels:
                    conn.execute("DELETE FROM kb_fts WHERE doc_id=?", (r["id"],))
                    conn.execute("DELETE FROM kb_docs WHERE id=?", (r["id"],))

            conn.execute(
                "INSERT OR REPLACE INTO kb_meta(key, value) VALUES ('last_indexed_ms', ?)",
                (str(ts),),
            )
        return {"indexed_docs": len(seen_rels), "last_indexed_ms": ts}

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM kb_docs").fetchone()[0]
            by_scope = {
                r["scope"]: r["cnt"]
                for r in conn.execute("SELECT scope, COUNT(*) AS cnt FROM kb_docs GROUP BY scope").fetchall()
            }
            skills_cnt = conn.execute("SELECT COUNT(*) FROM kb_docs WHERE rel_path LIKE 'skills/%/SKILL.md'").fetchone()[0]
            rev_cnt = conn.execute("SELECT COUNT(*) FROM kb_revisions").fetchone()[0]
            meta = conn.execute("SELECT value FROM kb_meta WHERE key='last_indexed_ms'").fetchone()
        return {
            "kb_docs": total,
            "cloud_skills": skills_cnt,
            "kb_revisions": rev_cnt,
            "by_scope": by_scope,
            "last_indexed_ms": int(meta["value"]) if meta else 0,
        }

    def recent_revisions(self, rel_path: str | None = None, limit: int = 12) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 12), 50))
        with self._connect() as conn:
            if rel_path:
                rows = conn.execute(
                    """
                    SELECT id, rel_path, prev_sha256, new_sha256, reason, source_host, source_memory_ids, created_at
                    FROM kb_revisions
                    WHERE rel_path=?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (rel_path.strip().lstrip("/"), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, rel_path, prev_sha256, new_sha256, reason, source_host, source_memory_ids, created_at
                    FROM kb_revisions
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["source_memory_ids"] = json.loads(d["source_memory_ids"] or "[]")
            except Exception:
                d["source_memory_ids"] = []
            out.append(d)
        return out

    def revision_diff(self, revision_id: int) -> dict[str, Any]:
        with self._connect() as conn:
            rev = conn.execute(
                "SELECT id, rel_path, prev_sha256, new_sha256, reason, source_host, prev_content, new_content, created_at FROM kb_revisions WHERE id=?",
                (int(revision_id),),
            ).fetchone()
            if not rev:
                raise ValueError(f"Revision #{revision_id} not found")
            after = rev["new_content"] or ""
            if not after:
                nxt = conn.execute(
                    "SELECT prev_content FROM kb_revisions WHERE rel_path=? AND id>? ORDER BY id ASC LIMIT 1",
                    (rev["rel_path"], rev["id"]),
                ).fetchone()
                if nxt and nxt["prev_content"]:
                    after = nxt["prev_content"]
                else:
                    cur_doc = conn.execute("SELECT content FROM kb_docs WHERE rel_path=?", (rev["rel_path"],)).fetchone()
                    after = cur_doc["content"] if cur_doc else ""
        before = rev["prev_content"] or ""
        diff_lines = list(
            difflib.unified_diff(
                before.splitlines(),
                after.splitlines(),
                fromfile=f"a/{rev['rel_path']} (变更前)",
                tofile=f"b/{rev['rel_path']} (rev#{rev['id']})",
                lineterm="",
                n=3,
            )
        )
        return {
            "id": int(rev["id"]),
            "rel_path": rev["rel_path"],
            "reason": rev["reason"],
            "source_host": rev["source_host"],
            "created_at": rev["created_at"],
            "can_rollback": bool(rev["prev_content"]),
            "diff": "\n".join(diff_lines) if diff_lines else "(无文本差异)",
        }

    def rollback_revision(self, revision_id: int, source_host: str = "panel") -> dict[str, Any]:
        with self._connect() as conn:
            rev = conn.execute(
                "SELECT id, rel_path, prev_sha256, prev_content FROM kb_revisions WHERE id=?",
                (int(revision_id),),
            ).fetchone()
        if not rev:
            raise ValueError(f"Revision #{revision_id} not found")
        if not rev["prev_content"]:
            raise ValueError(f"Revision #{revision_id} has no previous content snapshot to restore")
        return self.upsert_doc(
            rel_path=rev["rel_path"],
            content=rev["prev_content"],
            reason=f"Rollback rev#{revision_id}",
            mode="replace",
            source_host=source_host,
        )

    def list_docs(self, scope: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if scope:
                rows = conn.execute(
                    "SELECT rel_path, scope, title, size_bytes, updated_at FROM kb_docs WHERE scope=? ORDER BY rel_path",
                    (scope,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT rel_path, scope, title, size_bytes, updated_at FROM kb_docs ORDER BY scope, rel_path"
                ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["owner_scope"] = self.owner_project_for_doc(d["rel_path"])
            out.append(d)
        return out

    def list_skills(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT rel_path, content, size_bytes, updated_at FROM kb_docs WHERE rel_path LIKE 'skills/%/SKILL.md' ORDER BY rel_path"
            ).fetchall()
            ref_rows = conn.execute(
                "SELECT rel_path FROM kb_docs WHERE rel_path LIKE 'skills/%' AND rel_path NOT LIKE 'skills/%/SKILL.md' ORDER BY rel_path"
            ).fetchall()
        refs_by_skill: dict[str, list[str]] = {}
        for r in ref_rows:
            parts = r["rel_path"].split("/")
            if len(parts) >= 3:
                refs_by_skill.setdefault(parts[1], []).append(r["rel_path"])
        skills = []
        for r in rows:
            folder = r["rel_path"].split("/")[1]
            name, desc = parse_skill_frontmatter(r["content"])
            skills.append(
                {
                    "name": name or folder,
                    "rel_path": r["rel_path"],
                    "owner_scope": self.owner_project_for_doc(r["rel_path"]),
                    "description": desc[:260],
                    "references_count": len(refs_by_skill.get(folder, [])),
                    "size_bytes": r["size_bytes"],
                    "updated_at": r["updated_at"],
                }
            )
        return skills

    def get_skill(self, skill_name: str) -> dict[str, Any]:
        clean = skill_name.strip().strip("/")
        if not clean or "/" in clean or ".." in clean:
            raise ValueError(f"Invalid skill name: {skill_name}")
        rel = f"skills/{clean}/SKILL.md"
        with self._connect() as conn:
            row = conn.execute(
                "SELECT rel_path, title, content, sha256, size_bytes, updated_at FROM kb_docs WHERE rel_path=?",
                (rel,),
            ).fetchone()
            if not row:
                raise FileNotFoundError(f"Cloud skill not found: {clean}")
            ref_rows = conn.execute(
                "SELECT rel_path, title, size_bytes FROM kb_docs WHERE rel_path LIKE ? AND rel_path != ? ORDER BY rel_path",
                (f"skills/{clean}/%", rel),
            ).fetchall()
        name, desc = parse_skill_frontmatter(row["content"])
        refs = [dict(r) for r in ref_rows]
        return {
            "name": name or clean,
            "description": desc,
            "rel_path": row["rel_path"],
            "owner_scope": self.owner_project_for_doc(row["rel_path"]),
            "sha256": row["sha256"],
            "updated_at": row["updated_at"],
            "references": refs,
            "references_hint": "Use `kb_read(path=<rel_path>)` to read any file listed in `references`." if refs else "",
            "content": row["content"],
        }

    def upsert_doc(
        self,
        rel_path: str,
        content: str,
        reason: str = "",
        mode: str = "replace",
        section_heading: str = "",
        source_host: str = "antigravity",
        source_memory_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        rel = rel_path.strip().lstrip("/")
        if not rel or ".." in rel.split("/") or not rel.startswith(ALLOWED_WRITE_PREFIXES):
            raise ValueError(f"Path must start with one of {ALLOWED_WRITE_PREFIXES} and contain no '..': {rel}")
        if not rel.endswith((".md", ".txt")):
            raise ValueError("Only .md and .txt KB documents may be updated via kb_upsert")
        secret_hit = self.ext.check_secret(content)
        if secret_hit:
            raise ValueError(f"Rejected potential secret ({secret_hit}) in KB update")

        target = (self.kb_dir / rel).resolve()
        if not str(target).startswith(str(self.kb_dir) + os.sep):
            raise ValueError("Resolved target escapes KB_DIR")

        ts = now_ms()
        with self._lock, self._connect() as conn:
            prev_content = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
            prev_sha = hashlib.sha256(prev_content.encode("utf-8")).hexdigest() if prev_content else ""

            if mode == "append_section":
                heading = (section_heading or "## Live Project Memory Updates").strip()
                if prev_content:
                    new_content = insert_into_markdown_section(prev_content, heading, content)
                else:
                    clean_h = heading if heading.startswith("#") else f"## {heading}"
                    new_content = f"# {Path(rel).stem}\n\n{clean_h}\n\n{content.strip()}\n"
            else:
                new_content = content if content.endswith("\n") else content + "\n"

            new_sha = hashlib.sha256(new_content.encode("utf-8")).hexdigest()
            if new_sha == prev_sha:
                return {"rel_path": rel, "action": "unchanged", "sha256": new_sha}

            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                cur_dir = target.parent
                while cur_dir != self.kb_dir and str(cur_dir).startswith(str(self.kb_dir)):
                    os.chmod(cur_dir, 0o755)
                    cur_dir = cur_dir.parent
            except OSError:
                pass
            tmp_path = target.with_suffix(target.suffix + ".tmp")
            tmp_path.write_text(new_content, encoding="utf-8")
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, target)

            self._index_single_in_conn(conn, rel, new_content, ts, force_fts=True)
            conn.execute(
                "INSERT OR REPLACE INTO kb_meta(key, value) VALUES ('last_indexed_ms', ?)",
                (str(ts),),
            )
            cur = conn.execute(
                """
                INSERT INTO kb_revisions(rel_path, prev_sha256, new_sha256, reason, source_host, source_memory_ids, prev_content, new_content, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rel,
                    prev_sha,
                    new_sha,
                    reason.strip(),
                    source_host,
                    json.dumps(source_memory_ids or []),
                    prev_content[:1_000_000],
                    new_content[:1_000_000],
                    ts,
                ),
            )
            rev_id = int(cur.lastrowid)

        return {
            "rel_path": rel,
            "action": "updated" if prev_sha else "created",
            "revision_id": rev_id,
            "sha256": new_sha,
            "size_bytes": len(new_content.encode("utf-8")),
        }

    def search_docs(self, query: str, scope: str | None = None, limit: int = 8) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 8), 30))
        q_clean = (query or "").strip()
        if not q_clean:
            return self.list_docs(scope)[:limit]
        strict_q, broad_q = build_fts_queries(q_clean, synonym_groups=self.ext.synonym_groups)
        results: dict[int, dict[str, Any]] = {}
        with self._connect() as conn:
            for expr in [strict_q, broad_q]:
                if not expr or len(results) >= limit:
                    continue
                if scope:
                    rows = conn.execute(
                        """
                        SELECT d.id, d.rel_path, d.scope, d.title, d.content, d.size_bytes,
                               bm25(kb_fts) AS score
                        FROM kb_fts
                        JOIN kb_docs d ON d.id = kb_fts.doc_id
                        WHERE kb_fts MATCH ? AND d.scope = ?
                        ORDER BY score ASC
                        LIMIT ?
                        """,
                        (expr, scope, limit * 2),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT d.id, d.rel_path, d.scope, d.title, d.content, d.size_bytes,
                               bm25(kb_fts) AS score
                        FROM kb_fts
                        JOIN kb_docs d ON d.id = kb_fts.doc_id
                        WHERE kb_fts MATCH ?
                        ORDER BY score ASC
                        LIMIT ?
                        """,
                        (expr, limit * 2),
                    ).fetchall()
                for r in rows:
                    if r["id"] in results:
                        continue
                    excerpt = self._make_excerpt(r["content"], q_clean)
                    results[r["id"]] = {
                        "rel_path": r["rel_path"],
                        "scope": r["scope"],
                        "owner_scope": self.owner_project_for_doc(r["rel_path"]),
                        "title": r["title"],
                        "size_bytes": r["size_bytes"],
                        "excerpt": excerpt,
                        "_score": float(r["score"]) - (3.0 if q_clean.lower() in r["content"].lower() else 0.0),
                    }
        ranked = sorted(results.values(), key=lambda x: x["_score"])[:limit]
        for item in ranked:
            item.pop("_score", None)
        return ranked

    def _make_excerpt(self, content: str, query: str) -> str:
        low = content.lower()
        idx = low.find(query.lower())
        if idx < 0:
            for part in query.split():
                idx = low.find(part.lower())
                if idx >= 0:
                    break
        if idx < 0:
            return content[:320].strip()
        start = max(0, idx - 120)
        end = min(len(content), idx + 280)
        return content[start:end].strip()

    def read_doc(self, rel_path: str, start_line: int = 1, end_line: int = 250, include_raw: bool = False) -> dict[str, Any]:
        rel = rel_path.strip().lstrip("/")
        if ".." in rel.split("/"):
            raise ValueError("Invalid path")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT rel_path, scope, title, content, sha256, size_bytes, updated_at FROM kb_docs WHERE rel_path=?",
                (rel,),
            ).fetchone()
        if not row:
            raise FileNotFoundError(f"KB document not found: {rel}")
        lines = row["content"].splitlines()
        total_lines = len(lines)
        s = max(1, int(start_line or 1))
        e = min(total_lines, max(s, int(end_line or 250)))
        sliced = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1)) if total_lines else ""
        out: dict[str, Any] = {
            "rel_path": row["rel_path"],
            "scope": row["scope"],
            "owner_scope": self.owner_project_for_doc(row["rel_path"]),
            "title": row["title"],
            "sha256": row["sha256"],
            "updated_at": row["updated_at"],
            "total_lines": total_lines,
            "start_line": s,
            "end_line": e,
            "content": sliced,
        }
        if include_raw:
            out["raw_content"] = row["content"]
        return out


MEMORY_TOOLS = [
    {
        "name": "brain_bootstrap",
        "description": "One-call session initializer for any coding agent: resolves `cwd` against the authoritative ProjectRegistry (`personal` | `work` dual-domain strict isolation + secret-path block) and returns domain- & project-scoped open notes, top project rules, and cloud skill index.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "cwd": {"type": "string", "description": "Current workspace path (e.g. '/Users/dev/projects/my-app' or '/Users/dev/Workspace/client-app')."},
                "project_id": {"type": "string", "description": "Optional explicit canonical project_id (e.g. 'my-org/web-app' or 'work/client-app')."},
                "query": {"type": "string", "description": "Optional current task keywords for targeted recall."},
            },
        },
    },
    {
        "name": "memory_search",
        "description": "Search domain- & project-isolated memories using CJK+English hybrid BM25. Strictly isolated per domain (`personal` vs `work`) and project by default.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search keywords or phrase (Chinese or English). Leave empty to list top memories in scope."},
                "project_id": {"type": "string", "description": "Canonical project slug: e.g. 'my-org/web-app', 'shared', 'work/client-app', 'work/shared'."},
                "cwd": {"type": "string", "description": "Optional workspace path to auto-resolve domain and project_id via ProjectRegistry."},
                "domain": {"type": "string", "enum": ["personal", "work"], "description": "Optional explicit domain scope ('personal' or 'work')."},
                "category": {"type": "string", "description": "Optional category: PROJECT_RULES, ARCHITECTURE, CONSTRAINTS, CONFIG_VALUES, NAMING, TROUBLESHOOTING, DECISION."},
                "status": {"type": "string", "enum": ["active", "archived", "all"], "default": "active"},
                "include_infra": {"type": "boolean", "default": False, "description": "Also include shared baseline memories within the SAME domain ('shared' for personal, 'work/shared' for work)."},
                "cross_project": {"type": "boolean", "default": False, "description": "Explicit opt-in to search across projects within the active domain ONLY (never crosses personal<->work)."},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
        },
    },
    {
        "name": "memory_write",
        "description": "Store or update a verified memory in its strictly isolated domain & project scope (`personal` or `work`). Always rejects plaintext passwords, tokens, and secret-path workspaces.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Canonical project slug (e.g. 'my-org/web-app', 'shared', 'work/client-app', 'work/shared')."},
                "cwd": {"type": "string", "description": "Optional workspace path used to validate domain isolation and resolve project_id."},
                "domain": {"type": "string", "enum": ["personal", "work"]},
                "content": {"type": "string", "description": "Concise, verified technical fact or rule (no plaintext passwords or secrets; reference secret store keys instead)."},
                "category": {"type": "string", "enum": sorted(VALID_CATEGORIES), "default": "PROJECT_RULES"},
                "importance": {"type": "integer", "default": 60, "minimum": 1, "maximum": 100},
                "tags": {"type": "string", "description": "Optional comma-separated tags."},
                "source_host": {"type": "string", "default": "client"},
                "promote_to_kb_path": {"type": "string", "description": "Personal domain ONLY: optional KB/skill rel_path to immediately append & reindex."},
                "promote_section": {"type": "string", "description": "Optional heading used when promote_to_kb_path is set."},
            },
            "required": ["project_id", "content"],
        },
    },
    {
        "name": "memory_update",
        "description": "Update an existing memory in place by ID (content, category, importance, tags, project_id, or status='active'/'archived') without creating duplicate entries.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "integer", "description": "Target memory ID to update in place."},
                "content": {"type": "string"},
                "category": {"type": "string", "enum": sorted(VALID_CATEGORIES)},
                "importance": {"type": "integer", "minimum": 1, "maximum": 100},
                "tags": {"type": "string"},
                "project_id": {"type": "string"},
                "status": {"type": "string", "enum": ["active", "archived"]},
                "source_host": {"type": "string"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "memory_move",
        "description": "Move one or more memories to another canonical project_id (deduplicating automatically if already present).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}},
                "target_project_id": {"type": "string"},
            },
            "required": ["ids", "target_project_id"],
        },
    },
    {
        "name": "memory_archive",
        "description": "Archive outdated or already-consolidated memories by ID so L4 stays lean.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}},
                "reason": {"type": "string"},
            },
            "required": ["ids"],
        },
    },
    {
        "name": "memory_list_projects",
        "description": "List canonical project_ids, dual-domain isolation rules, and active/archived memory counts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "domain": {"type": "string", "enum": ["personal", "work"]},
            },
        },
    },
    {
        "name": "memory_promote_to_kb",
        "description": "Real-time Dev Brain Hub update: promote verified project memories into a cloud KB doc or cloud Skill (immediate FTS reindex + lossless revision audit), and optionally archive promoted L4 memories.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_ids": {"type": "array", "items": {"type": "integer"}, "description": "IDs of verified memories to promote."},
                "target_path": {"type": "string", "description": "Target KB rel_path under rules/, docs/infrastructure/, or skills/."},
                "section_heading": {"type": "string", "default": "## Live Project Memory Updates"},
                "summary": {"type": "string", "description": "Optional distilled markdown text replacing raw memory bullets."},
                "archive_promoted": {"type": "boolean", "default": True},
                "source_host": {"type": "string", "default": "antigravity"},
            },
            "required": ["memory_ids", "target_path"],
        },
    },
    {
        "name": "memory_consolidate_candidates",
        "description": "List recent high-importance active memories along with suggested cloud KB/skill target paths.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "min_importance": {"type": "integer", "default": 60},
                "limit": {"type": "integer", "default": 12, "minimum": 1, "maximum": 30},
            },
        },
    },
    {
        "name": "note_list",
        "description": "List domain-isolated pending/active follow-up notes and deferred intentions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "project_id": {"type": "string"},
                "cwd": {"type": "string"},
                "domain": {"type": "string", "enum": ["personal", "work"]},
                "status": {"type": "string", "enum": ["open", "active", "pending", "done", "dismissed", "all"], "default": "open"},
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
            },
        },
    },
    {
        "name": "note_upsert",
        "description": "Create or update a domain-isolated cross-device pending follow-up note.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "project_id": {"type": "string"},
                "cwd": {"type": "string"},
                "domain": {"type": "string", "enum": ["personal", "work"]},
                "title": {"type": "string", "default": ""},
                "status": {"type": "string", "enum": ["active", "pending", "done", "dismissed"], "default": "pending"},
                "id": {"type": "integer"},
                "source_host": {"type": "string", "default": "antigravity"},
            },
            "required": ["content"],
        },
    },
    {
        "name": "note_dismiss",
        "description": "Update status of one or more follow-up notes (done, dismissed, or reopen as pending/active).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "integer"}},
                "status": {"type": "string", "enum": ["active", "pending", "done", "dismissed"], "default": "done"},
            },
            "required": ["ids"],
        },
    },
    {
        "name": "user_profile_get",
        "description": "Retrieve cross-device collaboration preferences, acceptance criteria, and workflow habits for the resolved domain (`personal` or `work`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["active", "archived", "all"], "default": "active"},
                "domain": {"type": "string", "enum": ["personal", "work", "all"]},
                "cwd": {"type": "string"},
            },
        },
    },
    {
        "name": "user_profile_update",
        "description": "Add, update, archive, or restore a collaboration preference entry in the resolved domain (`personal` or `work`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["add", "update", "archive", "restore"]},
                "content": {"type": "string"},
                "id": {"type": "integer"},
                "domain": {"type": "string", "enum": ["personal", "work"]},
                "cwd": {"type": "string"},
                "category": {"type": "string", "default": "preference"},
                "source_host": {"type": "string", "default": "antigravity"},
            },
            "required": ["action"],
        },
    },
]

KB_TOOLS = [
    {
        "name": "skill_list",
        "description": "List all operational SOP skills hosted in the Dev Brain Hub cloud KB (no local installation needed).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "skill_get",
        "description": "Fetch a cloud skill's full SKILL.md and reference index from the Dev Brain Hub, enriched ONLY with memories matching that skill's domain (use `kb_read` to read any file in `references`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Skill folder name from skill_list."},
                "project_id": {"type": "string", "description": "Optional explicit project filter for live memory overlays."},
                "include_live_memories": {"type": "boolean", "default": True},
            },
            "required": ["name"],
        },
    },
    {
        "name": "kb_search",
        "description": "Search the unified sanitized knowledge base (L0 rules, L2 infrastructure docs, and L3 cloud skills).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "scope": {"type": "string", "enum": ["rules", "infrastructure", "skills"]},
                "limit": {"type": "integer", "default": 8, "minimum": 1, "maximum": 30},
            },
            "required": ["query"],
        },
    },
    {
        "name": "kb_list",
        "description": "List available documents in the unified knowledge base.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "enum": ["rules", "infrastructure", "skills"]},
            },
        },
    },
    {
        "name": "kb_read",
        "description": "Read a specific line range from a KB document or skill reference file, with domain-isolated live memory overlays.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "start_line": {"type": "integer", "default": 1, "minimum": 1},
                "end_line": {"type": "integer", "default": 250, "minimum": 1},
                "include_live_memories": {"type": "boolean", "default": True},
            },
            "required": ["path"],
        },
    },
    {
        "name": "kb_upsert",
        "description": "Live-update or append to a section of a sanitized KB doc or cloud skill directly in the Dev Brain Hub (secret-checked, full-snapshot revision-audited, immediately reindexed).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Relative path under rules/, docs/infrastructure/, or skills/."},
                "content": {"type": "string", "description": "Full markdown (mode='replace') or section block (mode='append_section')."},
                "reason": {"type": "string", "description": "Why this doc/skill is being updated."},
                "mode": {"type": "string", "enum": ["replace", "append_section"], "default": "append_section"},
                "section_heading": {"type": "string", "default": "## Live Project Memory Updates"},
                "source_host": {"type": "string", "default": "antigravity"},
            },
            "required": ["path", "content", "reason"],
        },
    },
    {
        "name": "kb_rollback",
        "description": "Losslessly roll back a cloud KB document or skill to its exact state prior to `revision_id`.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "revision_id": {"type": "integer"},
            },
            "required": ["revision_id"],
        },
    },
    {
        "name": "kb_stats",
        "description": "Return indexed document/skill counts, revision count, and recent live updates.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

UNIFIED_TOOLS = MEMORY_TOOLS + KB_TOOLS


class DevMCPApp:
    def __init__(
        self,
        mem_store: MemoryStore,
        kb_store: KBStore,
        registry: ProjectRegistry,
        verifier: ApiKeyVerifier,
        panel_mode: str = "loopback",
        ext_config: ServerOverrides | None = None,
    ) -> None:
        self.mem = mem_store
        self.kb = kb_store
        self.registry = registry
        self.verifier = verifier
        self.ext = ext_config or registry.ext
        self.panel_mode = panel_mode if panel_mode in ("loopback", "token", "disabled") else "loopback"
        self.panel_token = secrets.token_urlsafe(24)

    def db_bytes_total(self) -> int:
        total = 0
        for base in (self.mem.db_path, self.kb.db_path):
            for suffix in ("", "-wal", "-shm"):
                fp = Path(base + suffix)
                if fp.is_file():
                    total += fp.stat().st_size
        return total

    def handle_rpc(
        self,
        endpoint: str,
        payload: dict[str, Any],
        caller_name: str = "unknown",
        host_hint: str = "",
        header_cwd: str = "",
    ) -> tuple[int, dict[str, Any] | None]:
        req_id = payload.get("id")
        method = payload.get("method", "")
        params = payload.get("params") or {}

        if req_id is None and method.startswith("notifications/"):
            return HTTPStatus.ACCEPTED, None

        if method == "initialize":
            server_names = {
                "brain": "dev-brain",
                "memory": "dev-memory",
                "kb": "dev-kb",
            }
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "prompts": {"listChanged": False},
                        "resources": {"listChanged": False},
                    },
                    "serverInfo": {"name": server_names.get(endpoint, "dev-brain"), "version": SERVER_VERSION},
                },
            }

        if method == "ping":
            return HTTPStatus.OK, {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            tools = UNIFIED_TOOLS if endpoint == "brain" else (MEMORY_TOOLS if endpoint == "memory" else KB_TOOLS)
            return HTTPStatus.OK, {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

        if method == "prompts/list":
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "prompts": [
                        {
                            "name": "brain-init",
                            "description": "Load L0 baseline rules, project-isolated memories, open notes, and cloud skill index for the current workspace.",
                            "arguments": [
                                {"name": "cwd", "description": "Current workspace directory", "required": False},
                                {"name": "query", "description": "Current task summary", "required": False},
                            ],
                        }
                    ]
                },
            }

        if method == "prompts/get":
            p_args = params.get("arguments") or {}
            boot = self.build_bootstrap(cwd=p_args.get("cwd") or header_cwd, query=p_args.get("query") or "")
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "description": "Dev Brain session context",
                    "messages": [
                        {
                            "role": "user",
                            "content": {"type": "text", "text": json.dumps(boot, ensure_ascii=False, indent=2)},
                        }
                    ],
                },
            }

        if method == "resources/list":
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "resources": [
                        {
                            "uri": "brain://rules/AGENTS.md",
                            "name": "L0 Global Rules (AGENTS.md)",
                            "description": "Authoritative cross-device L0 navigation baseline and redlines.",
                            "mimeType": "text/markdown",
                        },
                        {
                            "uri": "brain://projects",
                            "name": "Authoritative Project Registry",
                            "description": "Project isolation rules and local-isolated denylist.",
                            "mimeType": "application/json",
                        },
                        {
                            "uri": "brain://skills",
                            "name": "Dev Brain Hub Cloud Skills Index",
                            "description": "All cloud operational SOP skills hosted in Dev Brain Hub.",
                            "mimeType": "application/json",
                        },
                    ]
                },
            }

        if method == "resources/read":
            uri = str(params.get("uri") or "")
            if uri == "brain://rules/AGENTS.md":
                doc = self.kb.read_doc("rules/AGENTS.md", 1, 500, include_raw=True)
                txt = doc.get("raw_content", "")
                mime = "text/markdown"
            elif uri == "brain://projects":
                txt = json.dumps(self.registry.get_config(), ensure_ascii=False, indent=2)
                mime = "application/json"
            elif uri == "brain://skills":
                txt = json.dumps(self.kb.list_skills(), ensure_ascii=False, indent=2)
                mime = "application/json"
            else:
                raise ValueError(f"Unknown resource URI: {uri}")
            return HTTPStatus.OK, {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"contents": [{"uri": uri, "mimeType": mime, "text": txt}]},
            }

        if method == "tools/call":
            name = params.get("name", "")
            args = dict(params.get("arguments") or {})
            t0 = time.monotonic()
            resolved_proj = ""
            try:
                data, resolved_proj = self._dispatch_tool(endpoint, name, args, header_cwd=header_cwd, caller_name=caller_name)
                dur = int((time.monotonic() - t0) * 1000)
                self.mem.log_call(caller_name, host_hint, endpoint, name, resolved_proj, "ok", dur)
                text = json.dumps(data, ensure_ascii=False, indent=2)
                return HTTPStatus.OK, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": text}], "isError": False},
                }
            except PermissionError as exc:
                dur = int((time.monotonic() - t0) * 1000)
                self.mem.log_call(caller_name, host_hint, endpoint, name, "local-isolated", "isolated", dur, str(exc))
                return HTTPStatus.OK, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"ISOLATED_BLOCKED: {exc}"}], "isError": True},
                }
            except Exception as exc:
                dur = int((time.monotonic() - t0) * 1000)
                self.mem.log_call(caller_name, host_hint, endpoint, name, resolved_proj, "error", dur, str(exc))
                return HTTPStatus.OK, {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True},
                }

        return HTTPStatus.OK, {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def promote_memories(
        self,
        memory_ids: list[int],
        target_path: str,
        section_heading: str = "## Live Project Memory Updates",
        summary: str = "",
        archive_promoted: bool = True,
        source_host: str = "antigravity",
    ) -> dict[str, Any]:
        mids = [int(i) for i in memory_ids if str(i).isdigit()]
        rows = self.mem.get_by_ids(mids)
        if not rows:
            raise ValueError(f"No memories found for ids: {mids}")
        for r in rows:
            dom = (r.get("domain") or self.registry.domain_for_project_id(r["project_id"])).lower()
            if dom != "personal":
                raise PermissionError(
                    f"Cross-domain promotion blocked: memory #{r['id']} ({r['project_id']}) belongs to '{dom}' and cannot be promoted to personal/Git KB."
                )
        clean_summary = (summary or "").strip()
        if clean_summary:
            block = f"- [{utc_date_str()} | mem#{','.join(str(r['id']) for r in rows)}] {clean_summary}"
        else:
            block = "\n".join(
                f"- [{utc_date_str()} | {r['project_id']} | {r['category']} | mem#{r['id']}] {r['content']}"
                for r in rows
            )
        kb_res = self.kb.upsert_doc(
            rel_path=target_path,
            content=block,
            reason=f"Promoted {len(rows)} project memories: {mids}",
            mode="append_section",
            section_heading=section_heading or "## Live Project Memory Updates",
            source_host=source_host,
            source_memory_ids=[r["id"] for r in rows],
        )
        archived = None
        if archive_promoted:
            archived = self.mem.archive_memories(
                [r["id"] for r in rows],
                reason=f"promoted to {target_path} (rev#{kb_res.get('revision_id', 0)})",
            )
        return {"kb_update": kb_res, "archived_memories": archived, "project_id": rows[0]["project_id"]}

    def build_auto_recall(
        self,
        cwd: str,
        query: str,
        caller_name: str = "gateway-hook",
        host_hint: str = "",
        turn_index: int = 1,
        exclude_ids: list[int] | None = None,
        has_session_brief: bool = False,
    ) -> dict[str, Any]:
        """Demand-driven (<10ms) project-locked recall:
        - Low-signal / greeting prompts: zero memory bloat (turn 1 emits only compact anchor + recent notes if no brief; turn 2+ skips).
        - Technical prompts (turn 1 or follow-up topic shifts): strict FTS + synonym recall excluding already-injected IDs.
        """
        t0 = time.monotonic()
        ctx = self.registry.resolve(cwd=cwd)
        eff_hint = (host_hint or "").strip()
        low_cwd = (cwd or "").replace("\\", "/").lower()
        if eff_hint in ("", "gateway", "gateway-key"):
            if low_cwd.startswith(("/root/", "/opt/", "/etc/")):
                eff_hint = "linux-server"
            elif low_cwd.startswith("/users/"):
                eff_hint = "macOS"

        if ctx["isolated"]:
            dur = int((time.monotonic() - t0) * 1000)
            self.mem.log_call(caller_name, eff_hint, "auto-recall", "auto-recall", "local-isolated", "isolated", dur, ctx["reason"])
            return {"ok": True, "skipped": True, "isolated": True, "reason": ctx["reason"]}

        if not ctx["registered"] or not ctx["project_id"]:
            dur = int((time.monotonic() - t0) * 1000)
            safe_cwd_hint = sanitize_unregistered_cwd(
                cwd,
                allow_re=self.ext.dev_cwd_allow_re,
                deny_re=self.ext.personal_cwd_deny_re,
            )
            skip_detail = f"unregistered cwd: {safe_cwd_hint}" if safe_cwd_hint else "unregistered cwd (redacted)"
            self.mem.log_call(caller_name, eff_hint, "auto-recall", "auto-recall", "", "skip", dur, skip_detail)
            return {"ok": True, "skipped": True, "isolated": False, "reason": ctx["reason"]}

        proj = ctx["project_id"]
        dom = ctx["domain"]
        turn_no = max(1, int(turn_index or 1))
        clean_q = (query or "").strip()
        low_signal = is_low_signal_query(clean_q)
        search_scopes = [proj]
        if dom == "personal" and proj == self.ext.default_shared_project_id:
            search_scopes.append("global")

        hits: list[dict[str, Any]] = []
        if not low_signal:
            hits = self.mem.search_memories(
                query=clean_q,
                project_ids=search_scopes,
                domain=dom,
                status="active",
                limit=3,
                exclude_ids=exclude_ids,
            )

        # Only attach fresh (<30d) open notes on turn 1 when client has not already injected a session brief
        notes: list[dict[str, Any]] = []
        if turn_no == 1 and not has_session_brief:
            shared_pid = self.ext.default_work_shared_project_id if dom == "work" else "global"
            note_pids = [proj, shared_pid] if proj != shared_pid else [shared_pid]
            notes = self.mem.list_notes(
                project_ids=note_pids,
                domain=dom,
                status="open",
                limit=2,
                max_age_days=30,
            )

        # Turn 2+ (or turn 1 with existing brief): stay silent unless real relevant memories matched!
        if not hits and (turn_no > 1 or has_session_brief):
            dur = int((time.monotonic() - t0) * 1000)
            reason_tag = "low-signal" if low_signal else "no-new-match"
            self.mem.log_call(caller_name, eff_hint, "auto-recall", "auto-recall", proj, "skip", dur, f"t{turn_no} {reason_tag}")
            return {"ok": True, "skipped": True, "isolated": False, "domain": dom, "project_id": proj, "reason": reason_tag, "injected_ids": []}

        injected_ids = [int(h["id"]) for h in hits]
        if injected_ids:
            self.mem.record_hits(injected_ids)

        mode = "incremental" if turn_no > 1 else ("recall" if hits else "anchor")
        parts: list[str] = [f'<dev-brain-context domain="{dom}" project_id="{proj}" scope_isolation="strict" mode="{mode}">']
        if turn_no == 1 and not has_session_brief:
            parts.append(
                f'Domain: `{dom}` | Project scope: `{proj}` ({ctx.get("label", proj)}). Use `project_id="{proj}"` with `dev-brain` MCP (`memory_search`/`memory_write`) when deeper context is needed.'
            )
        if notes:
            parts.append("Recent open notes:")
            for n in notes[:2]:
                head = (n.get("title") or n["content"])[:90].replace("\n", " ")
                parts.append(f"- [note#{n['id']}] {head}")
        if hits:
            parts.append(f"Matched `{proj}` memories (historical reference; current code takes precedence):")
            for h in hits[:3]:
                parts.append(f"- [mem#{h['id']} {h['category']}] {h['content'][:180].replace(chr(10), ' ')}")
        parts.append("</dev-brain-context>")

        block = "\n".join(parts)
        dur = int((time.monotonic() - t0) * 1000)
        self.mem.log_call(
            caller_name,
            eff_hint,
            "auto-recall",
            "auto-recall",
            proj,
            "hit",
            dur,
            f"t{turn_no} {dom} {mode} memories={len(hits)} notes={len(notes)}",
        )
        return {
            "ok": True,
            "skipped": False,
            "isolated": False,
            "domain": dom,
            "project_id": proj,
            "label": ctx.get("label", proj),
            "mode": mode,
            "memories_count": len(hits),
            "notes_count": len(notes),
            "injected_ids": injected_ids,
            "block": block,
            "bytes": len(block.encode("utf-8")),
        }

    def build_bootstrap(self, cwd: str = "", project_id: str = "", query: str = "") -> dict[str, Any]:
        ctx = self.registry.resolve(cwd=cwd, explicit_project_id=project_id)
        if ctx["isolated"]:
            return {
                "isolated": True,
                "domain": "isolated",
                "action": "DO_NOT_USE_CLOUD_DEV_BRAIN",
                "reason": ctx["reason"],
            }
        if ctx.get("cross_domain_conflict"):
            return {
                "isolated": True,
                "domain": ctx.get("cwd_domain") or "isolated",
                "action": "CROSS_DOMAIN_BLOCKED",
                "reason": ctx["reason"],
            }
        proj = ctx["project_id"]
        dom = ctx["domain"]
        work_shared_pid = self.ext.default_work_shared_project_id
        shared_pid = self.ext.default_shared_project_id
        if dom == "work":
            scopes = [proj] if proj else [work_shared_pid]
            note_scopes = [proj, work_shared_pid] if proj and proj != work_shared_pid else [work_shared_pid]
        else:
            scopes = [proj] if proj else [shared_pid, "global"]
            note_scopes = [proj, "global"] if proj and proj != "global" else ["global"]
        notes = self.mem.list_notes(
            project_ids=note_scopes,
            domain=dom,
            status="open",
            limit=3,
            max_age_days=30,
        )
        clean_q = (query or "").strip()
        if clean_q:
            memories = self.mem.search_memories(query=clean_q, project_ids=scopes, domain=dom, status="active", limit=5)
        else:
            # Keep initial session brief lean: only top high-priority rules/constraints (>=85)
            memories = self.mem.search_memories(
                query="",
                project_ids=scopes,
                domain=dom,
                status="active",
                limit=2,
                categories=["PROJECT_RULES", "CONSTRAINTS", "ARCHITECTURE"],
                min_importance=85,
            )
        skills = [{"name": s["name"], "owner_scope": s["owner_scope"], "description": s["description"][:120]} for s in self.kb.list_skills()]
        return {
            "isolated": False,
            "domain": dom,
            "default_shared_project_id": shared_pid,
            "default_work_shared_project_id": work_shared_pid,
            "resolved_scope": ctx,
            "open_notes": notes,
            "top_memories": memories,
            "recent_kb_revisions": [] if dom == "work" else self.kb.recent_revisions(limit=2),
            "cloud_skills": skills,
        }

    def _live_memory_overlays(self, query_hint: str, project_ids: list[str], limit: int = 4, domain: str = "personal") -> list[dict[str, Any]]:
        hits = self.mem.search_memories(query=query_hint, project_ids=project_ids, domain=domain, status="active", limit=limit)
        return [
            {
                "id": h["id"],
                "domain": h.get("domain", domain),
                "project_id": h["project_id"],
                "category": h["category"],
                "source_host": h["source_host"],
                "content": h["content"],
                "updated_at": h["updated_at"],
            }
            for h in hits
        ]

    def _dispatch_tool(
        self,
        endpoint: str,
        name: str,
        args: dict[str, Any],
        header_cwd: str = "",
        caller_name: str = "",
    ) -> tuple[Any, str]:
        allow_mem = endpoint in ("brain", "memory")
        allow_kb = endpoint in ("brain", "kb")
        explicit_cwd = (args.get("cwd") or "").strip()
        explicit_pid = (args.get("project_id") or "").strip()
        explicit_dom = (args.get("domain") or "").strip().lower()
        eff_cwd = explicit_cwd or header_cwd.strip()

        if allow_mem:
            if name == "brain_bootstrap":
                boot = self.build_bootstrap(
                    cwd=eff_cwd,
                    project_id=explicit_pid,
                    query=args.get("query") or "",
                )
                return boot, str((boot.get("resolved_scope") or {}).get("project_id") or "")

            if name == "memory_search":
                ctx = self.registry.resolve(cwd=eff_cwd, explicit_project_id=explicit_pid or None)
                if ctx["isolated"]:
                    raise PermissionError(ctx["reason"])
                if explicit_cwd and explicit_pid and ctx["cross_domain_conflict"]:
                    raise PermissionError(ctx["reason"])
                target_domain = ctx["domain"]
                if explicit_dom in ("personal", "work"):
                    if explicit_pid and ctx["domain"] != explicit_dom:
                        raise PermissionError(f"Domain mismatch: project '{ctx['project_id']}' belongs to '{ctx['domain']}', not '{explicit_dom}'.")
                    if explicit_cwd and ctx.get("cwd_domain") and ctx["cwd_domain"] != explicit_dom:
                        raise PermissionError(f"Domain mismatch: cwd belongs to '{ctx['cwd_domain']}', not '{explicit_dom}'.")
                    target_domain = explicit_dom
                if args.get("cross_project"):
                    if not explicit_pid and not explicit_dom and ctx.get("cwd_domain"):
                        target_domain = ctx["cwd_domain"]
                    target_scopes: list[str] | None = None
                    scope_label = f"{target_domain}:cross_project:all"
                elif ctx["project_id"]:
                    target_scopes = [ctx["project_id"]]
                    if args.get("include_infra"):
                        shared_pid = self.ext.default_work_shared_project_id if target_domain == "work" else self.ext.default_shared_project_id
                        if shared_pid not in target_scopes:
                            target_scopes.append(shared_pid)
                    if target_domain == "personal" and ctx["project_id"] == self.ext.default_shared_project_id and "global" not in target_scopes:
                        target_scopes.append("global")
                    scope_label = f"{target_domain}:{','.join(target_scopes)}"
                else:
                    if target_domain == "work":
                        work_shared_pid = self.ext.default_work_shared_project_id
                        target_scopes = [work_shared_pid]
                        scope_label = f"work:{work_shared_pid}"
                    else:
                        # Conservative default when neither project_id nor registered cwd was supplied:
                        # search ONLY personal shared + global; NEVER leak vertical personal or work memories!
                        shared_pid = self.ext.default_shared_project_id
                        target_scopes = [shared_pid, "global"]
                        scope_label = f"personal:{shared_pid},global"
                rows = self.mem.search_memories(
                    query=args.get("query", ""),
                    project_ids=target_scopes,
                    domain=target_domain,
                    category=args.get("category"),
                    status=args.get("status", "active"),
                    limit=args.get("limit", 10),
                )
                if args.get("query", "").strip() and rows:
                    self.mem.record_hits([int(r["id"]) for r in rows[:5]])
                return rows, scope_label

            if name == "memory_write":
                ctx = self.registry.resolve(cwd=eff_cwd, explicit_project_id=explicit_pid or None)
                if ctx["isolated"]:
                    raise PermissionError(ctx["reason"])
                if ctx["cross_domain_conflict"]:
                    raise PermissionError(ctx["reason"])
                proj = ctx["project_id"]
                dom = ctx["domain"]
                if not proj:
                    raise ValueError("Could not resolve project_id; pass a registered project_id or cwd.")
                if explicit_dom in ("personal", "work") and explicit_dom != dom:
                    raise PermissionError(f"Domain mismatch: target project '{proj}' belongs to '{dom}', not '{explicit_dom}'.")
                explicit_src = (args.get("source_host") or "").strip()
                known_caller = caller_name if caller_name and caller_name not in ("unknown", "anonymous", "static-key") else ""
                src_host = explicit_src or known_caller or "antigravity"
                promote_path = (args.get("promote_to_kb_path") or "").strip()
                if promote_path and dom != "personal":
                    raise PermissionError("Work-domain memories cannot be promoted into personal/Git KB documents.")
                res = self.mem.write_memory(
                    project_id=proj,
                    domain=dom,
                    content=args["content"],
                    category=args.get("category", "PROJECT_RULES"),
                    importance=args.get("importance", 60),
                    tags=args.get("tags", ""),
                    source_host=src_host,
                )
                if promote_path:
                    line = f"- [{utc_date_str()} | {res['project_id']} | mem#{res['id']}] {args['content'].strip()}"
                    kb_res = self.kb.upsert_doc(
                        rel_path=promote_path,
                        content=line,
                        reason=f"Auto-promoted from memory #{res['id']}",
                        mode="append_section",
                        section_heading=args.get("promote_section") or "## Live Project Memory Updates",
                        source_host=src_host,
                        source_memory_ids=[res["id"]],
                    )
                    res["kb_live_update"] = kb_res
                elif dom == "personal":
                    related = self.kb.search_docs(args["content"][:120], limit=3)
                    res["related_kb_candidates"] = [
                        r["rel_path"]
                        for r in related
                        if r.get("owner_scope") in (proj, self.ext.default_shared_project_id, "global")
                    ]
                else:
                    res["related_kb_candidates"] = []
                return res, proj

            if name == "memory_update":
                target_pid = args.get("project_id")
                resolved_pid: str | None = None
                resolved_dom: str | None = None
                if target_pid is not None:
                    ctx = self.registry.resolve(explicit_project_id=target_pid)
                    if ctx["isolated"] or not ctx["project_id"]:
                        raise ValueError(f"Invalid project_id: {target_pid}")
                    resolved_pid = ctx["project_id"]
                    resolved_dom = ctx["domain"]
                res = self.mem.update_memory(
                    int(args["id"]),
                    content=args.get("content"),
                    category=args.get("category"),
                    importance=args.get("importance"),
                    tags=args.get("tags"),
                    project_id=resolved_pid,
                    domain=resolved_dom,
                    allow_cross_domain=False,
                    status=args.get("status"),
                    source_host=args.get("source_host") or caller_name or "antigravity",
                )
                return res, res["project_id"]

            if name == "memory_move":
                ctx = self.registry.resolve(explicit_project_id=args["target_project_id"])
                if ctx["isolated"] or not ctx["project_id"]:
                    raise ValueError(f"Invalid target_project_id: {args['target_project_id']}")
                res = self.mem.move_memories(
                    args.get("ids", []),
                    ctx["project_id"],
                    target_domain=ctx["domain"],
                    allow_cross_domain=False,
                )
                return res, ctx["project_id"]

            if name == "memory_archive":
                return self.mem.archive_memories(args.get("ids", []), args.get("reason", "")), ""

            if name == "memory_list_projects":
                dom_f = explicit_dom if explicit_dom in ("personal", "work") else None
                cfg = self.registry.get_config()
                if dom_f:
                    cfg = {
                        **cfg,
                        "projects": [p for p in cfg["projects"] if p.get("domain", "personal") == dom_f],
                    }
                return {
                    "projects": self.mem.list_projects(domain=dom_f),
                    "registry": cfg,
                }, dom_f or ""

            if name == "memory_promote_to_kb":
                res = self.promote_memories(
                    memory_ids=args.get("memory_ids", []),
                    target_path=args["target_path"],
                    section_heading=args.get("section_heading") or "## Live Project Memory Updates",
                    summary=args.get("summary") or "",
                    archive_promoted=args.get("archive_promoted", True),
                    source_host=args.get("source_host") or caller_name or "antigravity",
                )
                proj = res.pop("project_id", "")
                return res, proj

            if name == "memory_consolidate_candidates":
                cands = self.mem.consolidation_candidates(
                    project_id=args.get("project_id"),
                    min_importance=args.get("min_importance", 60),
                    limit=args.get("limit", 12),
                    domain="personal",
                )
                for c in cands:
                    hits = self.kb.search_docs(c["content"][:100], limit=2)
                    c["suggested_kb_targets"] = [h["rel_path"] for h in hits]
                return cands, str(args.get("project_id") or "")

            if name == "note_list":
                ctx = self.registry.resolve(cwd=eff_cwd, explicit_project_id=explicit_pid or None)
                if ctx["isolated"]:
                    return [], "local-isolated"
                if explicit_cwd and explicit_pid and ctx["cross_domain_conflict"]:
                    raise PermissionError(ctx["reason"])
                dom = explicit_dom if explicit_dom in ("personal", "work") else ctx["domain"]
                shared_pid = self.ext.default_work_shared_project_id if dom == "work" else "global"
                if explicit_pid:
                    pids: list[str] | None = [ctx["project_id"]] if ctx["project_id"] else [explicit_pid]
                elif ctx["project_id"]:
                    pids = [ctx["project_id"], shared_pid] if ctx["project_id"] != shared_pid else [shared_pid]
                else:
                    pids = None
                return self.mem.list_notes(
                    project_ids=pids,
                    domain=dom,
                    status=args.get("status", "open"),
                    limit=args.get("limit", 20),
                ), f"{dom}:{ctx['project_id'] or '*'}"

            if name == "note_upsert":
                ctx = self.registry.resolve(cwd=eff_cwd, explicit_project_id=explicit_pid or None)
                if ctx["isolated"]:
                    raise PermissionError(ctx["reason"])
                if ctx["cross_domain_conflict"]:
                    raise PermissionError(ctx["reason"])
                dom = explicit_dom if explicit_dom in ("personal", "work") else ctx["domain"]
                if explicit_pid and dom != ctx["domain"]:
                    raise PermissionError(f"Domain mismatch: note project '{ctx['project_id']}' belongs to '{ctx['domain']}', not '{dom}'.")
                proj = ctx["project_id"] or (self.ext.default_work_shared_project_id if dom == "work" else "global")
                return self.mem.upsert_note(
                    content=args["content"],
                    project_id=proj,
                    domain=dom,
                    title=args.get("title", ""),
                    status=args.get("status", "pending"),
                    note_id=args.get("id"),
                    source_host=args.get("source_host") or caller_name or "antigravity",
                ), proj

            if name == "note_dismiss":
                return self.mem.dismiss_notes(args.get("ids", []), args.get("status", "done")), ""

            if name == "user_profile_get":
                ctx = self.registry.resolve(cwd=eff_cwd, explicit_project_id=explicit_pid or None)
                if ctx["isolated"]:
                    raise PermissionError(ctx["reason"])
                dom = explicit_dom if explicit_dom in ("personal", "work", "all") else (ctx["domain"] or "personal")
                return self.mem.get_user_profile(args.get("status", "active"), domain=dom), f"user:{dom}"

            if name == "user_profile_update":
                ctx = self.registry.resolve(cwd=eff_cwd, explicit_project_id=explicit_pid or None)
                if ctx["isolated"]:
                    raise PermissionError(ctx["reason"])
                dom = explicit_dom if explicit_dom in ("personal", "work") else (ctx["domain"] or "personal")
                if explicit_cwd and explicit_dom and ctx.get("cwd_domain") and ctx["cwd_domain"] != explicit_dom:
                    raise PermissionError(f"Domain mismatch: cwd belongs to '{ctx['cwd_domain']}', not '{explicit_dom}'.")
                return self.mem.update_user_profile(
                    action=args["action"],
                    content=args.get("content", ""),
                    profile_id=args.get("id"),
                    category=args.get("category", "preference"),
                    source_host=args.get("source_host") or caller_name or "antigravity",
                    domain=dom,
                ), f"user:{dom}"

        if allow_kb:
            if name == "skill_list":
                return self.kb.list_skills(), ""
            if name == "skill_get":
                skill = self.kb.get_skill(args["name"])
                owner_scope = skill["owner_scope"]
                if args.get("include_live_memories", True):
                    explicit_proj = args.get("project_id")
                    if explicit_proj:
                        ctx = self.registry.resolve(explicit_project_id=explicit_proj)
                        overlay_scopes = (
                            [ctx["project_id"]]
                            if (ctx["project_id"] and not ctx["isolated"] and ctx["domain"] == "personal")
                            else [owner_scope]
                        )
                    else:
                        overlay_scopes = [owner_scope]
                    hint = f"{skill['name'].replace('-', ' ')} {skill.get('description', '')[:80]}"
                    skill["live_memory_overlays"] = self._live_memory_overlays(hint, project_ids=overlay_scopes, limit=5, domain="personal")
                return skill, owner_scope
            if name == "kb_search":
                return self.kb.search_docs(
                    query=args.get("query", ""),
                    scope=args.get("scope"),
                    limit=args.get("limit", 8),
                ), ""
            if name == "kb_list":
                return self.kb.list_docs(scope=args.get("scope")), ""
            if name == "kb_read":
                doc = self.kb.read_doc(
                    rel_path=args["path"],
                    start_line=args.get("start_line", 1),
                    end_line=args.get("end_line", 250),
                )
                owner_scope = doc["owner_scope"]
                if args.get("include_live_memories", True):
                    hint = f"{Path(doc['rel_path']).stem.replace('-', ' ')} {doc['title']}"
                    doc["live_memory_overlays"] = self._live_memory_overlays(hint, project_ids=[owner_scope], limit=4)
                return doc, owner_scope
            if name == "kb_upsert":
                res = self.kb.upsert_doc(
                    rel_path=args["path"],
                    content=args["content"],
                    reason=args.get("reason", ""),
                    mode=args.get("mode", "append_section"),
                    section_heading=args.get("section_heading") or "## Live Project Memory Updates",
                    source_host=args.get("source_host") or caller_name or "antigravity",
                )
                return res, self.kb.owner_project_for_doc(args["path"])
            if name == "kb_rollback":
                res = self.kb.rollback_revision(
                    revision_id=int(args["revision_id"]),
                    source_host=caller_name or "mcp",
                )
                return res, res.get("rel_path", "")
            if name == "kb_stats":
                st = self.kb.stats()
                st["recent_revisions"] = self.kb.recent_revisions(limit=8)
                return st, ""

        raise ValueError(f"Unknown tool '{name}' for endpoint '{endpoint}'")


def make_handler(app: DevMCPApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[dev-brain] {self.address_string()} {fmt % args}\n")

        def _is_loopback_peer(self) -> bool:
            return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

        def _is_loopback_direct(self) -> bool:
            """True only when connected directly over loopback WITHOUT reverse-proxy X-Forwarded-For."""
            forwarded = bool(self.headers.get("X-Real-IP") or self.headers.get("X-Forwarded-For"))
            return self._is_loopback_peer() and not forwarded

        def _get_session_cookie(self) -> str:
            raw = self.headers.get("Cookie", "")
            for part in raw.split(";"):
                part = part.strip()
                if "=" in part:
                    k, v = part.split("=", 1)
                    if k.strip() == "dev_brain_session":
                        return urllib.parse.unquote(v.strip())
            return ""

        def _session_cookie_header(self, clear: bool = False) -> str:
            proto = self.headers.get("X-Forwarded-Proto", "").strip().lower()
            secure_attr = "; Secure" if proto == "https" else ""
            if clear:
                return f"dev_brain_session=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0{secure_attr}"
            val = urllib.parse.quote(app.panel_token, safe="")
            return f"dev_brain_session={val}; HttpOnly; SameSite=Lax; Path=/{secure_attr}"

        def _is_panel_peer_allowed(self) -> bool:
            if app.panel_mode == "disabled":
                return False
            if app.panel_mode == "token":
                return True
            return self._is_loopback_peer()

        def _is_panel_api_authorized(self, qs: dict[str, list[str]] | None = None) -> bool:
            if app.panel_mode == "disabled":
                return False
            if app.panel_mode == "loopback" and not self._is_loopback_peer():
                return False
            tok = self.headers.get("X-Dev-Brain-Token", "").strip()
            if not tok and qs:
                tok = (qs.get("_t") or [""])[0].strip()
            if not tok:
                tok = self._get_session_cookie()
            if tok and secrets.compare_digest(tok, app.panel_token):
                return True
            if app.panel_mode == "loopback":
                return self._is_loopback_direct() and not self.headers.get("Origin")
            return False

        def _panel_headers(self) -> dict[str, str]:
            origin = self.headers.get("Origin", "")
            hdrs: dict[str, str] = {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            }
            if origin == "null" or origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:"):
                hdrs["Access-Control-Allow-Origin"] = origin
                hdrs["Access-Control-Allow-Methods"] = "GET, POST, HEAD, OPTIONS"
                hdrs["Access-Control-Allow-Headers"] = "Content-Type, X-Dev-Brain-Token"
                hdrs["Access-Control-Max-Age"] = "86400"
                hdrs["Vary"] = "Origin"
            return hdrs

        def _extract_token(self) -> str:
            auth = self.headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            return self.headers.get("x-api-key", "").strip()

        def _send_bytes(self, code: int, raw: bytes, ctype: str, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _send_json(self, code: int, body: dict[str, Any] | list[Any] | None, extra_headers: dict[str, str] | None = None) -> None:
            raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            if body is not None:
                self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _read_json_body(self, max_len: int = 2_000_000) -> Any:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > max_len:
                raise ValueError("invalid body size")
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/healthz":
                data: dict[str, Any] = {"ok": True, "service": "dev-brain", "version": SERVER_VERSION}
                data.update(app.mem.stats())
                data.update(app.kb.stats())
                self._send_json(HTTPStatus.OK, data)
                return

            if path in ("/mcp/dev-brain", "/mcp/dev-memory", "/mcp/dev-kb"):
                self._send_json(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    {"error": "Streamable HTTP POST required"},
                    {"Allow": "POST, DELETE"},
                )
                return

            # Web Console UI & static assets (controlled by DEV_BRAIN_PANEL_MODE: loopback | token | disabled)
            if self._is_panel_peer_allowed():
                if path in ("/", "/panel", "/index.html"):
                    theme = (qs.get("theme") or ["light"])[0]
                    raw_tokens = (qs.get("tokens") or [""])[0]
                    if app.panel_mode == "token":
                        key_param = (qs.get("key") or [""])[0].strip()
                        if key_param:
                            if app.verifier.verify(key_param):
                                self._send_bytes(
                                    HTTPStatus.FOUND,
                                    b"",
                                    "text/plain; charset=utf-8",
                                    {
                                        "Location": "/panel",
                                        "Set-Cookie": self._session_cookie_header(),
                                        "Cache-Control": "no-store",
                                    },
                                )
                                return
                            err_html = render_panel_login_html("Invalid API key.")
                            self._send_bytes(
                                HTTPStatus.UNAUTHORIZED,
                                b"" if getattr(self, "_head_only", False) else err_html,
                                "text/html; charset=utf-8",
                                {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                            )
                            return
                        cookie = self._get_session_cookie()
                        if not (cookie and secrets.compare_digest(cookie, app.panel_token)):
                            login_html = render_panel_login_html()
                            self._send_bytes(
                                HTTPStatus.OK,
                                b"" if getattr(self, "_head_only", False) else login_html,
                                "text/html; charset=utf-8",
                                {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                            )
                            return
                    html_bytes = render_panel_html(
                        app.panel_token,
                        theme=theme,
                        raw_tokens_b64=raw_tokens,
                        show_logout=(app.panel_mode == "token"),
                        shared_project_id=app.ext.default_shared_project_id,
                        work_shared_project_id=app.ext.default_work_shared_project_id,
                        shared_aliases=sorted(app.ext.shared_aliases_set),
                        work_shared_aliases=sorted(app.ext.work_shared_aliases_set),
                        brand_title=app.ext.panel_brand_title,
                        footer_note=app.ext.panel_footer_note,
                    )
                    self._send_bytes(
                        HTTPStatus.OK,
                        b"" if getattr(self, "_head_only", False) else html_bytes,
                        "text/html; charset=utf-8",
                        {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                    )
                    return
                if path == "/panel.css":
                    self._send_bytes(
                        HTTPStatus.OK,
                        b"" if getattr(self, "_head_only", False) else PANEL_CSS.encode("utf-8"),
                        "text/css; charset=utf-8",
                        {"Cache-Control": "no-store, no-cache, must-revalidate", "X-Content-Type-Options": "nosniff"},
                    )
                    return
                if path == "/panel.js":
                    self._send_bytes(
                        HTTPStatus.OK,
                        b"" if getattr(self, "_head_only", False) else PANEL_JS.encode("utf-8"),
                        "text/javascript; charset=utf-8",
                        {"Cache-Control": "no-store, no-cache, must-revalidate", "X-Content-Type-Options": "nosniff"},
                    )
                    return
                if path == "/bridge.js":
                    bridge_js = render_bridge_shim_js(app.ext.panel_bridge_envelope)
                    self._send_bytes(
                        HTTPStatus.OK,
                        b"" if getattr(self, "_head_only", False) else bridge_js.encode("utf-8"),
                        "text/javascript; charset=utf-8",
                        {"Cache-Control": "no-store, no-cache, must-revalidate", "X-Content-Type-Options": "nosniff"},
                    )
                    return
                if path == "/icon.svg":
                    self._send_bytes(
                        HTTPStatus.OK,
                        b"" if getattr(self, "_head_only", False) else PANEL_ICON_SVG.encode("utf-8"),
                        "image/svg+xml",
                        {"Cache-Control": "no-store, no-cache, must-revalidate", "X-Content-Type-Options": "nosniff"},
                    )
                    return
                if path.startswith("/api/panel/"):
                    ph = self._panel_headers()
                    if not self._is_panel_api_authorized(qs):
                        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "missing or invalid panel token"}, ph)
                        return
                    if path == "/api/panel/overview":
                        kind = (qs.get("kind") or [""])[0]
                        dom_f = (qs.get("domain") or [""])[0].strip().lower()
                        if dom_f not in ("personal", "work"):
                            dom_f = None
                        reg_cfg = app.registry.get_config()
                        reg_ids = app.registry.known_project_ids(domain=dom_f)
                        distinct_mem_ids = app.mem.list_distinct_project_ids(domain=dom_f)
                        all_project_ids = app.registry.known_project_ids(extra_ids=distinct_mem_ids, domain=dom_f)
                        proj_domain_map = {pid: app.registry.domain_for_project_id(pid) for pid in all_project_ids}
                        data = {
                            "ok": True,
                            "version": SERVER_VERSION,
                            **app.mem.stats(),
                            **app.kb.stats(),
                            "registered_projects_count": len(reg_cfg["projects"]),
                            "registered_project_ids": app.registry.known_project_ids(),
                            "project_ids": all_project_ids,
                            "project_domain_map": proj_domain_map,
                            "projects": app.mem.list_projects(domain=dom_f),
                            "recall_stats": app.mem.recall_stats(),
                            "recent_logs": app.mem.recent_logs(kind=kind, limit=80),
                            "db_bytes_total": app.db_bytes_total(),
                            "rss_bytes": get_rss_bytes(),
                        }
                        self._send_json(HTTPStatus.OK, data, ph)
                        return
                    if path == "/api/panel/memories":
                        q = (qs.get("query") or [""])[0]
                        st = (qs.get("status") or ["active"])[0]
                        cat = (qs.get("category") or [""])[0] or None
                        pid = (qs.get("project_id") or [""])[0]
                        dom_f = (qs.get("domain") or [""])[0].strip().lower()
                        if dom_f not in ("personal", "work"):
                            dom_f = None
                        cross = (qs.get("cross_project") or [""])[0] == "1"
                        lim = int((qs.get("limit") or ["60"])[0])
                        off = int((qs.get("offset") or ["0"])[0])
                        sort_by = (qs.get("sort") or ["importance"])[0]
                        pids = None if cross else (
                            [pid]
                            if pid
                            else (
                                [app.ext.default_work_shared_project_id]
                                if dom_f == "work"
                                else [app.ext.default_shared_project_id, "global"]
                            )
                        )
                        items, total = app.mem.search_memories_page(
                            query=q,
                            project_ids=pids,
                            domain=dom_f,
                            category=cat,
                            status=st,
                            limit=lim,
                            offset=off,
                            order_by=sort_by,
                        )
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "items": items,
                                "total": total,
                                "offset": off,
                                "limit": lim,
                                "has_more": (off + len(items)) < total,
                            },
                            ph,
                        )
                        return
                    if path == "/api/panel/user-profile":
                        st = (qs.get("status") or ["active"])[0]
                        dom_f = (qs.get("domain") or ["all"])[0].strip().lower() or "all"
                        self._send_json(HTTPStatus.OK, {"items": app.mem.get_user_profile(status=st, domain=dom_f)}, ph)
                        return
                    if path == "/api/panel/notes":
                        st = (qs.get("status") or ["open"])[0]
                        pid = (qs.get("project_id") or [""])[0].strip()
                        dom_f = (qs.get("domain") or [""])[0].strip().lower() or None
                        pids = [pid] if pid and pid != "__ALL__" else None
                        items = app.mem.list_notes(project_ids=pids, domain=dom_f, status=st, limit=100)
                        self._send_json(HTTPStatus.OK, {"items": items}, ph)
                        return
                    if path == "/api/panel/registry":
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                **app.registry.get_config(),
                                "unregistered_cwds": app.mem.recall_insights(limit=25),
                            },
                            ph,
                        )
                        return
                    if path == "/api/panel/resolve-cwd":
                        cwd = (qs.get("cwd") or [""])[0]
                        self._send_json(HTTPStatus.OK, app.registry.resolve(cwd=cwd), ph)
                        return
                    if path == "/api/panel/kb":
                        docs = app.kb.list_docs()
                        init_doc = None
                        if docs:
                            pref = next((x["rel_path"] for x in docs if x["rel_path"] == "rules/AGENTS.md"), docs[0]["rel_path"])
                            try:
                                init_doc = app.kb.read_doc(pref, 1, 2000, include_raw=True)
                            except Exception:
                                init_doc = None
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "docs": docs,
                                "initial_doc": init_doc,
                                "revisions": app.kb.recent_revisions(limit=25),
                            },
                            ph,
                        )
                        return
                    if path == "/api/panel/kb-doc":
                        rel = (qs.get("path") or [""])[0]
                        try:
                            doc = app.kb.read_doc(rel, 1, 2000, include_raw=True)
                            self._send_json(HTTPStatus.OK, doc, ph)
                        except Exception as exc:
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)}, ph)
                        return
                    if path == "/api/panel/kb-diff":
                        rev_id = int((qs.get("revision_id") or ["0"])[0])
                        try:
                            self._send_json(HTTPStatus.OK, app.kb.revision_diff(rev_id), ph)
                        except Exception as exc:
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)}, ph)
                        return
                    if path == "/api/panel/candidates":
                        pid = (qs.get("project_id") or [""])[0].strip() or None
                        cands = app.mem.consolidation_candidates(project_id=pid, min_importance=60, limit=18, domain="personal")
                        for c in cands:
                            hits = app.kb.search_docs(c["content"][:100], limit=2)
                            c["suggested_kb_targets"] = [h["rel_path"] for h in hits]
                        self._send_json(HTTPStatus.OK, {"items": cands}, ph)
                        return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_HEAD(self) -> None:
            self._head_only = True
            try:
                self.do_GET()
            finally:
                self._head_only = False

        def do_OPTIONS(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if self._is_panel_peer_allowed() and path.startswith("/api/panel/"):
                self._send_bytes(HTTPStatus.NO_CONTENT, b"", "text/plain", self._panel_headers())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_DELETE(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path in ("/mcp/dev-brain", "/mcp/dev-memory", "/mcp/dev-kb"):
                if not app.verifier.verify(self._extract_token()):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                    return
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/panel/login" and app.panel_mode == "token":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 8192:
                        raise ValueError("invalid body size")
                    raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
                    ctype = self.headers.get("Content-Type", "").lower()
                    if "application/json" in ctype:
                        key_val = str(json.loads(raw_body).get("key") or "").strip()
                    else:
                        form = urllib.parse.parse_qs(raw_body)
                        key_val = (form.get("key") or [""])[0].strip()
                except Exception:
                    key_val = ""
                if key_val and app.verifier.verify(key_val):
                    self._send_bytes(
                        HTTPStatus.SEE_OTHER,
                        b"",
                        "text/plain; charset=utf-8",
                        {
                            "Location": "/panel",
                            "Set-Cookie": self._session_cookie_header(),
                            "Cache-Control": "no-store",
                        },
                    )
                else:
                    self._send_bytes(
                        HTTPStatus.UNAUTHORIZED,
                        render_panel_login_html("Invalid API key."),
                        "text/html; charset=utf-8",
                        {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                    )
                return

            if path == "/panel/logout" and app.panel_mode == "token":
                self._send_bytes(
                    HTTPStatus.SEE_OTHER,
                    b"",
                    "text/plain; charset=utf-8",
                    {
                        "Location": "/panel",
                        "Set-Cookie": self._session_cookie_header(clear=True),
                        "Cache-Control": "no-store",
                    },
                )
                return

            # 1. Loopback-only internal auto-recall & Web Console mutation endpoints
            if path == "/internal/auto-recall" and self._is_loopback_direct():
                try:
                    body = self._read_json_body()
                    res = app.build_auto_recall(
                        cwd=str(body.get("cwd") or ""),
                        query=str(body.get("query") or ""),
                        caller_name=str(body.get("caller") or "gateway-hook"),
                        host_hint=str(body.get("origin") or ""),
                        turn_index=int(body.get("turn_index") or 1),
                        exclude_ids=body.get("exclude_ids") if isinstance(body.get("exclude_ids"), list) else None,
                        has_session_brief=bool(body.get("has_session_brief", False)),
                    )
                    self._send_json(HTTPStatus.OK, res)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path.startswith("/api/panel/") and self._is_panel_peer_allowed():
                ph = self._panel_headers()
                if not self._is_panel_api_authorized(qs):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "missing or invalid panel token"}, ph)
                    return
                try:
                    body = self._read_json_body()
                    if path == "/api/panel/memories":
                        act = body.get("action")
                        if act == "write":
                            ctx = app.registry.resolve(explicit_project_id=body["project_id"])
                            if ctx["isolated"] or not ctx["project_id"]:
                                raise ValueError(f"Invalid project_id: {body['project_id']}")
                            res = app.mem.write_memory(
                                project_id=ctx["project_id"],
                                domain=body.get("domain") or ctx["domain"],
                                content=body["content"],
                                category=body.get("category", "PROJECT_RULES"),
                                importance=body.get("importance", 70),
                                tags=body.get("tags", ""),
                                source_host="web-panel",
                            )
                        elif act == "update":
                            target_pid = body.get("project_id")
                            target_dom = body.get("domain")
                            if target_pid is not None:
                                ctx = app.registry.resolve(explicit_project_id=target_pid)
                                if ctx["isolated"] or not ctx["project_id"]:
                                    raise ValueError(f"Invalid project_id: {target_pid}")
                                target_pid = ctx["project_id"]
                                target_dom = target_dom or ctx["domain"]
                            res = app.mem.update_memory(
                                int(body["id"]),
                                content=body.get("content"),
                                category=body.get("category"),
                                importance=body.get("importance"),
                                tags=body.get("tags"),
                                project_id=target_pid,
                                domain=target_dom,
                                allow_cross_domain=True,
                                source_host="web-panel",
                            )
                        elif act == "archive":
                            res = app.mem.archive_memories(body.get("ids", []), body.get("reason", "panel"))
                        elif act == "restore":
                            res = app.mem.restore_memories(body.get("ids", []))
                        elif act == "move":
                            ctx = app.registry.resolve(explicit_project_id=body["target_project_id"])
                            if ctx["isolated"] or not ctx["project_id"]:
                                raise ValueError(f"Invalid target_project_id: {body['target_project_id']}")
                            res = app.mem.move_memories(
                                body.get("ids", []),
                                ctx["project_id"],
                                target_domain=ctx["domain"],
                                allow_cross_domain=True,
                            )
                        else:
                            raise ValueError(f"Unknown panel memory action: {act}")
                        app.mem.log_call("web-panel", "web", "panel", f"memory:{act}", str(body.get("project_id") or body.get("target_project_id") or body.get("id") or ""), "ok", 1)
                        self._send_json(HTTPStatus.OK, res, ph)
                        return
                    if path == "/api/panel/user-profile":
                        act = body.get("action")
                        if act not in ("add", "update", "archive", "restore"):
                            raise ValueError(f"Unknown user-profile action: {act}")
                        res = app.mem.update_user_profile(
                            action=act,
                            content=body.get("content", ""),
                            profile_id=body.get("id"),
                            category=body.get("category", "preference"),
                            source_host="web-panel",
                            domain=body.get("domain"),
                        )
                        app.mem.log_call("web-panel", "web", "panel", f"profile:{act}", f"user:{res.get('domain', body.get('domain') or 'personal')}", "ok", 1)
                        self._send_json(HTTPStatus.OK, res, ph)
                        return
                    if path == "/api/panel/notes":
                        act = body.get("action")
                        if act == "upsert":
                            pid = body.get("project_id", "global")
                            dom = body.get("domain") or app.registry.domain_for_project_id(pid)
                            res = app.mem.upsert_note(
                                content=body["content"],
                                project_id=pid,
                                domain=dom,
                                title=body.get("title", ""),
                                status=body.get("status", "pending"),
                                note_id=body.get("id"),
                                source_host="web-panel",
                            )
                        elif act in ("dismiss", "restore"):
                            target_st = "pending" if act == "restore" else body.get("status", "done")
                            res = app.mem.dismiss_notes(body.get("ids", []), target_st)
                        else:
                            raise ValueError(f"Unknown panel note action: {act}")
                        app.mem.log_call("web-panel", "web", "panel", f"note:{act}", str(body.get("project_id") or body.get("id") or ""), "ok", 1)
                        self._send_json(HTTPStatus.OK, res, ph)
                        return
                    if path == "/api/panel/registry":
                        res = app.registry.update_config(
                            body.get("isolated_patterns", []),
                            body.get("projects", []),
                        )
                        app.mem.log_call("web-panel", "web", "panel", "registry:update", "", "ok", 1)
                        self._send_json(HTTPStatus.OK, res, ph)
                        return
                    if path == "/api/panel/kb-save":
                        res = app.kb.upsert_doc(
                            rel_path=body["path"],
                            content=body["content"],
                            reason=body.get("reason") or "Edited in Web panel",
                            mode="replace",
                            source_host="web-panel",
                        )
                        app.mem.log_call("web-panel", "web", "panel", "kb:save", res.get("rel_path", ""), "ok", 2)
                        self._send_json(HTTPStatus.OK, res, ph)
                        return
                    if path == "/api/panel/promote":
                        res = app.promote_memories(
                            memory_ids=body.get("memory_ids", []),
                            target_path=body["target_path"],
                            section_heading=body.get("section_heading") or "## Live Project Memory Updates",
                            summary=body.get("summary") or "",
                            archive_promoted=body.get("archive_promoted", True),
                            source_host="web-panel",
                        )
                        proj = res.pop("project_id", "")
                        app.mem.log_call("web-panel", "web", "panel", "kb:promote", proj, "ok", 2)
                        self._send_json(HTTPStatus.OK, res, ph)
                        return
                    if path == "/api/panel/kb-rollback":
                        res = app.kb.rollback_revision(int(body["revision_id"]), source_host="web-panel")
                        app.mem.log_call("web-panel", "web", "panel", "kb:rollback", res.get("rel_path", ""), "ok", 2)
                        self._send_json(HTTPStatus.OK, res, ph)
                        return
                    if path == "/api/panel/reindex":
                        res = app.kb.reindex()
                        self._send_json(HTTPStatus.OK, {"ok": True, **res}, ph)
                        return
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, ph)
                    return

            # 2. Bearer-authenticated MCP & admin routes (loopback direct requests without X-Real-IP are also trusted)
            token = self._extract_token()
            if token:
                if not app.verifier.verify(token):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                    return
                caller_name = app.verifier.caller_name_for(token)
            elif self._is_loopback_direct():
                caller_name = "local-direct"
            else:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return

            if path == "/admin/kb-refresh":
                res = app.kb.reindex()
                self._send_json(HTTPStatus.OK, {"ok": True, **res})
                return

            if path == "/mcp/dev-brain":
                endpoint = "brain"
            elif path == "/mcp/dev-memory":
                endpoint = "memory"
            elif path == "/mcp/dev-kb":
                endpoint = "kb"
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return

            host_hint = self.headers.get("X-Dev-Brain-Host", "").strip()
            header_cwd = self.headers.get("X-Dev-Brain-Cwd", "").strip()

            try:
                payload = self._read_json_body()
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except Exception as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
                )
                return

            if isinstance(payload, list):
                replies = []
                for item in payload:
                    if isinstance(item, dict):
                        _, resp = app.handle_rpc(endpoint, item, caller_name=caller_name, host_hint=host_hint, header_cwd=header_cwd)
                        if resp is not None:
                            replies.append(resp)
                if not replies:
                    self._send_json(HTTPStatus.ACCEPTED, None)
                else:
                    self._send_json(HTTPStatus.OK, replies)
                return

            if not isinstance(payload, dict):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
                )
                return

            code, resp = app.handle_rpc(endpoint, payload, caller_name=caller_name, host_hint=host_hint, header_cwd=header_cwd)
            self._send_json(code, resp)

    return Handler


def _load_static_tokens(
    keys_raw: str,
    single_key: str,
    keys_file: str,
    default_config_path: Path | None = None,
) -> tuple[set[str], dict[str, str]]:
    tokens: set[str] = set()
    names: dict[str, str] = {}

    def add_tok(tok: str, name: str = "") -> None:
        clean = tok.strip()
        if not clean:
            return
        tokens.add(clean)
        if name.strip():
            names[hashlib.sha256(clean.encode("utf-8")).hexdigest()] = name.strip()

    for t in keys_raw.split(","):
        add_tok(t)
    if single_key.strip():
        add_tok(single_key)

    if keys_file and Path(keys_file).expanduser().is_file():
        fp = Path(keys_file).expanduser()
        txt = fp.read_text(encoding="utf-8", errors="replace").strip()
        if txt:
            try:
                parsed = json.loads(txt)
                if isinstance(parsed, list):
                    for item in parsed:
                        if isinstance(item, str):
                            add_tok(item)
                        elif isinstance(item, dict):
                            add_tok(str(item.get("secret") or item.get("key") or ""), str(item.get("name") or item.get("id") or ""))
                elif isinstance(parsed, dict):
                    if isinstance(parsed.get("api_key"), str):
                        add_tok(parsed["api_key"])
                    for item in parsed.get("keys") or parsed.get("api_keys") or []:
                        if isinstance(item, str):
                            add_tok(item)
                        elif isinstance(item, dict):
                            add_tok(str(item.get("secret") or item.get("key") or ""), str(item.get("name") or item.get("id") or ""))
            except json.JSONDecodeError:
                for line in txt.splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        add_tok(line)

    if not tokens and default_config_path and default_config_path.is_file():
        try:
            cfg = json.loads(default_config_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cfg, dict):
                if isinstance(cfg.get("api_key"), str):
                    add_tok(cfg["api_key"])
                for item in cfg.get("api_keys") or []:
                    if isinstance(item, str):
                        add_tok(item)
        except Exception:
            pass

    return tokens, names


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that suppresses noisy tracebacks on routine client disconnects."""

    _QUIET_ERRNOS = frozenset({errno.EPIPE, errno.ECONNRESET, errno.ECONNABORTED})

    def handle_error(self, request: Any, client_address: Any) -> None:
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        if isinstance(exc, OSError) and getattr(exc, "errno", None) in self._QUIET_ERRNOS:
            return
        super().handle_error(request, client_address)


def main() -> None:
    host = os.environ.get("DEV_BRAIN_HOST") or os.environ.get("DEV_MCP_HOST") or "127.0.0.1"
    port = int(os.environ.get("DEV_BRAIN_PORT") or os.environ.get("DEV_MCP_PORT") or "3440")
    default_base = Path.home() / ".local" / "share" / "dev-brain"
    data_dir = os.path.expanduser(
        os.environ.get("DEV_BRAIN_DATA_DIR") or os.environ.get("DEV_MCP_DATA_DIR") or str(default_base / "data")
    )
    kb_dir = os.path.expanduser(
        os.environ.get("DEV_BRAIN_KB_DIR") or os.environ.get("DEV_MCP_KB_DIR") or str(default_base / "kb")
    )
    ext_cfg_raw = os.environ.get("DEV_BRAIN_EXT_CONFIG") or os.environ.get("DEV_MCP_EXT_CONFIG") or ""
    if not ext_cfg_raw:
        for cand in (Path(data_dir) / "server_overrides.json", Path.home() / ".config" / "dev-brain" / "server_overrides.json"):
            if cand.is_file():
                ext_cfg_raw = str(cand)
                break
    ext_cfg = load_server_overrides(ext_cfg_raw or None)

    raw_auth_mode = (
        os.environ.get("DEV_BRAIN_AUTH_MODE") or os.environ.get("DEV_MCP_AUTH_MODE") or ext_cfg.auth_mode or "static"
    ).strip().lower()
    auth_mode = "static" if raw_auth_mode == "static" else "bearer_verify"
    verify_url = os.environ.get("DEV_BRAIN_VERIFY_URL") or os.environ.get("DEV_MCP_VERIFY_URL") or ext_cfg.verify_url or ""
    caller_keys_path = os.path.expanduser(
        os.environ.get("DEV_BRAIN_CALLER_KEYS_PATH")
        or os.environ.get("DEV_MCP_CALLER_KEYS_PATH")
        or ext_cfg.caller_keys_path
        or ""
    )
    panel_mode = (os.environ.get("DEV_BRAIN_PANEL_MODE") or ext_cfg.panel_mode or "loopback").strip().lower()

    static_raw = os.environ.get("DEV_BRAIN_API_KEYS") or os.environ.get("DEV_MCP_STATIC_TOKENS") or ""
    single_key = os.environ.get("DEV_BRAIN_API_KEY") or ""
    keys_file = os.environ.get("DEV_BRAIN_API_KEYS_FILE") or ""
    default_cfg = Path.home() / ".config" / "dev-brain" / "config.json"
    static_tokens, static_key_names = _load_static_tokens(
        static_raw,
        single_key,
        keys_file,
        default_config_path=default_cfg if auth_mode == "static" else None,
    )
    if auth_mode == "static" and not static_tokens:
        sys.stderr.write("[dev-brain] WARNING: no API keys configured (set DEV_BRAIN_API_KEYS or DEV_BRAIN_API_KEY).\n")
    if auth_mode == "bearer_verify" and not verify_url and not static_tokens:
        sys.stderr.write("[dev-brain] WARNING: auth_mode=bearer_verify without DEV_BRAIN_VERIFY_URL will reject Bearer tokens.\n")

    mem_store = MemoryStore(os.path.join(data_dir, "dev_memory.db"), ext_config=ext_cfg)
    registry = ProjectRegistry(os.path.join(data_dir, "project_registry.json"), ext_config=ext_cfg)
    kb_store = KBStore(kb_dir, os.path.join(data_dir, "dev_kb.db"), registry=registry, ext_config=ext_cfg)
    verifier = ApiKeyVerifier(
        auth_mode=auth_mode,
        verify_url=verify_url,
        caller_keys_path=caller_keys_path,
        static_tokens=static_tokens,
        static_key_names=static_key_names,
    )
    app = DevMCPApp(mem_store, kb_store, registry, verifier, panel_mode=panel_mode, ext_config=ext_cfg)

    httpd = QuietThreadingHTTPServer((host, port), make_handler(app))
    sys.stderr.write(
        f"[dev-brain] v{SERVER_VERSION} listening on http://{host}:{port} "
        f"(auth={auth_mode}, panel={app.panel_mode}, ext={'on' if ext_cfg_raw else 'off'}, "
        f"kb_docs={kb_store.stats()['kb_docs']}, skills={kb_store.stats()['cloud_skills']})\n"
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
