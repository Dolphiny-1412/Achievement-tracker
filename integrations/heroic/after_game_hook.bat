@echo off
rem Optional post-game hook for Heroic Games Launcher / Playnite / custom launchers.
rem Evaluates Layer 1 rules right after a game exits so unlocks appear immediately.
rem
rem If using the portable USB bundle, point TRACKER_CLI to your portable achievement-tracker.bat.
setlocal
if defined TRACKER_CLI (
    call "%TRACKER_CLI%" evaluate
) else (
    achievement-tracker evaluate
)
