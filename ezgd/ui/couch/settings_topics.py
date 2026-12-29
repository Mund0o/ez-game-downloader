"""What the Settings tab offers and under which topic: a few everyday ones, and the rest under "Advanced settings".
Every setting has one place. (Words and rules only: no window, no drawing.)"""

from __future__ import annotations

from dataclasses import dataclass

from ezgd.platform import IS_WINDOWS


@dataclass(frozen=True)
class Topic:
    key: str
    title: str
    note: str = ""                                   # what is in it (shown in the list of advanced topics)
    switches: tuple[tuple[str, str], ...] = ()       # (setting, its words)


ADVANCED = "advanced"
EVERYDAY_TOPICS = [
    Topic("downloads", "Downloads", switches=(
        ("delete_archive_after_extract", "Delete the download once the game is unpacked"),)),
    Topic("games", "Games", switches=(
        ("auto_backup_saves", "Back up my saves"),
        ("confirm_before_launch", "Ask before starting a game"))),
    Topic("app", "App", switches=(("couch_sounds", "Menu sounds"),)),
    Topic(ADVANCED, "Advanced settings"),
]
ADVANCED_TOPICS = [
    Topic("display", "Display", "Which screen, window size, frame rate, animations", (
        ("reduce_motion", "Reduce animations"),
        ("gpu_acceleration", "GPU acceleration (recommended): couch mode next time it opens"
                             + (", the browser after a restart" if IS_WINDOWS else "")))),
    Topic("steam", "Steam and overlays" if not IS_WINDOWS else "Overlays",
          "The quick menu over games, Steam's overlay" + ("" if IS_WINDOWS else ", MangoHud"), (
              ("own_overlay", "Our overlay instead of Steam's: the quick menu over games (off: Steam's only)"),
              ("steam_overlay", "Steam overlay in games (friends list)"),
              ("launch_through_steam", "Full Steam overlay: start games through Steam"),
              ("mangohud_live", "MangoHud ready in every game (switch it on from the quick menu)"))),
    Topic("store", "Store", "Which games are shown", (
        ("couch_controller_only", "Only show games that work with a controller (Steam's data)"),
        ("hide_withdrawn_games", "Hide games whose guide was closed"),
        ("hide_adult_games", "Hide games marked 18+"))),
    Topic("storage", "Library and storage", "Free space, cleaning up, importing a game, updates", (
        ("keep_more_save_backups", "Keep more than 3 save backups per game"),)),
    Topic("more_downloads", "More for downloads", "Pause them all, installing by itself, download hours", (
        ("auto_extract", "Install games automatically when the download finishes"),
        ("download_hours", "Only download during the download hours (set on the desktop)"))),
    Topic("start", "Starting up", "Intro video, notifications, starting with the computer", (
        ("couch_intro", "Intro video when couch mode opens"),
        ("couch_intro_sound", "Intro sound"),
        ("notifications_enabled", "Desktop notifications when downloads finish"),
        ("start_with_session", "Start with the computer (in the tray)"),
        ("check_app_updates", "Look for a new version of the app once a day"))),
]
LINUX_ONLY = {"auto_backup_saves", "keep_more_save_backups", "steam_overlay", "launch_through_steam", "mangohud_live"}
VOLUMES = {"couch_sounds": ("couch_sounds_volume", "Sound volume", 15),        # shown while the switch is on
           "couch_intro_sound": ("couch_intro_volume", "Intro volume", 17)}
NOTES = {"auto_backup_saves": "After you play, and before an update"}
GAME_UPDATES = [("auto", "Install it for me"), ("tell", "Just tell me"), ("off", "Don't check")]


def switches(topic: Topic) -> list[tuple[str, str]]:
    """A topic's switches on this system."""
    return [(k, t) for k, t in topic.switches if not (IS_WINDOWS and k in LINUX_ONLY)]


def game_updates(settings: dict) -> str:
    """Two settings, one choice (GAME_UPDATES)."""
    return "off" if not settings.get("check_game_updates") else "auto" if settings.get("auto_update_games") else "tell"
