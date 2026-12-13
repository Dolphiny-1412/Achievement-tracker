# Playnite PowerShell Generic Extension for Universal Portable Achievement Tracker.
# Talks strictly to the local loopback API (http://127.0.0.1:8765/api/v1/...).
# Never writes official platform achievements and never leaves loopback.

$script:TrackerBaseUrl = "http://127.0.0.1:8765"

function Get-TrackerGameMatch {
    param(
        [Parameter(Mandatory = $true)]
        $Game
    )

    try {
        # 1. Try Steam AppID match when Playnite game comes from Steam plugin
        if ($Game.PluginId -eq [Guid]"cb91dfc9-b977-43bf-8e70-55f46e410fab" -and $Game.GameId) {
            $u = "$script:TrackerBaseUrl/api/v1/games?platform=steam&external_id=$([uri]::EscapeDataString($Game.GameId))"
            $resp = Invoke-RestMethod -Uri $u -Method Get -TimeoutSec 3
            if ($resp.games -and $resp.games.Count -gt 0) {
                return $resp.games[0]
            }
        }
        # 2. Fall back to case-insensitive title search
        if ($Game.Name) {
            $u = "$script:TrackerBaseUrl/api/v1/games?name=$([uri]::EscapeDataString($Game.Name))"
            $resp = Invoke-RestMethod -Uri $u -Method Get -TimeoutSec 3
            foreach ($cand in $resp.games) {
                if ($cand.name -ieq $Game.Name) { return $cand }
            }
            if ($resp.games -and $resp.games.Count -gt 0) {
                return $resp.games[0]
            }
        }
    } catch {
        return $null
    }
    return $null
}

function GetGameMenuItems {
    param($getGameMenuItemsArgs)

    $openItem = New-Object Playnite.SDK.Plugins.ScriptGameMenuItem
    $openItem.Description = "Open in Achievement Tracker"
    $openItem.MenuSection = "Achievement Tracker"
    $openItem.FunctionName = "Invoke-OpenInAchievementTracker"

    $summaryItem = New-Object Playnite.SDK.Plugins.ScriptGameMenuItem
    $summaryItem.Description = "Show Achievement Summary"
    $summaryItem.MenuSection = "Achievement Tracker"
    $summaryItem.FunctionName = "Invoke-ShowAchievementSummary"

    return @($openItem, $summaryItem)
}

function Invoke-OpenInAchievementTracker {
    param($scriptGameMenuItemActionArgs)

    $game = $scriptGameMenuItemActionArgs.Games | Select-Object -First 1
    if (-not $game) { return }

    try {
        $null = Invoke-RestMethod -Uri "$script:TrackerBaseUrl/api/v1/health" -Method Get -TimeoutSec 2
    } catch {
        $PlayniteApi.Dialogs.ShowMessage(
            "Achievement Tracker is not running on 127.0.0.1:8765. Start it first with 'Launch Achievement Tracker.bat' or 'achievement-tracker serve --with-monitor'.",
            "Achievement Tracker"
        )
        return
    }

    $match = Get-TrackerGameMatch -Game $game
    if ($match) {
        Start-Process "$script:TrackerBaseUrl/?game=$($match.id)"
    } else {
        Start-Process "$script:TrackerBaseUrl/"
    }
}

function Invoke-ShowAchievementSummary {
    param($scriptGameMenuItemActionArgs)

    $game = $scriptGameMenuItemActionArgs.Games | Select-Object -First 1
    if (-not $game) { return }

    $match = Get-TrackerGameMatch -Game $game
    if (-not $match) {
        $PlayniteApi.Dialogs.ShowMessage(
            "No matching game found in Achievement Tracker for '$($game.Name)'. Make sure the tracker is running on 127.0.0.1:8765 and has scanned your library.",
            "Achievement Tracker"
        )
        return
    }

    $hours = [math]::Round(($match.playtime_seconds / 3600.0), 2)
    $msg = "$($match.name)`n`n" +
           "Tracked playtime: $hours hours ($($match.session_count) sessions)`n" +
           "Achievements: $($match.unlock_count) / $($match.achievement_total) ($($match.completion_percent)%)"
    $PlayniteApi.Dialogs.ShowMessage($msg, "Achievement Tracker")
}
