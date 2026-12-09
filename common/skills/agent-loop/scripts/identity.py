"""Who the loop waits on, and the launchd namespace it registers under.

The defaults are generic. A local hopper.toml can set, under [project]:
  owner_name = "Alex"                          # used in notifications and recognised in ticket reasons
  launchd_label_prefix = "com.alex.agent-loop"  # keep stable: running jobs are found by this label
"""
from __future__ import annotations

import re
import tomllib

from config import DEFAULT_PATH


def _project() -> dict:
    try:
        with open(DEFAULT_PATH, "rb") as f:
            return tomllib.load(f).get("project", {}) or {}
    except (OSError, tomllib.TOMLDecodeError):
        return {}


_PROJECT = _project()
OWNER_NAME: str = str(_PROJECT.get("owner_name") or "").strip()
OWNER: str = OWNER_NAME or "the owner"
LABEL_PREFIX: str = str(_PROJECT.get("launchd_label_prefix") or "com.example.agent-loop")

# Matches how a ticket reason names the owner: "the owner", "owner", or the configured name.
OWNER_ALT: str = "(?:" + "|".join(["the owner", "owner"] + ([re.escape(OWNER_NAME)] if OWNER_NAME else [])) + ")"
