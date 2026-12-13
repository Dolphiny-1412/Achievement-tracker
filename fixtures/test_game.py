"""Fake "test game" that emits Layer 2 connector events over loopback TCP.

Lets you test the connector protocol end-to-end without launching or modding a
real game.

Example usage:
    achievement-tracker add-game "Test Game" --process test_game.exe
    achievement-tracker connector --port 8766
    python fixtures/test_game.py --port 8766 --token <TOKEN> --auto
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

# Allow running directly as ``python fixtures/test_game.py`` from the repo root.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sdk.python_connector_client import ConnectorClient  # noqa: E402


def run_demo_sequence(
    *,
    port: int,
    token: str,
    game: str = "Test Game",
    run_id: str = "demo-1",
    connector_id: str = "test-game-v1",
) -> list[dict[str, Any]]:
    """Emit ping, a custom event, two unlocks, and an intentional duplicate."""
    responses: list[dict[str, Any]] = []
    with ConnectorClient(port=port, token=token, connector_id=connector_id) as client:
        responses.append(client.ping())
        responses.append(
            client.send_custom_event(
                game=game,
                idempotency_key=f"{run_id}:level_1_entered",
                payload={"level": 1, "difficulty": "normal"},
            )
        )
        responses.append(
            client.unlock_achievement(
                game=game,
                idempotency_key=f"{run_id}:first_coin",
                achievement_key="first_coin",
                title="First Coin",
                description="Collect your very first coin in the test game.",
                payload={"coins": 1},
            )
        )
        # Intentional retry of the exact same event to demonstrate idempotency.
        responses.append(
            client.unlock_achievement(
                game=game,
                idempotency_key=f"{run_id}:first_coin",
                achievement_key="first_coin",
                title="First Coin",
                description="Collect your very first coin in the test game.",
                payload={"coins": 1},
            )
        )
        responses.append(
            client.unlock_achievement(
                game=game,
                idempotency_key=f"{run_id}:boss_slime",
                achievement_key="boss_slime",
                title="Slime Vanquisher",
                description="Defeat the Giant Slime boss.",
                payload={"boss": "giant_slime", "hp_remaining": 42},
            )
        )
    return responses


def _load_handshake(path: Path) -> tuple[int, str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return int(data["port"]), str(data["token"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fake test game emitting connector v1 events.")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--token", default=None)
    parser.add_argument("--handshake-file", type=Path, default=None)
    parser.add_argument("--game", default="Test Game")
    parser.add_argument("--run-id", default="demo-1")
    parser.add_argument("--auto", action="store_true", help="emit the demo event sequence and exit")
    args = parser.parse_args(argv)

    port = args.port
    token = args.token
    if args.handshake_file is not None:
        port, token = _load_handshake(args.handshake_file)
    if port is None:
        port = int(os.environ.get("ACHIEVEMENT_TRACKER_CONNECTOR_PORT", "8766"))
    if token is None:
        token = os.environ.get("ACHIEVEMENT_TRACKER_CONNECTOR_TOKEN", "")
    if not token:
        print("error: provide --token, --handshake-file, or ACHIEVEMENT_TRACKER_CONNECTOR_TOKEN", file=sys.stderr)
        return 2

    if args.auto:
        for resp in run_demo_sequence(port=port, token=token, game=args.game, run_id=args.run_id):
            print(json.dumps(resp))
        return 0

    print(f"Test Game connected to 127.0.0.1:{port} for {args.game!r}")
    print("Commands: [p]ing, [c]oin unlock, [b]oss unlock, [e]vent, [q]uit")
    counter = 0
    with ConnectorClient(port=port, token=token, connector_id="test-game-v1") as client:
        while True:
            try:
                cmd = input("> ").strip().lower()
            except EOFError:
                break
            counter += 1
            if cmd in {"q", "quit", "exit"}:
                break
            if cmd in {"p", "ping"}:
                print(client.ping())
            elif cmd in {"c", "coin"}:
                print(
                    client.unlock_achievement(
                        game=args.game,
                        idempotency_key=f"{args.run_id}:first_coin",
                        achievement_key="first_coin",
                        title="First Coin",
                        description="Collect your very first coin.",
                    )
                )
            elif cmd in {"b", "boss"}:
                print(
                    client.unlock_achievement(
                        game=args.game,
                        idempotency_key=f"{args.run_id}:boss_slime",
                        achievement_key="boss_slime",
                        title="Slime Vanquisher",
                        description="Defeat the Giant Slime boss.",
                    )
                )
            elif cmd in {"e", "event"}:
                print(
                    client.send_custom_event(
                        game=args.game,
                        idempotency_key=f"{args.run_id}:evt-{counter}",
                        payload={"seq": counter},
                    )
                )
            else:
                print("unknown command (try p, c, b, e, q)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
