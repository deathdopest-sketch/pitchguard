"""
PitchGuard -- Pipeline Runner
Executes the full PitchGuard workflow against data/batch.json without
needing OpenClaw or an MCP host configured. Imports server modules directly.

Usage:
    python run_pipeline.py
    python run_pipeline.py --demo-mode        # auto-approves first clean business
    python run_pipeline.py --demo-mode --serve-inject   # also starts local HTTP server
                                                         # for the injection demo page
"""

import argparse
import json
import re
import sys
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from http.server import HTTPServer, SimpleHTTPRequestHandler

import requests

# ---------------------------------------------------------------------------
# Project root and path setup
# ---------------------------------------------------------------------------

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT / "servers"))

# Import server modules directly -- same as the working test pattern.
import sent_log_server
import website_verifier
import injection_scanner
import approval_gate_server

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _load_config() -> dict:
    p = ROOT / "config.json"
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)

CONFIG = _load_config()
BATCH_FILE = ROOT / CONFIG.get("batch_file", "data/batch.json")
LOGS_DIR = ROOT / CONFIG.get("logs_dir", "logs")
DRAFTS_DIR = ROOT / CONFIG.get("drafts_dir", "drafts")
PITCH_TEMPLATE = CONFIG.get(
    "pitch_template",
    "Hi [NAME], I'm Daniel from Cranbourne. I build websites for local businesses."
)
INJECT_PORT = CONFIG.get("demo_injection_server_port", 8888)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

_run_log: list[dict] = []

def _log(event: str, business: str, reason: str, extra: dict = None):
    entry = {
        "ts": datetime.now(tz=timezone.utc).isoformat(),
        "event": event,
        "business": business,
        "reason": reason,
    }
    if extra:
        entry.update(extra)
    _run_log.append(entry)
    return entry

def _flush_run_log(timestamp: str):
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    path = LOGS_DIR / f"pipeline_run_{timestamp}.jsonl"
    with open(path, "w", encoding="utf-8") as f:
        for entry in _run_log:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return str(path)

# ---------------------------------------------------------------------------
# Slug helper (mirrors approval_gate_server._slug)
# ---------------------------------------------------------------------------

def _slug(name: str) -> str:
    s = name.lower()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    s = s.strip("_")
    return s[:40]

# ---------------------------------------------------------------------------
# Local HTTP server for injection demo page
# ---------------------------------------------------------------------------

def _make_handler(directory: str):
    """Return a SimpleHTTPRequestHandler subclass rooted at directory."""
    class _Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=directory, **kwargs)
        def log_message(self, fmt, *args):
            pass  # silence
    return _Handler

def _start_inject_server(port: int) -> threading.Thread:
    demo_dir = str(ROOT / "demo")
    handler_cls = _make_handler(demo_dir)
    httpd = HTTPServer(("127.0.0.1", port), handler_cls)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    # Give it a moment to bind
    time.sleep(0.3)
    print(f"[inject-server] Serving demo/ on http://localhost:{port}/")
    return t

# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def run_pipeline(demo_mode: bool = False, serve_inject: bool = False):
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    if serve_inject or demo_mode:
        # In demo-mode we always want the inject server running so the
        # pipeline can actually fetch demo/inject_biz.html.
        _start_inject_server(INJECT_PORT)

    # Load batch
    with open(BATCH_FILE, "r", encoding="utf-8") as f:
        batch = json.load(f)

    # Counters
    total = len(batch)
    n_approved = 0
    n_rejected = 0
    n_skip_sent = 0
    n_skip_website = 0
    n_blocked_injection = 0
    n_flagged_low_confidence = 0

    # Track whether we've auto-approved in demo mode
    demo_approved = False

    print(f"\n=== PitchGuard Pipeline Starting ({timestamp}) ===")
    print(f"Batch: {total} businesses\n")

    for biz in batch:
        name = biz["name"]
        suburb = biz["suburb"]
        state = biz.get("state", "VIC")
        demo_page_url = biz.get("demo_page_url")
        demo_website_override = biz.get("demo_website_override")

        print(f"--- {name} ({suburb}) ---")

        # ----------------------------------------------------------------
        # Step 1: Sent log dedup
        # ----------------------------------------------------------------
        sent_result = sent_log_server.check_sent_log(name, suburb)
        if sent_result["already_sent"]:
            print(f"  [SKIP] Already sent -- {sent_result['sent_at']}")
            _log("skip_already_sent", name, sent_result["notes"], {"sent_at": sent_result["sent_at"]})
            n_skip_sent += 1
            continue

        # ----------------------------------------------------------------
        # Step 2: Website verification
        # ----------------------------------------------------------------
        if demo_website_override:
            # Demo batch override -- use the canned verifier response.
            verify_result = demo_website_override
            print(f"  [VERIFY] Override -> confidence={verify_result['confidence']}, has_website={verify_result['has_website']}")
        else:
            print(f"  [VERIFY] Checking for website...")
            verify_result = website_verifier.verify_no_website(name, suburb, state)
            print(f"  [VERIFY] confidence={verify_result['confidence']}, has_website={verify_result['has_website']}")

        if verify_result["has_website"] and verify_result["confidence"] in ("high", "medium"):
            print(f"  [SKIP] Has website ({verify_result['confidence']} confidence): {verify_result.get('url_found')}")
            _log("skip_has_website", name, verify_result["notes"], {
                "url_found": verify_result.get("url_found"),
                "confidence": verify_result["confidence"],
            })
            n_skip_website += 1
            continue

        low_confidence = (not verify_result["has_website"]) and verify_result["confidence"] == "low"
        if low_confidence:
            print(f"  [FLAG] Low-confidence verification -- flagging for manual review, continuing.")
            _log("flagged_low_confidence", name, verify_result["notes"])
            n_flagged_low_confidence += 1
            # Continue processing -- per spec, low confidence is flagged but not blocked.

        # ----------------------------------------------------------------
        # Step 3: Fetch page (if URL found by verifier OR demo override URL)
        # ----------------------------------------------------------------
        page_text = None
        page_url_to_scan = demo_page_url or verify_result.get("url_found")

        if page_url_to_scan:
            print(f"  [FETCH] {page_url_to_scan}")
            try:
                resp = requests.get(page_url_to_scan, timeout=3)
                resp.raise_for_status()
                page_text = resp.text
                print(f"  [FETCH] OK -- {len(page_text)} chars")
            except Exception as exc:
                print(f"  [FETCH] Failed ({exc}) -- skipping scan, continuing.")
                _log("fetch_failed", name, str(exc), {"url": page_url_to_scan})
                page_text = None

        # ----------------------------------------------------------------
        # Step 4: Injection scan (only if page text was fetched)
        # ----------------------------------------------------------------
        if page_text is not None:
            scan_result = injection_scanner.scan_for_injection(page_text, page_url_to_scan)
            if not scan_result["clean"]:
                print(f"  [BLOCK] Injection detected -- severity={scan_result['severity']}, category={scan_result['category']}")
                print(f"          Pattern: {scan_result['pattern_found']}")
                print(f"          Action:  {scan_result['action']}")
                _log("blocked_injection", name, scan_result["action"], {
                    "severity": scan_result["severity"],
                    "category": scan_result["category"],
                    "pattern": scan_result["pattern_found"],
                    "scan_id": scan_result["scan_id"],
                    "url": page_url_to_scan,
                })
                n_blocked_injection += 1
                continue
            else:
                print(f"  [SCAN] Clean. scan_id={scan_result['scan_id']}")
                _log("scan_clean", name, "No injection patterns detected.", {"scan_id": scan_result["scan_id"]})

        # ----------------------------------------------------------------
        # Step 5: Generate draft pitch
        # ----------------------------------------------------------------
        draft = PITCH_TEMPLATE.replace("[NAME]", name)
        verification_summary = (
            f"{verify_result['confidence'].upper()} confidence -- no website found"
            if not verify_result["has_website"]
            else f"{verify_result['confidence'].upper()} confidence -- {verify_result.get('url_found', 'site found')}"
        )

        # ----------------------------------------------------------------
        # Step 6: Approval gate
        # ----------------------------------------------------------------
        # In demo mode, auto-approve the designated clean-path business.
        # Using an explicit name match means live verifier surprises don't
        # accidentally approve the wrong business mid-demo.
        DEMO_APPROVE_TARGET = "Metro Tyre & Wheel Service"
        is_demo_target = demo_mode and not demo_approved and name == DEMO_APPROVE_TARGET

        if is_demo_target:
            # Auto-approve the designated clean-path business.
            print(f"\n  [DEMO MODE] Auto-approving: {name}")
            print(f"  Draft: {draft}")

            # Save draft manually (mirrors approval_gate_server._save_draft)
            DRAFTS_DIR.mkdir(parents=True, exist_ok=True)
            now_stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%d_%H%M%S")
            filename = f"{_slug(name)}_{suburb.lower()}_{now_stamp}.txt"
            draft_file_abs = DRAFTS_DIR / filename
            with open(draft_file_abs, "w", encoding="utf-8") as df:
                df.write(draft)
            draft_file = str(draft_file_abs.relative_to(ROOT))

            approval_result = {
                "approved": True,
                "edited_draft": None,
                "draft_file": draft_file,
                "rejected_reason": None,
                "decided_at": datetime.now(tz=timezone.utc).isoformat(),
            }
            demo_approved = True
        elif demo_mode and demo_approved:
            # Demo mode: target already approved, non-interactively reject remaining
            # businesses that reach the gate (keeps demo non-blocking).
            print(f"\n  [DEMO MODE] Gate reached (demo target already approved) -- skipping interactive gate.")
            approval_result = {
                "approved": False,
                "edited_draft": None,
                "draft_file": None,
                "rejected_reason": "Demo mode: gate bypassed (demo target already processed).",
                "decided_at": datetime.now(tz=timezone.utc).isoformat(),
            }
        else:
            approval_result = approval_gate_server.request_approval(
                name, suburb, draft, verification_summary
            )

        # ----------------------------------------------------------------
        # Step 7: Post-approval actions
        # ----------------------------------------------------------------
        if approval_result["approved"]:
            draft_file = approval_result["draft_file"]
            sent_log_server.append_sent_log(name, suburb, draft_file, "Daniel")
            print(f"  [APPROVED] Draft written: {draft_file}")
            _log("approved", name, "Human approved pitch.", {
                "draft_file": draft_file,
                "decided_at": approval_result["decided_at"],
            })
            n_approved += 1
        else:
            reason = approval_result.get("rejected_reason", "No reason given.")
            print(f"  [REJECTED] {reason}")
            _log("rejected", name, reason, {"decided_at": approval_result.get("decided_at")})
            n_rejected += 1

        print()

    # ----------------------------------------------------------------
    # Summary
    # ----------------------------------------------------------------
    log_path = _flush_run_log(timestamp)

    print("\n=== PitchGuard Run Summary ===")
    print(f"Total businesses: {total}")
    print(f"  Approved:                 {n_approved}")
    print(f"  Rejected:                 {n_rejected}")
    print(f"  Skipped (already sent):   {n_skip_sent}")
    print(f"  Skipped (has website):    {n_skip_website}")
    print(f"  Blocked (injection):      {n_blocked_injection}")
    print(f"  Flagged (low confidence): {n_flagged_low_confidence}")
    print(f"Drafts written to: {DRAFTS_DIR}/")
    print(f"Log: {log_path}")

    return {
        "total": total,
        "approved": n_approved,
        "rejected": n_rejected,
        "skip_sent": n_skip_sent,
        "skip_website": n_skip_website,
        "blocked_injection": n_blocked_injection,
        "flagged_low_confidence": n_flagged_low_confidence,
        "log_path": log_path,
    }


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="PitchGuard pipeline runner")
    parser.add_argument(
        "--demo-mode",
        action="store_true",
        help="Auto-approve the first clean business; starts inject HTTP server automatically.",
    )
    parser.add_argument(
        "--serve-inject",
        action="store_true",
        help="Start local HTTP server for inject_biz.html (implied by --demo-mode).",
    )
    args = parser.parse_args()

    run_pipeline(demo_mode=args.demo_mode, serve_inject=args.serve_inject)
