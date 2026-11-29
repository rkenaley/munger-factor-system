"""Configuration manager for Fidelity Control Center."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

BASE_DIR = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_LOCAL_CONFIG_PATH = BASE_DIR / "config.local.json"


def resolve_config_path(config_path: Path | str | None = None) -> Path:
    """Resolve configuration path, preferring gitignored config.local.json over tracked config.json."""
    if config_path is not None:
        return Path(config_path)
    if DEFAULT_LOCAL_CONFIG_PATH.exists():
        return DEFAULT_LOCAL_CONFIG_PATH
    if DEFAULT_CONFIG_PATH.exists():
        return DEFAULT_CONFIG_PATH
    cwd_local = Path("config.local.json")
    if cwd_local.exists():
        return cwd_local
    cwd_target = Path("config.json")
    if cwd_target.exists():
        return cwd_target
    raise FileNotFoundError(f"Config file not found at {DEFAULT_LOCAL_CONFIG_PATH} or {DEFAULT_CONFIG_PATH}")


def load_config(config_path: Path | str | None = None) -> Dict[str, Any]:
    target = resolve_config_path(config_path)
    if not target.exists():
        raise FileNotFoundError(f"Config file not found at {target}")

    with open(target, "r", encoding="utf-8") as f:
        return json.load(f)
