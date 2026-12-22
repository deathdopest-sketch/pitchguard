"""
PitchGuard — Approval Gate MCP Server
Blocking human-in-the-loop approval gate. The agent CANNOT send anything without
a human physically pressing y/n at this terminal.

OpenShell fencing note: this server is the only point where outbound action
could occur. The gate is here precisely to prevent autonomous sending.

Run standalone for testing:
    mcp dev servers/approval_gate_server.py
"""

import json
import os
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import portalocker
from mcp.server.mcpserver import MCPServer as FastMCP

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _load_config() -> dict:
    config_path = Path(__file__).parent.parent / "config.json"
    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


CONFIG = _load_config()
_project_root = Path(__file__).parent.parent
DRAFTS_DIR = _project_root / CONFIG.get("drafts_dir", "drafts")

mcp = FastMCP("pitchguard-approval-gate")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _slug(name: str) -> str:
    """Convert business name to a filesystem-safe slug."""
    import re
    slug = name.lower()
    slug = re.sub(r"[^a-z0-9]+", "_", slug)
    slug = slug.strip("_")
    return slug[:40]  # cap length


def _save_draft(business_name: str, suburb: str, draft_text: str) -> str:
    """
    Write the draft to drafts/. Returns the relative path from project root.
    Uses portalocker in case multiple approvals are processed in parallel.
    """
    DRAFTS_DIR.mkdir(parents=True, exist_ok=True)
    now_stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"{_slug(business_name)}_{suburb.lower()}_{now_stamp}.txt"
    filepath = DRAFTS_DIR / filename
    rel_path = str(filepath.relative_to(_project_root))

    with portalocker.Lock(
        str(filepath),
        mode="w",
        encoding="utf-8",
        timeout=10,
        flags=portalocker.LOCK_EX,
    ) as fh:
        fh.write(draft_text)

    return rel_path


def _open_editor(initial_text: str) -> str:
    """
    Open $EDITOR with the draft text. If $EDITOR is not set, fall back to
    inline terminal prompt. Returns the final draft text.
    """
    editor = os.environ.get("EDITOR", "").strip()

    if editor:
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8"
        ) as tmp:
            tmp.write(initial_text)
            tmp_path = tmp.name
        try:
            subprocess.run([editor, tmp_path], check=True)
            with open(tmp_path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except (subprocess.SubprocessError, FileNotFoundError):
            pass
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    # Fallback: inline edit in terminal.
    print("\n[No $EDITOR set — paste your replacement draft below.]")
    print("[Enter a blank line followed by END on its own line to finish.]\n")
    lines = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line.strip().upper() == "END":
            break
        lines.append(line)
    edited = "\n".join(lines).strip()
    return edited if edited else initial_text


def _render_card(
    business_name: str,
    suburb: str,
    draft: str,
    verification_summary: str,
) -> None:
    """Print the approval card to terminal."""
    width = 60
    border = "=" * width
    print(f"\n{border}")
    print("  PITCHGUARD — APPROVAL REQUIRED")
    print(border)
    print(f"  Business : {business_name}")
    print(f"  Suburb   : {suburb}")
    print(f"  Verified : {verification_summary}")
    print(border)
    print("  DRAFT PITCH:")
    print()
    # Indent draft lines for readability
    for line in draft.splitlines():
        print(f"    {line}")
    print()
    print(border)


# ---------------------------------------------------------------------------
# MCP tool
# ---------------------------------------------------------------------------

@mcp.tool()
def request_approval(
    business_name: str,
    suburb: str,
    draft: str,
    verification_summary: str,
) -> dict[str, Any]:
    """
    Present a formatted approval card to the human operator and block until
    they respond. The agent cannot send anything without this gate being passed.

    Args:
        business_name: Business name for display.
        suburb: Suburb for display and draft naming.
        draft: The pitch draft text to review.
        verification_summary: One-line summary of the no-website verification result.

    Returns:
        {
            "approved": bool,
            "edited_draft": str or null (only set if operator chose 'e'),
            "draft_file": str or null (relative path, set on approval),
            "rejected_reason": str or null,
            "decided_at": ISO-8601 timestamp
        }
    """
    _render_card(business_name, suburb, draft, verification_summary)

    decided_at = None
    final_draft = draft

    while True:
        try:
            choice = input("  Approve? [y / n / e (edit)]: ").strip().lower()
        except EOFError:
            # Non-interactive environment — treat as rejection.
            choice = "n"

        decided_at = datetime.now(tz=timezone.utc).isoformat()

        if choice == "y":
            draft_file = _save_draft(business_name, suburb, final_draft)
            return {
                "approved": True,
                "edited_draft": None,
                "draft_file": draft_file,
                "rejected_reason": None,
                "decided_at": decided_at,
            }

        elif choice == "n":
            try:
                reason = input("  Reason for rejection (optional, press Enter to skip): ").strip()
            except EOFError:
                reason = ""
            return {
                "approved": False,
                "edited_draft": None,
                "draft_file": None,
                "rejected_reason": reason or "No reason given.",
                "decided_at": decided_at,
            }

        elif choice == "e":
            final_draft = _open_editor(final_draft)
            # Re-render the card with the edited draft before asking again.
            _render_card(business_name, suburb, final_draft, verification_summary)
            print("  [Draft updated. Review above and approve or reject.]\n")
            # Loop back to ask again.

        else:
            print("  Please enter y, n, or e.")


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
