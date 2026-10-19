# Universal Portable Achievement Tracker

A launcher-independent tracker that records game sessions and organizes achievements in one place, working alongside Steam, Epic, GOG, emulators, and games launched directly from an executable.

> **Status: early development.** Nothing here is production-ready yet. See [docs/STATUS.md](docs/STATUS.md) for what actually works.

## What it does (goals)

- Detects running games by process, executable path, or install folder, with no requirement to launch through the tracker.
- Records play sessions and persists them locally. No online account required.
- Awards **tracker-native** achievements from declarative rules (playtime, session count, manual milestones, connector events).
- Keeps official, community, and tracker-native achievements clearly separate, with the source and verification level shown for each.
- Offers a small, versioned connector protocol so games, mods, and emulator integrations can report events.
- Runs in portable mode (from a USB drive or external SSD) or as a normal install.

## What it does not do

- It does not award official Steam, Xbox, or PlayStation achievements.
- It does not bypass DRM, anti-cheat, or platform access controls.
- Detecting a process does not prove an in-game goal was reached. Richer achievements need a trusted integration.

## Project layout

| Path | Purpose |
|---|---|
| `src/` | Application source |
| `tests/` | Automated tests |
| `docs/` | Architecture, research, specs, guides |
| `sdk/` | Connector SDK and examples |
| `fixtures/` | Test game and simulated data |

## Getting started

Requirements: Python 3.12+, Git, Windows 10/11 (primary target).

```bash
git clone <repo-url>
cd <repo-name>
python -m venv .venv
.venv\Scripts\activate
```

Install and run instructions will be added as the first milestone lands.

## Roadmap

1. Research and feasibility matrix
2. Core: game registry, process monitor, session tracking
3. Achievement rules engine with provenance
4. Connector protocol and test connector
5. Backup/restore and portable mode
6. UI
7. Platform and emulator adapters

## Contributing

Contributions are welcome once the core stabilizes. Open an issue first to discuss larger changes.

## License

MIT. See [LICENSE](LICENSE).
