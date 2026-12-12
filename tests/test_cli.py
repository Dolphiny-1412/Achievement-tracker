from __future__ import annotations

from pathlib import Path

import pytest

from achievement_tracker.cli import format_duration, main
from achievement_tracker.processes import FakeProcessProvider, ProcessInfo


def run(db: Path, *args: str, provider: FakeProcessProvider | None = None) -> int:
    factory = (lambda: provider) if provider is not None else None
    return main(["--db", str(db), *args], provider_factory=factory)


def test_add_and_list_game(db_path: Path, capsys) -> None:
    assert run(db_path, "add-game", "Lethal Company", "--process", "Lethal Company.exe", "--alias", "LC") == 0
    assert run(db_path, "list-games") == 0
    out = capsys.readouterr().out
    assert "Lethal Company" in out
    assert "process=Lethal Company.exe" in out


def test_add_game_requires_a_rule(db_path: Path, capsys) -> None:
    assert run(db_path, "add-game", "Nothing") == 2
    assert "error" in capsys.readouterr().err


def test_duplicate_game_is_an_error_not_a_crash(db_path: Path, capsys) -> None:
    run(db_path, "add-game", "G", "--process", "g.exe")
    assert run(db_path, "add-game", "g", "--process", "g.exe") == 2
    assert "already exists" in capsys.readouterr().err


def test_add_rule_by_alias(db_path: Path, capsys) -> None:
    run(db_path, "add-game", "Zenless Zone Zero", "--process", "ZenlessZoneZero.exe", "--alias", "ZZZ")
    assert run(db_path, "add-rule", "zzz", "--process", "HYP.exe", "--exclude") == 0
    run(db_path, "list-games")
    assert "exclude process=HYP.exe" in capsys.readouterr().out


def test_monitor_once_records_session(db_path: Path, capsys) -> None:
    run(db_path, "add-game", "G", "--process", "g.exe")
    provider = FakeProcessProvider([ProcessInfo(1, "G.EXE", None, 5.0)])
    assert run(db_path, "monitor", "--once", provider=provider) == 0
    assert "started session" in capsys.readouterr().out
    assert run(db_path, "sessions") == 0
    assert "PLAYING" in capsys.readouterr().out


def test_sessions_empty(db_path: Path, capsys) -> None:
    assert run(db_path, "sessions") == 0
    assert "no sessions" in capsys.readouterr().out


def test_processes_command_shows_hidden_paths(db_path: Path, capsys) -> None:
    provider = FakeProcessProvider(
        [ProcessInfo(1, "a.exe", r"C:\a.exe", 1.0), ProcessInfo(2, "protected.exe", None, 1.0)]
    )
    assert run(db_path, "processes", provider=provider) == 0
    out = capsys.readouterr().out
    assert "<exe path hidden>" in out
    assert "1 with hidden exe path" in out


def test_processes_filter(db_path: Path, capsys) -> None:
    provider = FakeProcessProvider(
        [ProcessInfo(1, "ZenlessZoneZero.exe", None, 1.0), ProcessInfo(2, "explorer.exe", None, 1.0)]
    )
    run(db_path, "processes", "--filter", "zenless", provider=provider)
    out = capsys.readouterr().out
    assert "ZenlessZoneZero.exe" in out and "explorer.exe" not in out


@pytest.mark.parametrize(
    "seconds,expected", [(5, "5s"), (65, "1m 05s"), (3600, "1h 00m"), (3725, "1h 02m")]
)
def test_format_duration(seconds: float, expected: str) -> None:
    assert format_duration(seconds) == expected
