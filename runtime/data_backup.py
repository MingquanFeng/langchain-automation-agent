"""备份并验证恢复三份持久化 SQLite 数据库。

备份使用 SQLite 在线 backup API，包含已提交但尚未 checkpoint 的 WAL 内容。
恢复只写入新的空目录；用户可先用隔离实例验证，再决定是否切换应用数据。
"""

from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile


DATABASES = ("memory.sqlite", "store.sqlite", "runtime.sqlite3")
MANIFEST = "manifest.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_database(path: Path) -> None:
    # 快照统一转为单文件 DELETE 模式；只读校验不产生 WAL 附属文件。
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError(f"数据库完整性检查失败：{path.name}")


def _source_files(data_dir: Path) -> dict[str, Path]:
    files = {name: data_dir / name for name in DATABASES}
    if not any(path.is_file() for path in files.values()):
        raise ValueError(f"没有找到持久化数据库：{data_dir}")
    for name, path in files.items():
        if path.exists() and (not path.is_file() or path.is_symlink()):
            raise ValueError(f"数据库必须是普通文件：{name}")
    return {name: path for name, path in files.items() if path.exists()}


def backup(data_dir: Path, destination: Path) -> list[str]:
    """在线复制数据库，并在完整完成后才发布备份目录。"""
    data_dir = data_dir.expanduser().resolve()
    destination = destination.expanduser().absolute()
    sources = _source_files(data_dir)
    if destination.exists():
        raise ValueError(f"备份目标已存在：{destination}")
    if destination.is_relative_to(data_dir):
        raise ValueError("备份目标不能放在数据目录内。")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".axu-backup-", dir=destination.parent) as staging_name:
        staging = Path(staging_name)
        checksums = {}
        for name, source in sources.items():
            target = staging / name
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=10)) as reader:
                with closing(sqlite3.connect(target)) as writer:
                    reader.backup(writer)
                    writer.execute("PRAGMA journal_mode=DELETE")
            _verify_database(target)
            os.chmod(target, 0o600)
            checksums[name] = _sha256(target)
        manifest = staging / MANIFEST
        manifest.write_text(json.dumps({"version": 1, "sha256": checksums}, indent=2), encoding="utf-8")
        os.chmod(manifest, 0o600)
        staging.rename(destination)
    return list(sources)


def restore(archive: Path, destination: Path) -> list[str]:
    """校验来源并恢复到不存在的目录，绝不覆盖已有数据。"""
    if archive.expanduser().is_symlink():
        raise ValueError(f"备份目录不能是符号链接：{archive}")
    archive = archive.expanduser().resolve()
    destination = destination.expanduser().absolute()
    if not archive.is_dir():
        raise ValueError(f"备份目录无效：{archive}")
    if destination.exists():
        raise ValueError(f"恢复目标已存在：{destination}")
    if destination.is_relative_to(archive):
        raise ValueError("恢复目标不能放在备份目录内。")
    if (archive / MANIFEST).is_symlink():
        raise ValueError("备份清单不能是符号链接。")
    metadata = json.loads((archive / MANIFEST).read_text(encoding="utf-8"))
    checksums = metadata.get("sha256") if isinstance(metadata, dict) and metadata.get("version") == 1 else None
    if not isinstance(checksums, dict) or not checksums or set(checksums) - set(DATABASES):
        raise ValueError("备份清单格式无效。")
    for name, checksum in checksums.items():
        path = archive / name
        if path.is_symlink() or not path.is_file() or not isinstance(checksum, str) or _sha256(path) != checksum:
            raise ValueError(f"备份文件校验失败：{name}")
        _verify_database(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".axu-restore-", dir=destination.parent) as staging_name:
        staging = Path(staging_name)
        for name in checksums:
            target = staging / name
            shutil.copyfile(archive / name, target)
            os.chmod(target, 0o600)
            _verify_database(target)
        staging.rename(destination)
    return list(checksums)


def main() -> None:
    parser = argparse.ArgumentParser(description="阿序 SQLite 数据备份与隔离恢复")
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("backup", "restore"):
        subparser = commands.add_parser(command)
        subparser.add_argument("source", type=Path, help="数据目录或备份目录")
        subparser.add_argument("destination", type=Path, help="新的备份目录或恢复目录")
    args = parser.parse_args()
    try:
        names = backup(args.source, args.destination) if args.command == "backup" else restore(args.source, args.destination)
    except (OSError, sqlite3.Error, ValueError, json.JSONDecodeError) as exc:
        parser.exit(1, f"{type(exc).__name__}: {exc}\n")
    print(f"{args.command} 完成：{args.destination}（{', '.join(names)}）")


if __name__ == "__main__":
    main()
