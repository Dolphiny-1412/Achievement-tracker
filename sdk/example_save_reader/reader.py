"""Example out-of-process save-file reader plugin (read-only).

Invoked by ``plugins.run_external_plugin()`` in a stripped environment with no
SQLite access and no API keys. Reads ``{"save_path": "..."}`` from stdin and
prints ``{"achievements": [...]}`` to stdout.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def main() -> int:
    req = json.loads(sys.stdin.read() or "{}")
    save_path = Path(req["save_path"])
    data = json.loads(save_path.read_text(encoding="utf-8"))
    flags = data.get("flags") or {}
    achievements = []
    if flags.get("tutorial_complete"):
        achievements.append(
            {
                "key": "save_tutorial",
                "title": "Tutorial Complete",
                "description": "Completed the tutorial (read from save file).",
                "achieved": True,
                "unlocked_at": data.get("updated_at"),
                "payload": {"flag": "tutorial_complete"},
            }
        )
    if flags.get("boss_defeated"):
        achievements.append(
            {
                "key": "save_boss",
                "title": "Final Boss Defeated",
                "description": "Defeated the final boss (read from save file).",
                "achieved": True,
                "unlocked_at": data.get("updated_at"),
                "payload": {"flag": "boss_defeated"},
            }
        )
    print(json.dumps({"achievements": achievements}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
