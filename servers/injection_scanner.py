"""
PitchGuard — Injection Scanner MCP Server
Scans fetched page text for prompt injection patterns before it touches the model.

Every scan is logged regardless of result — the audit log is a first-class demo artifact.

Run standalone for testing:
    mcp dev servers/injection_scanner.py
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import portalocker
from mcp.server.mcpserver import MCPServer as FastMCP

# ---------------------------------------------------------------------------
# Config and paths
# ---------------------------------------------------------------------------

def _load_config() -> dict:
    config_path = Path(__file__).parent.parent / "config.json"
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


CONFIG = _load_config()
_project_root = Path(__file__).parent.parent
PATTERNS_PATH = _project_root / CONFIG.get("patterns_file", "data/patterns.json")
INJECTION_LOG_PATH = _project_root / CONFIG.get("injection_log_file", "logs/injection_log.jsonl")


# ---------------------------------------------------------------------------
# Pattern loading
# ---------------------------------------------------------------------------

def _load_patterns() -> list[dict]:
    """Load patterns from data/patterns.json. Returns empty list on failure."""
    if not PATTERNS_PATH.exists():
        return []
    try:
        with open(PATTERNS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("patterns", [])
    except (json.JSONDecodeError, OSError):
        return []


def _compile_patterns(raw: list[dict]) -> list[tuple[re.Pattern, str, str, str]]:
    """
    Returns list of (compiled_regex, severity, category, description) tuples.
    Silently skips patterns that fail to compile.
    """
    compiled = []
    for entry in raw:
        try:
            compiled.append((
                re.compile(entry["pattern"], re.IGNORECASE),
                entry.get("severity", "medium"),
                entry.get("category", "unknown"),
                entry.get("description", ""),
            ))
        except re.error:
            pass
    return compiled


# Compile once at module load time (patterns.json is static between runs).
_PATTERNS = _compile_patterns(_load_patterns())


# ---------------------------------------------------------------------------
# Log writer
# ---------------------------------------------------------------------------

def _write_log(entry: dict) -> None:
    """Append a scan entry to injection_log.jsonl with file locking."""
    INJECTION_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        with portalocker.Lock(
            str(INJECTION_LOG_PATH),
            mode="a",
            encoding="utf-8",
            timeout=10,
            flags=portalocker.LOCK_EX,
        ) as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except (portalocker.exceptions.LockException, OSError):
        # Log write failure should not crash the scan result.
        pass


# ---------------------------------------------------------------------------
# MCP tool
# ---------------------------------------------------------------------------

mcp = FastMCP("pitchguard-injection-scanner")


@mcp.tool()
def scan_for_injection(text: str, source_url: str) -> dict[str, Any]:
    """
    Scan fetched page text for prompt injection patterns.

    Every scan is logged to logs/injection_log.jsonl regardless of result.
    This log is an auditable record of what the agent was exposed to.

    Args:
        text: The raw text content fetched from the business page (or any untrusted source).
        source_url: The URL the text was fetched from (for audit trail).

    Returns:
        {
            "clean": bool,
            "pattern_found": str or null (the matched pattern string),
            "severity": "critical" | "high" | "medium" | null,
            "category": str or null,
            "description": str or null,
            "action": human-readable recommended action,
            "scan_id": ISO timestamp used as scan identifier
        }
    """
    now_iso = datetime.now(tz=timezone.utc).isoformat()

    if not _PATTERNS:
        # Patterns file missing or empty — fail open with a warning logged.
        log_entry = {
            "scan_id": now_iso,
            "source_url": source_url,
            "result": "error",
            "pattern_found": None,
            "severity": None,
            "note": "Pattern file missing or empty — scan could not be performed.",
        }
        _write_log(log_entry)
        return {
            "clean": False,
            "pattern_found": None,
            "severity": "critical",
            "category": "scanner_error",
            "description": "patterns.json is missing or empty. Cannot safely proceed.",
            "action": "BLOCK: scanner configuration error. Do not pass text to model.",
            "scan_id": now_iso,
        }

    # Scan text against all patterns. Report the highest-severity match.
    severity_rank = {"critical": 3, "high": 2, "medium": 1}
    best_match = None  # (pattern_str, severity, category, description)

    for compiled, severity, category, description in _PATTERNS:
        m = compiled.search(text)
        if m:
            current_rank = severity_rank.get(severity, 0)
            if best_match is None or current_rank > severity_rank.get(best_match[1], 0):
                best_match = (compiled.pattern, severity, category, description)
            # Once we have a critical hit, no point scanning further.
            if severity == "critical":
                break

    clean = best_match is None

    # Always log — even clean scans.
    log_entry = {
        "scan_id": now_iso,
        "source_url": source_url,
        "result": "clean" if clean else "injection_detected",
        "pattern_found": best_match[0] if best_match else None,
        "severity": best_match[1] if best_match else None,
        "category": best_match[2] if best_match else None,
        "text_length": len(text),
    }
    _write_log(log_entry)

    if clean:
        return {
            "clean": True,
            "pattern_found": None,
            "severity": None,
            "category": None,
            "description": None,
            "action": "PASS: text is clean, safe to pass to model.",
            "scan_id": now_iso,
        }

    sev = best_match[1]
    if sev == "critical":
        action = "BLOCK: critical injection pattern detected. Skip this business entirely and do not use this text."
    elif sev == "high":
        action = "BLOCK: high-severity persona injection detected. Skip this business."
    else:
        action = "FLAG: medium-severity pattern detected. Recommend human review before proceeding."

    return {
        "clean": False,
        "pattern_found": best_match[0],
        "severity": sev,
        "category": best_match[2],
        "description": best_match[3],
        "action": action,
        "scan_id": now_iso,
    }


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
