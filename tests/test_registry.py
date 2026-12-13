from __future__ import annotations

import sqlite3

import pytest

from achievement_tracker.processes import ProcessInfo
from achievement_tracker.registry import (
    Matcher,
    RegistryError,
    add_alias,
    add_executable,
    add_game,
    find_game,
    list_games,
    load_matcher,
    normalize_path,
    rename_game,
)


def proc(name: str, exe: str | None = None, pid: int = 100, ct: float = 1.0) -> ProcessInfo:
    return ProcessInfo(pid=pid, name=name, exe_path=exe, create_time=ct)


def test_add_and_list_games_sorted_case_insensitively(conn: sqlite3.Connection, clock) -> None:
    add_game(conn, "zenless Zone Zero", clock=clock)
    add_game(conn, "Elden Ring Nightreign", clock=clock)
    add_game(conn, "Lethal Company", clock=clock)
    assert [g.name for g in list_games(conn)] == [
        "Elden Ring Nightreign",
        "Lethal Company",
        "zenless Zone Zero",
    ]


def test_duplicate_game_name_rejected_case_insensitively(conn: sqlite3.Connection, clock) -> None:
    add_game(conn, "Lethal Company", clock=clock)
    with pytest.raises(RegistryError):
        add_game(conn, "lethal company", clock=clock)


def test_empty_game_name_rejected(conn: sqlite3.Connection, clock) -> None:
    with pytest.raises(RegistryError):
        add_game(conn, "   ", clock=clock)


