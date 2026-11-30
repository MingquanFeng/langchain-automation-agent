"""验证 SQLite WAL 快照、隔离恢复和损坏备份拒绝。"""

import json
import sqlite3
import subprocess
import sys

import pytest

from runtime.data_backup import backup, restore


def test_backup_restores_committed_wal_data(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    live = sqlite3.connect(data / "runtime.sqlite3")
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("CREATE TABLE sample (value TEXT)")
    live.execute("INSERT INTO sample VALUES ('运行历史')")
    live.commit()
    try:
        archive = tmp_path / "archive"
        assert backup(data, archive) == ["runtime.sqlite3"]
        restored = tmp_path / "restored"
        assert restore(archive, restored) == ["runtime.sqlite3"]
        with sqlite3.connect(restored / "runtime.sqlite3") as connection:
            assert connection.execute("SELECT value FROM sample").fetchone() == ("运行历史",)
        assert not list(archive.glob("*-wal"))
        assert (restored / "runtime.sqlite3").stat().st_mode & 0o777 == 0o600
    finally:
        live.close()


def test_restore_refuses_tampering_and_existing_target(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    with sqlite3.connect(data / "memory.sqlite") as connection:
        connection.execute("CREATE TABLE checkpoint (value TEXT)")
    archive = tmp_path / "archive"
    backup(data, archive)
    (archive / "memory.sqlite").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="校验失败"):
        restore(archive, tmp_path / "restored")
    assert not (tmp_path / "restored").exists()
    (tmp_path / "restored").mkdir()
    with pytest.raises(ValueError, match="已存在"):
        restore(archive, tmp_path / "restored")


def test_backup_manifest_rejects_unexpected_database_name(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    (archive / "manifest.json").write_text(json.dumps({"version": 1, "sha256": {"../bad": "x"}}))
    with pytest.raises(ValueError, match="格式无效"):
        restore(archive, tmp_path / "restored")


def test_cli_round_trip_three_databases(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    for name in ("memory.sqlite", "store.sqlite", "runtime.sqlite3"):
        with sqlite3.connect(data / name) as connection:
            connection.execute("CREATE TABLE sample (value TEXT)")
            connection.execute("INSERT INTO sample VALUES (?)", (name,))
    archive, restored = tmp_path / "archive", tmp_path / "restored"
    for command, source, target in (("backup", data, archive), ("restore", archive, restored)):
        subprocess.run(
            [sys.executable, "-m", "runtime.data_backup", command, str(source), str(target)],
            check=True, capture_output=True, text=True,
        )
    for name in ("memory.sqlite", "store.sqlite", "runtime.sqlite3"):
        with sqlite3.connect(restored / name) as connection:
            assert connection.execute("SELECT value FROM sample").fetchone() == (name,)
