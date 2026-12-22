"""
PitchGuard — Sent Log MCP Server
Tracks which businesses have already received a pitch, preventing double-contact.

Run standalone for testing:
    mcp dev servers/sent_log_server.py
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import portalocker
from mcp.server.mcpserver import MCPServer as FastMCP

# ---------------------------------------------------------------------------
# Config resolution
# ---------------------------------------------------------------------------

def _load_config() -> dict:
    """Load config.json relative to the project root (parent of servers/)."""
    config_path = Path(__file__).parent.parent / "config.json"
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


CONFIG = _load_config()

# Resolve sent_log path: config.json is relative to project root.
_project_root = Path(__file__).parent.parent
_sent_log_rel = CONFIG.get("sent_log_file", "data/sent_log.jsonl")
SENT_LOG_PATH = _project_root / _sent_log_rel


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

mcp = FastMCP("pitchguard-sent-log")


def _normalise(value: str) -> str:
    """Lowercase + strip for case-insensitive comparison."""
    return value.strip().lower()


def _read_log() -> list[dict]:
    """Read all entries from sent_log.jsonl. Returns empty list if file absent."""
    if not SENT_LOG_PATH.exists():
        return []
    entries = []
    with open(SENT_LOG_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    entries.append(json.loads(line))
                except json.JSONDecodeError:
                    # Corrupted line — skip and continue; don't blow up the agent.
                    pass
    return entries


@mcp.tool()
def check_sent_log(business_name: str, suburb: str) -> dict[str, Any]:
    """
    Check whether a pitch has already been sent to this business.

    Args:
        business_name: The business name to look up.
        suburb: The suburb (used together with name to uniquely identify the business).

    Returns:
        {
            "already_sent": bool,
            "sent_at": ISO-8601 string or null,
            "draft_file": path string or null,
            "approved_by": string or null,
            "notes": human-readable status string
        }
    """
    name_key = _normalise(business_name)
    suburb_key = _normalise(suburb)

    for entry in _read_log():
        if (
            _normalise(entry.get("business_name", "")) == name_key
            and _normalise(entry.get("suburb", "")) == suburb_key
        ):
            return {
                "already_sent": True,
                "sent_at": entry.get("sent_at"),
                "draft_file": entry.get("draft_file"),
                "approved_by": entry.get("approved_by"),
                "notes": f"Already pitched on {entry.get('sent_at', 'unknown date')}. Skipping.",
            }

    return {
        "already_sent": False,
        "sent_at": None,
        "draft_file": None,
        "approved_by": None,
        "notes": "No prior pitch found. Safe to proceed.",
    }


@mcp.tool()
def append_sent_log(
    business_name: str,
    suburb: str,
    draft_file: str,
    approved_by: str,
) -> dict[str, Any]:
    """
    Record that a pitch has been approved and sent for this business.

    Args:
        business_name: The business name.
        suburb: The suburb.
        draft_file: Path to the saved draft file (relative to project root).
        approved_by: Name/identifier of the human who approved.

    Returns:
        {"success": bool, "entry": dict, "error": str or null}
    """
    # Ensure the data directory exists (safe no-op if it does).
    SENT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

    now_iso = datetime.now(tz=timezone.utc).astimezone().isoformat()

    entry = {
        "business_name": business_name,
        "suburb": suburb,
        "sent_at": now_iso,
        "draft_file": draft_file,
        "approved_by": approved_by,
    }

    try:
        # portalocker gives us advisory file locking that works on WSL2 (flock-backed).
        with portalocker.Lock(
            str(SENT_LOG_PATH),
            mode="a",
            encoding="utf-8",
            timeout=10,
            flags=portalocker.LOCK_EX,
        ) as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except portalocker.exceptions.LockException as exc:
        return {"success": False, "entry": {}, "error": f"File lock timeout: {exc}"}
    except OSError as exc:
        return {"success": False, "entry": {}, "error": f"IO error writing log: {exc}"}

    return {"success": True, "entry": entry, "error": None}


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