def test_rule_needs_name_or_path(conn: sqlite3.Connection, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    with pytest.raises(RegistryError):
        add_executable(conn, game, clock=clock)


def test_rule_process_name_must_not_be_a_path(conn: sqlite3.Connection, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    with pytest.raises(RegistryError):
        add_executable(conn, game, process_name=r"C:\Games\G.exe", clock=clock)


def test_rule_for_unknown_game_rejected(conn: sqlite3.Connection, clock) -> None:
    with pytest.raises(RegistryError):
        add_executable(conn, 999, process_name="x.exe", clock=clock)


def test_find_game_by_name_or_alias(conn: sqlite3.Connection, clock) -> None:
    game = add_game(conn, "Zenless Zone Zero", clock=clock)
    add_alias(conn, game, "ZZZ")
    assert find_game(conn, "zenless zone zero").id == game
    assert find_game(conn, "zzz").id == game
    assert find_game(conn, "nope") is None


def test_duplicate_alias_rejected(conn: sqlite3.Connection, clock) -> None:
    a = add_game(conn, "A", clock=clock)
    b = add_game(conn, "B", clock=clock)
    add_alias(conn, a, "short")
    with pytest.raises(RegistryError):
        add_alias(conn, b, "SHORT")


def test_matcher_name_is_case_insensitive(conn: sqlite3.Connection, clock) -> None:
    game = add_game(conn, "Lethal Company", clock=clock)
    add_executable(conn, game, process_name="Lethal Company.exe", clock=clock)
    m = load_matcher(conn)
    assert m.match(proc("lethal company.EXE")) == {game}
    assert m.match(proc("other.exe")) == set()


def test_matcher_path_ignores_case_and_slashes(conn: sqlite3.Connection, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    add_executable(conn, game, exe_path=r"C:\Games\G\G.exe", clock=clock)
    m = load_matcher(conn)
    assert m.match(proc("G.exe", "c:/games//g/g.EXE")) == {game}
    assert m.match(proc("G.exe", r"D:\Other\G.exe")) == set()


def test_path_rule_never_matches_hidden_path(conn: sqlite3.Connection, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    add_executable(conn, game, exe_path=r"C:\Games\G.exe", clock=clock)
    assert load_matcher(conn).match(proc("G.exe", None)) == set()


def test_name_rule_still_matches_hidden_path(conn: sqlite3.Connection, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    add_executable(conn, game, process_name="G.exe", clock=clock)
    assert load_matcher(conn).match(proc("G.exe", None)) == {game}


def test_rule_with_name_and_path_requires_both(conn: sqlite3.Connection, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    add_executable(conn, game, process_name="G.exe", exe_path=r"C:\Games\G.exe", clock=clock)
    m = load_matcher(conn)
    assert m.match(proc("G.exe", r"C:\Games\G.exe")) == {game}
    assert m.match(proc("G.exe", r"C:\Elsewhere\G.exe")) == set()


def test_excluded_rule_wins(conn: sqlite3.Connection, clock) -> None:
    game = add_game(conn, "G", clock=clock)
    add_executable(conn, game, process_name="G.exe", clock=clock)
    add_executable(conn, game, exe_path=r"C:\Launcher\G.exe", excluded=True, clock=clock)
    m = load_matcher(conn)
    assert m.match(proc("G.exe", r"C:\Games\G.exe")) == {game}
    assert m.match(proc("G.exe", r"C:\Launcher\G.exe")) == set()


def test_exclusion_only_affects_its_own_game(conn: sqlite3.Connection, clock) -> None:
    a = add_game(conn, "A", clock=clock)
    b = add_game(conn, "B", clock=clock)
    add_executable(conn, a, process_name="shared.exe", clock=clock)
    add_executable(conn, b, process_name="shared.exe", clock=clock)
    add_executable(conn, b, process_name="shared.exe", excluded=True, clock=clock)
    assert load_matcher(conn).match(proc("shared.exe")) == {a}


def test_matcher_reports_all_candidates() -> None:
    from achievement_tracker.registry import ExecutableRule

    m = Matcher(
        [
            ExecutableRule(1, "game.exe", None, False),
            ExecutableRule(2, "game.exe", None, False),
        ]
    )
    assert m.match(proc("game.exe")) == {1, 2}


def test_normalize_path() -> None:
    assert normalize_path(r"C:\Games\\X\ ") == "c:/games/x"


def test_install_dir_matches_nested_exe_and_respects_boundary(conn: sqlite3.Connection, clock) -> None:
    portal = add_game(conn, "Portal", clock=clock)
    portal2 = add_game(conn, "Portal 2", clock=clock)
    add_executable(conn, portal, install_dir=r"E:\SteamLibrary\steamapps\common\Portal", clock=clock)
    add_executable(conn, portal2, install_dir=r"E:\SteamLibrary\steamapps\common\Portal 2", clock=clock)
    m = load_matcher(conn)

    # Exact folder + nested binary match
    assert m.match(proc("hl2.exe", r"E:\SteamLibrary\steamapps\common\Portal\hl2.exe")) == {portal}
    assert m.match(proc("sub.exe", r"e:/steamlibrary/steamapps/common/portal/bin/win64/sub.exe")) == {portal}
    # Strict directory boundary: ".../Portal" must NEVER match ".../Portal 2/portal2.exe"
    assert m.match(proc("portal2.exe", r"E:\SteamLibrary\steamapps\common\Portal 2\portal2.exe")) == {portal2}
    # Hidden exe_path never matches install_dir
    assert m.match(proc("hl2.exe", None)) == set()


def test_install_dir_with_excluded_helper_process(conn: sqlite3.Connection, clock) -> None:
    zzz = add_game(conn, "Zenless Zone Zero", clock=clock)
    add_executable(conn, zzz, install_dir=r"F:\HoYoPlay\games\ZenlessZoneZero Game", clock=clock)
    add_executable(conn, zzz, process_name="ZFGameBrowser.exe", excluded=True, clock=clock)
    m = load_matcher(conn)

    assert m.match(proc("ZenlessZoneZero.exe", r"F:\HoYoPlay\games\ZenlessZoneZero Game\ZenlessZoneZero.exe")) == {zzz}
    assert m.match(
        proc("ZFGameBrowser.exe", r"F:\HoYoPlay\games\ZenlessZoneZero Game\Plugins\ZFGameBrowser.exe")
    ) == set()


def test_rename_game_preserves_id_and_rejects_duplicate(conn: sqlite3.Connection, clock) -> None:
    a = add_game(conn, "Old Name", clock=clock)
    add_game(conn, "Taken", clock=clock)
    rename_game(conn, a, "New Name")
    assert find_game(conn, "New Name").id == a
    assert find_game(conn, "Old Name") is None
    with pytest.raises(RegistryError):
        rename_game(conn, a, "taken")
    with pytest.raises(RegistryError):
        rename_game(conn, a, "  ")
    with pytest.raises(RegistryError):
        rename_game(conn, 9999, "Ghost")
