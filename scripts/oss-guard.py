#!/usr/bin/env python3
"""Open-source repository hygiene & secret guard for dev-brain-core.

Scans tracked files to ensure no plaintext secrets, private hostnames/LAN IPs,
or personal/work-only identifiers accidentally leak into the public repository.
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "server"))

from dev_mcp_server import check_secret  # noqa: E402

SKIP_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".svg", ".woff", ".woff2", ".pdf", ".tar", ".gz", ".zip",
}

FORBIDDEN_LITERALS = [
    ("private LAN IP 10.0.0.x", re.compile(r"\b10\.0\.0\.\d{1,3}\b")),
    ("Tailscale 100.x IP", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("private VPS host", re.compile(r"\b188\.239\.20\.155\b")),
    ("private domain", re.compile(r"199396\.xyz", re.I)),
    ("private upstream name", re.compile(r"\b(?:magpie-dev-brain|hw-sg|kkvps)\b", re.I)),
    ("private vault script", re.compile(r"home_network_vault", re.I)),
    ("work-only identifier", re.compile(r"(?:mobile-jira-mcp|junny-backstage|junny-qa-mcp|工作总结)", re.I)),
    ("unresolved placeholder", re.compile(r"<YOUR_REPO_URL>")),
]


def tracked_files() -> list[pathlib.Path]:
    out = subprocess.check_output(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
        text=False,
    )
    paths: list[pathlib.Path] = []
    for raw in out.split(b"\x00"):
        if not raw:
            continue
        p = REPO_ROOT / raw.decode("utf-8")
        if p.is_file():
            paths.append(p)
    return paths


def main() -> int:
    self_path = pathlib.Path(__file__).resolve()
    violations: list[str] = []

    for fp in tracked_files():
        if fp.resolve() == self_path or fp.suffix.lower() in SKIP_SUFFIXES:
            continue
        rel = fp.relative_to(REPO_ROOT).as_posix()
        text = fp.read_text(encoding="utf-8", errors="replace")

        # Skip synthetic secret fixtures inside tests/
        if not rel.startswith("tests/"):
            sec = check_secret(text)
            if sec:
                violations.append(f"{rel}: matched secret pattern ({sec})")

        for label, pat in FORBIDDEN_LITERALS:
            m = pat.search(text)
            if m:
                violations.append(f"{rel}: matched forbidden literal [{label}] -> {m.group(0)!r}")

    if violations:
        print("OSS guard FAILED:", file=sys.stderr)
        for v in violations:
            print(f"  - {v}", file=sys.stderr)
        return 1

    print(f"OSS guard PASSED ({len(tracked_files())} tracked files checked).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
