"""Load settings from a .env file. Real environment variables always win."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

from dotenv import dotenv_values

SECRET_KEYS = ("FJU_PASSWORD", "FJU_MCP_HTTP_TOKEN")


def find_env_file() -> Path | None:
    explicit = os.environ.get("FJU_ENV_FILE")
    if explicit:
        path = Path(explicit).expanduser()
        return path if path.is_file() else None
    for folder in (Path.cwd(), *Path.cwd().parents):
        candidate = folder / ".env"
        if candidate.is_file():
            return candidate
    return None


def load_env(path: Path | None = None) -> Path | None:
    """Copy values from .env into os.environ where they are not already set. Returns the file used."""
    path = path or find_env_file()
    if path is None:
        return None
    values = dotenv_values(path)
    for key, val in values.items():
        if val is not None and key not in os.environ:
            os.environ[key] = val
    if any(values.get(k) for k in SECRET_KEYS):
        mode = path.stat().st_mode
        if mode & (stat.S_IRGRP | stat.S_IROTH):
            print(f"Warning: {path} holds secrets and other users can read it. Run: chmod 600 {path}", file=sys.stderr)
    return path


def env(name: str, default: str | None = None) -> str | None:
    """Like os.environ.get, but an empty value (KEY= in .env) means "use the default"."""
    val = os.environ.get(name)
    return default if val is None or not val.strip() else val.strip()
