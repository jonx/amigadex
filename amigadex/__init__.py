"""Amigadex: one search for Amiga news and Amiga open source projects."""

import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = os.environ.get("AMIGADEX_DB", str(ROOT / "data" / "amigadex.db"))
DEFAULT_SOURCES = os.environ.get("AMIGADEX_SOURCES", str(ROOT / "config" / "sources.toml"))


def load_sources(path=DEFAULT_SOURCES):
    with open(path, "rb") as f:
        return tomllib.load(f)


def tokens_from_env():
    """Forge API tokens, read-only, from the environment."""
    return {
        "github": os.environ.get("GITHUB_TOKEN"),
        "gitlab": os.environ.get("GITLAB_TOKEN"),
        "codeberg": os.environ.get("CODEBERG_TOKEN"),
    }
