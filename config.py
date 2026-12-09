"""Configuration loader/saver for the performance monitor.

Stores user preferences in `config.json` next to monitor.py (PulseDeck.exe:
in its data folder, see app_paths). CLI flags override values from the file;
--save-config writes the merged result back.
"""
from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from typing import Any

from app_paths import DATA_DIR

log = logging.getLogger(__name__)

PROJECT_DIR = DATA_DIR   # where config.json lives
CONFIG_FILENAME = "config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    # language: "auto" follows the Windows display language; "he" / "en" force one.
    "ui": {"dock": False, "tray": False, "history": False, "console": True,
           "language": "auto"},
    "disk_path": None,
    "history_dir": "history",
    "spike": {"cpu_threshold": 12, "ram_threshold": 6, "enabled": True},
    "rotation": {"enabled": True, "weeks_to_keep": 12},
    "log_level": "WARNING",
    "alerts": {
        "enabled": True,
        "cooldown_seconds": 300,
        "top_n": 5,
        "confirm_kill": True,
        # List of process names (lowercase, .exe included) whose presence in
        # the top-N is ignored when deciding to show a toast. Useful when one
        # noisy app (e.g. a video editor) keeps tripping spikes.
        "muted_processes": [],
        # Optional non-intrusive sound on toast (uses winsound.MessageBeep)
        "sound_enabled": False,
    },
    "dock": {
        "x": None,           # None = auto-place; otherwise pixel X
        "y": None,           # None = auto-place; otherwise pixel Y
        "font_scale": 1.0,   # 0.7 .. 1.6 — multiplier on font size
        "pinned": True,      # always-on-top: re-asserted every tick when pinned
        # Windows: no background, only the text, so the strip looks like part
        # of the taskbar whatever its colour. False brings the dark box back.
        "transparent": True,
    },
    "hardware": {
        # Lenovo Extreme Cooling button in the dock: "auto" shows it only when
        # Lenovo Nerve Center is present; true / false force it.
        "fan_button": "auto",
    },
    "sweeper": {
        "enabled": True,
        # How often the sweeper wakes up and re-scans.
        "scan_interval_minutes": 20,
        # A process must have been dormant / orphaned for at least this long
        # before it counts as a ghost. Prevents flagging things that are
        # simply between jobs.
        "idle_minutes": 30,
        # Mask secrets (passwords, tokens, API keys) inside the command lines
        # the ghost panel displays. Toggleable from the panel itself.
        "redact_secrets": True,
        # Names (lowercase) the user has permanently dismissed via the panel.
        "ignored_names": [],
        # "pid:create_time" keys dismissed for this one instance only.
        "ignored_instances": [],
        # Folders whose processes are servers / guards the user keeps running.
        # Anything whose working folder or script path is inside one of these
        # is shown with a "server" label and never offered for closing.
        "server_cwds": [],
    },
    "janitor": {
        "enabled": True,
        "scan_interval_minutes": 5,
        "conhost_threshold_per_parent": 20,
        "suspicious_parents": [
            "claude.exe", "electron.exe", "node.exe",
            "python.exe", "pythonw.exe", "code.exe",
        ],
    },
    "claude": {
        # Ask Claude stops before a question that could pass this, per calendar
        # month (claude_spend). The hard limit is the workspace's in the Console.
        "monthly_usd": 5.0,
        # Claude Code conversations PulseDeck never offers to close, however
        # quiet, nor anything they started (quiet_sessions.Protection): a
        # title containing one of these words, a folder path containing one
        # of the path words, or a folder in (or under) the folder list.
        # Processes running from such a path are protected too.
        "protected_chat_words": [],
        "protected_path_words": [],
        "protected_chat_folders": [],
    },
    "cleanup_offer": {
        # Every few hours, a corner card offers what "Close quiet Claude
        # chats" and "Clean all" would list. It only asks: nothing closes
        # until the user presses a button (cleanup_offer).
        "enabled": True,
        "interval_hours": 3,
    },
    "idle_watch": {
        # Load while nobody touches the keyboard or mouse: after idle_minutes
        # away, CPU above busy_percent for busy_minutes in a row is written
        # to the spike report and shown in a corner card on return, with the
        # programs that ran with no visible window (idle_watch). It only asks.
        "enabled": True,
        "idle_minutes": 10,
        "busy_percent": 25,
        "busy_minutes": 5,
    },
    "telegram": {
        # The owner's private chat with his bot (spend_reports). The bot token
        # itself is in Windows Credential Manager, never here.
        "chat_id": None,
        "chat_name": None,
    },
}


def config_path(base_dir: Path | None = None) -> Path:
    return (base_dir or PROJECT_DIR) / CONFIG_FILENAME


def _deep_merge(base: dict, overrides: dict) -> dict:
    """Merge `overrides` into a copy of `base` recursively (dicts only)."""
    result = copy.deepcopy(base)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(base_dir: Path | None = None) -> dict[str, Any]:
    """Load config.json, creating it with defaults if missing.

    Missing keys in an existing file are filled in from DEFAULT_CONFIG so
    partial files remain valid as new options are added.
    """
    path = config_path(base_dir)
    if not path.exists():
        log.info("config.json not found; creating defaults at %s", path)
        try:
            save_config(DEFAULT_CONFIG, base_dir)
        except OSError:
            log.exception("Could not create default config; using in-memory defaults")
        return copy.deepcopy(DEFAULT_CONFIG)

    try:
        with path.open("r", encoding="utf-8") as f:
            user_config = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Failed to read %s (%s); using defaults", path, exc)
        return copy.deepcopy(DEFAULT_CONFIG)

    if not isinstance(user_config, dict):
        log.warning("%s is not a JSON object; using defaults", path)
        return copy.deepcopy(DEFAULT_CONFIG)

    return _deep_merge(DEFAULT_CONFIG, user_config)


def save_config(cfg: dict[str, Any], base_dir: Path | None = None) -> None:
    """Atomically write `cfg` to config.json (write to .tmp then replace)."""
    path = config_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
            f.write("\n")
        tmp.replace(path)
    except OSError:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                log.exception("Could not clean up temp config file %s", tmp)
        raise
