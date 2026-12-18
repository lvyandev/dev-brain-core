#!/usr/bin/env python3
"""Consistent online SQLite hot backup for Dev Brain Server.

Creates a verified .tar.gz archive containing:
  - data/dev_memory.db (via sqlite3.Connection.backup + PRAGMA quick_check)
  - data/dev_kb.db     (via sqlite3.Connection.backup + PRAGMA quick_check)
  - data/project_registry.json
  - kb/                (knowledge base & skills tree)

Retains the latest N archives (default 14) and updates `latest.tar.gz`.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path


def backup_sqlite(src_path: Path, dst_path: Path) -> None:
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=15.0)
    dst = sqlite3.connect(str(dst_path))
    try:
        src.backup(dst)
        check = dst.execute("PRAGMA quick_check").fetchone()
        if not check or check[0] != "ok":
            raise RuntimeError(f"SQLite quick_check failed for {src_path.name}: {check}")
    finally:
        dst.close()
        src.close()


def main() -> int:
    default_base = Path.home() / ".local" / "share" / "dev-brain"
    ap = argparse.ArgumentParser(description="Consistent hot backup for Dev Brain data and live KB.")
    ap.add_argument("--data-dir", default=os.environ.get("DEV_BRAIN_DATA_DIR", str(default_base / "data")))
    ap.add_argument("--kb-dir", default=os.environ.get("DEV_BRAIN_KB_DIR", str(default_base / "kb")))
    ap.add_argument("--out-dir", default=str(default_base / "backups"))
    ap.add_argument("--keep", type=int, default=14)
    args = ap.parse_args()

    data_dir = Path(os.path.expanduser(args.data_dir))
    kb_dir = Path(os.path.expanduser(args.kb_dir))
    out_dir = Path(os.path.expanduser(args.out_dir))
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    final_path = out_dir / f"dev-brain-{stamp}.tar.gz"
    tmp_archive = out_dir / f".dev-brain-{stamp}.tar.gz.tmp"

    with tempfile.TemporaryDirectory(prefix="dev-brain-bak-") as td:
        stage = Path(td)
        for db_name in ("dev_memory.db", "dev_kb.db"):
            src_db = data_dir / db_name
            if src_db.is_file():
                backup_sqlite(src_db, stage / db_name)
        reg = data_dir / "project_registry.json"
        if reg.is_file():
            shutil.copy2(reg, stage / "project_registry.json")

        with tarfile.open(tmp_archive, "w:gz") as tar:
            for item in sorted(stage.iterdir()):
                tar.add(item, arcname=f"data/{item.name}")
            if kb_dir.is_dir():
                tar.add(kb_dir, arcname="kb")

    os.chmod(tmp_archive, 0o600)
    os.replace(tmp_archive, final_path)

    latest = out_dir / "latest.tar.gz"
    tmp_link = out_dir / ".latest.tar.gz.tmp"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    tmp_link.symlink_to(final_path.name)
    os.replace(tmp_link, latest)

    archives = sorted(out_dir.glob("dev-brain-*.tar.gz"), reverse=True)
    for old in archives[max(1, args.keep) :]:
        old.unlink(missing_ok=True)

    print(f"OK backup={final_path} size={final_path.stat().st_size} kept={min(len(archives), args.keep)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
