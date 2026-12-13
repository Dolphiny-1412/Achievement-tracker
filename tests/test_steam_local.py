from __future__ import annotations

import struct
from datetime import datetime, timezone
from pathlib import Path

import pytest

from achievement_tracker.cli import main as cli_main
from achievement_tracker.registry import add_game, set_external_id
from achievement_tracker.steam_local import (
    LocalSteamError,
    parse_binary_vdf,
    read_local_steam_achievements,
    steamid64_to_account_id,
)
from achievement_tracker.unlocks import list_unlocks


def _encode_bvdf(mapping: dict) -> bytes:
    """Tiny encoder for building synthetic Valve binary VDF test fixtures."""
    out = bytearray()
    for key, val in mapping.items():
        kbytes = key.encode("utf-8") + b"\x00"
        if isinstance(val, dict):
            out.append(0x00)
            out.extend(kbytes)
            out.extend(_encode_bvdf(val))
            out.append(0x08)
        elif isinstance(val, str):
            out.append(0x01)
            out.extend(kbytes)
            out.extend(val.encode("utf-8") + b"\x00")
        elif isinstance(val, int):
            out.append(0x02)
            out.extend(kbytes)
            out.extend(struct.pack("<i", val))
        elif isinstance(val, float):
            out.append(0x03)
            out.extend(kbytes)
            out.extend(struct.pack("<f", val))
        else:
            raise TypeError(type(val))
    return bytes(out)


def test_steamid64_to_account_id_and_bvdf_roundtrip() -> None:
    assert steamid64_to_account_id("76561198981666242") == "1021400514"
    assert steamid64_to_account_id("1021400514") == "1021400514"
    with pytest.raises(LocalSteamError):
        steamid64_to_account_id("not-a-number")

    payload = {"root": {"name": "Test", "count": 42, "nested": {"flag": 1}}}
    raw = _encode_bvdf(payload) + b"\x08"
    assert parse_binary_vdf(raw) == payload

    # Truncated / invalid binary VDF raises LocalSteamError cleanly
    with pytest.raises(LocalSteamError):
        parse_binary_vdf(b"\x01unterminated")
    with pytest.raises(LocalSteamError):
        parse_binary_vdf(b"\x02num\x00\x01\x02")


def test_read_local_steam_achievements_parses_bits_timestamps_and_blank_icons(
    tmp_path: Path,
) -> None:
    stats_dir = tmp_path / "stats"
    stats_dir.mkdir()
    appid = "2622380"
    acct = "1021400514"

    schema = {
        appid: {
            "stats": {
                "1": {
                    "type": "ACHIEVEMENTS",
                    "bits": {
                        "0": {
                            "name": "ACH_FIRST",
                            "display": {
                                "name": {"english": "Nightreign", "japanese": "ナイトレイン"},
                                "desc": {"english": "Obtained all achievements."},
                                "icon": "aaa.jpg",
                                "icon_gray": "aaa_gray.jpg",
                            },
                        },
                        "2": {
                            "name": "ACH_LOCKED",
                            "display": {
                                "name": {"english": "Locked One"},
                                "desc": {"english": "Not yet earned."},
                                "icon": "bbb.jpg",
                                "icon_gray": "",  # blank gray icon must map to None
                            },
                        },
                    },
                },
                "2": {
                    "type": "INT",
                    "name": "PROGRESS_COUNTER",
                },
            }
        }
    }
    unlock_ts = 1773115053
    user_stats = {
        "cache": {
            "crc": 12345,
            "1": {
                "data": 0b0001,  # bit 0 unlocked, bit 2 locked
                "AchievementTimes": {"0": unlock_ts},
            },
        }
    }
    (stats_dir / f"UserGameStatsSchema_{appid}.bin").write_bytes(_encode_bvdf(schema) + b"\x08")
    (stats_dir / f"UserGameStats_{acct}_{appid}.bin").write_bytes(_encode_bvdf(user_stats) + b"\x08")

    items = read_local_steam_achievements(appid, stats_dir=stats_dir, steam_id="76561198981666242")
    by_key = {i.key: i for i in items}
    assert set(by_key.keys()) == {"ACH_FIRST", "ACH_LOCKED"}

    first = by_key["ACH_FIRST"]
    assert first.title == "Nightreign"
    assert first.description == "Obtained all achievements."
    assert first.achieved is True
    assert first.unlocked_at == datetime.fromtimestamp(unlock_ts, tz=timezone.utc)
    assert first.icon_url == f"https://shared.fastly.steamstatic.com/community_assets/images/apps/{appid}/aaa.jpg"
    assert first.icon_locked_url == f"https://shared.fastly.steamstatic.com/community_assets/images/apps/{appid}/aaa_gray.jpg"
    assert first.payload["source_method"] == "local_steam_cache"

    locked = by_key["ACH_LOCKED"]
    assert locked.achieved is False
    assert locked.unlocked_at is None
    assert locked.icon_locked_url is None


def test_cli_import_steam_local_works_without_api_key_or_plugin(
    conn, db_path: Path, tmp_path: Path, monkeypatch, capsys
) -> None:
    from achievement_tracker import steam_local as sl_mod

    gid = add_game(conn, "Elden Ring Nightreign")
    set_external_id(conn, gid, "steam", "2622380")

    fake_stats = tmp_path / "appcache" / "stats"
    fake_stats.mkdir(parents=True)
    schema = {
        "2622380": {
            "stats": {
                "1": {
                    "type": "ACHIEVEMENTS",
                    "bits": {
                        "0": {
                            "name": "ACH_1",
                            "display": {"name": {"english": "Nightreign"}, "desc": {"english": "Done."}},
                        }
                    },
                }
            }
        }
    }
    user_stats = {"cache": {"1": {"data": 1, "AchievementTimes": {"0": 1773115053}}}}
    (fake_stats / "UserGameStatsSchema_2622380.bin").write_bytes(_encode_bvdf(schema) + b"\x08")
    (fake_stats / "UserGameStats_1021400514_2622380.bin").write_bytes(_encode_bvdf(user_stats) + b"\x08")

    monkeypatch.setattr(sl_mod, "find_steam_root", lambda: tmp_path)
    monkeypatch.setattr(sl_mod, "find_local_steam_id", lambda _r=None: "76561198981666242")

    # Works even with NO STEAM_API_KEY and NO steam plugin enabled!
    monkeypatch.delenv("STEAM_API_KEY", raising=False)
    rc = cli_main(["--db", str(db_path), "import-steam-local", "--all"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "1 synced" in out
    assert "1 definitions, 1 newly unlocked" in out

    unlocks = list_unlocks(conn, game_id=gid)
    assert len(unlocks) == 1
    assert unlocks[0].title == "Nightreign"
    assert unlocks[0].source == "platform_import"
