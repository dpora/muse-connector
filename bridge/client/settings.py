"""Where the client's config file is: the one given, else .mpbridge.json in the
project folder (git-ignored), else ~/.mpbridge.json."""

from __future__ import annotations

from pathlib import Path

PROJECT_CONFIG = Path(__file__).resolve().parents[2] / ".mpbridge.json"
HOME_CONFIG = Path.home() / ".mpbridge.json"


def config_path(path: str | None = None) -> Path:
    if path:
        return Path(path).expanduser()
    return PROJECT_CONFIG if PROJECT_CONFIG.is_file() else HOME_CONFIG
