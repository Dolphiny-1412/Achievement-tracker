from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from achievement_tracker import db, paths
from achievement_tracker.backup import (
    EXPORT_VERSION,
    BackupError,
    backup_database,
    export_snapshot,
    restore_database,
    write_export_json,
)
from achievement_tracker.cli import main as cli_main
from achievement_tracker.processes import FakeProcessProvider, ProcessInfo
from achievement_tracker.registry import (
    RegistryError,
    add_alias,
    add_executable,
    add_game,
    list_games,
    list_rules,
    load_matcher,
    relocate_drive,
)
from achievement_tracker.sessions import SessionTracker
from achievement_tracker.unlocks import evaluate_database, list_unlocks


# -- Portable vs installed mode -----------------------------------------------


def test_portable_flag_switches_only_base_data_dir(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv(paths.ENV_DB, raising=False)
    monkeypatch.setenv(paths.ENV_APP_DIR, str(tmp_path))

    assert paths.is_portable() is False
    assert paths.default_data_dir() == paths.installed_data_dir()

    (tmp_path / paths.PORTABLE_FLAG_NAME).write_text("", encoding="utf-8")
    assert paths.is_portable() is True
    assert paths.default_data_dir() == tmp_path / "data"
    assert paths.default_db_path() == tmp_path / "data" / "tracker.db"
    assert paths.default_backups_dir() == tmp_path / "data" / "backups"

    # Explicit ACHIEVEMENT_TRACKER_DB override still wins
    custom = tmp_path / "override.db"
    monkeypatch.setenv(paths.ENV_DB, str(custom))
    assert paths.default_db_path() == custom


# -- Online SQLite backup & verified restore ----------------------------------


def test_online_backup_while_wal_connection_is_open(conn: sqlite3.Connection, db_path: Path, tmp_path: Path, clock) -> None:
    """Backup must capture live WAL writes while the primary connection stays open."""
    gid = add_game(conn, "Balatro", clock=clock)
    add_executable(conn, gid, process_name="Balatro.exe", clock=clock)
    tracker = SessionTracker(conn, FakeProcessProvider([ProcessInfo(1, "Balatro.exe", None, 1.0)]), clock=clock)
    tracker.poll()
    evaluate_database(conn, clock=clock)

    backup_file = tmp_path / "backups" / "live.db"
    res = backup_database(db_path, backup_file)
    assert res.destination == backup_file.resolve()
    assert res.size_bytes > 0
    assert res.schema_version == 16

    # Verify the standalone backup contains all live WAL writes without needing -wal files
    check = db.open_database(backup_file)
    try:
        assert [g.name for g in list_games(check)] == ["Balatro"]
        assert len(list_unlocks(check)) == 2
    finally:
        check.close()


def test_backup_refuses_missing_or_same_path(db_path: Path, conn: sqlite3.Connection, tmp_path: Path) -> None:
    with pytest.raises(BackupError):
        backup_database(tmp_path / "missing.db", tmp_path / "out.db")
    with pytest.raises(BackupError):
        backup_database(db_path, db_path)


def test_restore_replaces_database_and_writes_safety_backup(db_path: Path, tmp_path: Path, clock) -> None:
    conn = db.open_database(db_path)
    try:
        add_game(conn, "Saved Game", clock=clock)
    finally:
        conn.close()

    snap = tmp_path / "snap.db"
    backup_database(db_path, snap)

    # Mutate the live DB after taking the backup
    conn = db.open_database(db_path)
    try:
        add_game(conn, "Accidental Extra", clock=clock)
        assert len(list_games(conn)) == 2
    finally:
        conn.close()

    res = restore_database(snap, db_path, safety_backup=True, clock=clock)
    assert res.safety_backup is not None and res.safety_backup.is_file()
    assert res.schema_version == 16

    # Live DB is back to 1 game, while the safety backup kept both!
    conn = db.open_database(db_path)
    try:
        assert [g.name for g in list_games(conn)] == ["Saved Game"]
    finally:
        conn.close()
    safety_conn = db.open_database(res.safety_backup)
    try:
        assert {g.name for g in list_games(safety_conn)} == {"Saved Game", "Accidental Extra"}
    finally:
        safety_conn.close()


def test_restore_rejects_corrupt_empty_and_newer_schema(db_path: Path, conn: sqlite3.Connection, tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"definitely not a sqlite database")
    with pytest.raises(BackupError):
        restore_database(corrupt, db_path)

    empty_sqlite = tmp_path / "empty.db"
    c = sqlite3.connect(str(empty_sqlite))
    c.execute("CREATE TABLE unrelated (x INT)")
    c.close()
    with pytest.raises(BackupError):
        restore_database(empty_sqlite, db_path)

    future = tmp_path / "future.db"
    backup_database(db_path, future)
    fc = sqlite3.connect(str(future))
    fc.execute("PRAGMA user_version = 999")
    fc.close()
    with pytest.raises(db.SchemaTooNewError):
        restore_database(future, db_path)


def test_restore_auto_migrates_older_v2_backup(tmp_path: Path, clock) -> None:
    v2_dir = tmp_path / "migs_v2"
    v2_dir.mkdir()
    for name in ("001_initial.sql", "002_session_heartbeat.sql"):
        (v2_dir / name).write_text((db.MIGRATIONS_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")

    old_backup = tmp_path / "v2.db"
    c = db.connect(old_backup)
    try:
        assert db.migrate(c, v2_dir) == 2
        c.execute("INSERT INTO games (name, created_at) VALUES ('Old Game', '2026-01-01T00:00:00.000Z')")
    finally:
        c.close()

    target = tmp_path / "restored.db"
    res = restore_database(old_backup, target, safety_backup=False, clock=clock)
    assert res.schema_version == 16
    restored = db.open_database(target)
    try:
        assert [g.name for g in list_games(restored)] == ["Old Game"]
    finally:
        restored.close()


# -- Versioned JSON export ----------------------------------------------------


def test_versioned_json_export_contains_all_tables(conn: sqlite3.Connection, tmp_path: Path, clock) -> None:
    gid = add_game(conn, "Zenless Zone Zero", clock=clock)
    add_alias(conn, gid, "ZZZ")
    add_executable(conn, gid, install_dir=r"F:\HoYoPlay\games\ZenlessZoneZero Game", clock=clock)
    tracker = SessionTracker(
        conn,
        FakeProcessProvider(
            [ProcessInfo(1, "ZenlessZoneZero.exe", r"F:\HoYoPlay\games\ZenlessZoneZero Game\ZenlessZoneZero.exe", 1.0)]
        ),
        clock=clock,
    )
    tracker.poll()
    evaluate_database(conn, clock=clock)

    out = write_export_json(conn, tmp_path / "export.json", clock=clock)
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["export_version"] == EXPORT_VERSION == 1
    assert data["schema_version"] == 16
    assert data["games"][0]["name"] == "Zenless Zone Zero"
    assert data["games"][0]["aliases"] == ["ZZZ"]
    assert data["games"][0]["executables"][0]["install_dir"] == r"F:\HoYoPlay\games\ZenlessZoneZero Game"
    assert len(data["sessions"]) == 1
    assert len(data["achievement_unlocks"]) == 2
    assert export_snapshot(conn, clock=clock)["export_version"] == 1


# -- Removable drive-letter resilience ----------------------------------------


def test_portable_drive_placeholder_matches_any_windows_drive(conn: sqlite3.Connection, clock) -> None:
    portal = add_game(conn, "Portal", clock=clock)
    add_executable(conn, portal, install_dir=r"{DRIVE}:\Games\Portal", clock=clock)
    balatro = add_game(conn, "Balatro", clock=clock)
    add_executable(conn, balatro, exe_path=r"{DRIVE}:\Games\Balatro\Balatro.exe", clock=clock)

    m = load_matcher(conn)
    assert m.match(ProcessInfo(1, "hl2.exe", r"E:\Games\Portal\hl2.exe", 1.0)) == {portal}
    assert m.match(ProcessInfo(2, "hl2.exe", r"G:\Games\Portal\bin\hl2.exe", 1.0)) == {portal}
    # Strict directory boundary still enforced
    assert m.match(ProcessInfo(3, "portal2.exe", r"G:\Games\Portal 2\portal2.exe", 1.0)) == set()
    # Exact exe_path with {DRIVE}
    assert m.match(ProcessInfo(4, "Balatro.exe", r"H:\Games\Balatro\Balatro.exe", 1.0)) == {balatro}
    assert m.match(ProcessInfo(5, "Balatro.exe", r"H:\Other\Balatro.exe", 1.0)) == set()
    # Hidden path or POSIX path without drive letter never matches {DRIVE}
    assert m.match(ProcessInfo(6, "Balatro.exe", None, 1.0)) == set()
    assert m.match(ProcessInfo(7, "Balatro.exe", "/Games/Balatro/Balatro.exe", 1.0)) == set()


def test_relocate_drive_updates_only_target_drive(conn: sqlite3.Connection, clock) -> None:
    a = add_game(conn, "USB Game", clock=clock)
    b = add_game(conn, "Local Game", clock=clock)
    add_executable(conn, a, exe_path=r"E:\Games\A\A.exe", clock=clock)
    add_executable(conn, a, install_dir=r"e:/Games/A", clock=clock)
    add_executable(conn, b, exe_path=r"C:\Games\B\B.exe", clock=clock)

    assert relocate_drive(conn, "E", "G") == 2
    rules_a = list_rules(conn, a)
    assert rules_a[0].exe_path == r"G:\Games\A\A.exe"
    assert rules_a[1].install_dir == "G:/Games/A"
    assert list_rules(conn, b)[0].exe_path == r"C:\Games\B\B.exe"

    # Converting to {DRIVE} makes it match any drive letter
    assert relocate_drive(conn, "G", "{DRIVE}") == 2
    assert list_rules(conn, a)[0].exe_path == r"{DRIVE}:\Games\A\A.exe"
    assert load_matcher(conn).match(ProcessInfo(1, "A.exe", r"Z:\Games\A\A.exe", 1.0)) == {a}

    with pytest.raises(RegistryError):
        relocate_drive(conn, "12", "G")


# -- CLI end-to-end -----------------------------------------------------------


def test_cli_status_backup_restore_export_and_relocate(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv(paths.ENV_DB, raising=False)
    monkeypatch.setenv(paths.ENV_APP_DIR, str(tmp_path))
    (tmp_path / paths.PORTABLE_FLAG_NAME).write_text("", encoding="utf-8")

    assert cli_main(["add-game", "USB Game", "--dir", r"E:\Games\USB"]) == 0
    assert cli_main(["status"]) == 0
    st = capsys.readouterr().out
    assert "mode:       portable" in st
    assert "1 games" in st

    bkp = tmp_path / "my-backup.db"
    exp = tmp_path / "my-export.json"
    assert cli_main(["backup", "--out", str(bkp)]) == 0
    assert bkp.is_file()
    assert cli_main(["export", "--out", str(exp)]) == 0
    assert json.loads(exp.read_text(encoding="utf-8"))["export_version"] == 1

    assert cli_main(["relocate-drive", "E", "{DRIVE}"]) == 0
    assert "updated 1 rule(s)" in capsys.readouterr().out

    assert cli_main(["restore", str(bkp), "--no-safety-backup"]) == 0
    assert "restored:" in capsys.readouterr().out
