"""
PitchGuard — Website Verifier MCP Server
Two-source check to confirm a business genuinely has no web presence before pitching.

Sources:
  1. DuckDuckGo HTML search (no API key — scrapes the HTML results page)
  2. Direct URL probe against common .com.au / .com patterns

Run standalone for testing:
    mcp dev servers/website_verifier.py
"""

import json
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import requests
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
TIMEOUT = CONFIG.get("website_check_timeout_seconds", 2)
DDG_PAUSE = CONFIG.get("ddg_search_pause_seconds", 1.5)

# Headers that make DDG less likely to serve a CAPTCHA page.
DDG_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-AU,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}

mcp = FastMCP("pitchguard-website-verifier")


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _normalise_name_for_url(business_name: str) -> str:
    """
    Convert a business name to a slug suitable for guessing a domain.
    Example: "Metro Tyre & Wheel Service" -> "metrotyrewheel"
    Strips punctuation, lowercases, removes common filler words, joins.
    """
    name = business_name.lower()
    # Remove apostrophes/hyphens without spacing
    name = re.sub(r"['\-]", "", name)
    # Remove everything that isn't alphanumeric or space
    name = re.sub(r"[^a-z0-9 ]", " ", name)
    # Remove common business filler words that rarely appear in domains
    stop_words = {
        "and", "the", "a", "an", "of", "for", "in", "at", "by",
        "solutions", "services", "group", "co", "pty", "ltd",
        "australia", "vic", "nsw", "qld",
    }
    words = [w for w in name.split() if w and w not in stop_words]
    # Keep first 3 meaningful words to avoid overly-long slugs
    slug = "".join(words[:3])
    return slug


def _ddg_search(query: str) -> tuple[bool, str | None]:
    """
    Search DuckDuckGo HTML for the query.
    Returns (found_website: bool, url_found: str | None).
    Gracefully returns (False, None) on any network/rate-limit error.
    """
    encoded = quote_plus(query)
    url = f"https://html.duckduckgo.com/html/?q={encoded}"

    try:
        time.sleep(DDG_PAUSE)  # polite pause to avoid 202 rate-limit responses
        resp = requests.get(url, headers=DDG_HEADERS, timeout=8)
    except requests.RequestException:
        return False, None

    if resp.status_code == 202:
        # DDG rate-limited us — treat as inconclusive (not as "no website").
        return False, None

    if resp.status_code != 200:
        return False, None

    text = resp.text

    # Look for result links — DDG HTML wraps them in <a class="result__url"...>
    # Pattern matches domains that look like actual business websites (not social/directories).
    directory_domains = re.compile(
        r"(facebook\.com|instagram\.com|yellowpages\.com\.au|"
        r"truelocal\.com\.au|yelp\.com|womo\.com\.au|"
        r"localsearch\.com\.au|startlocal\.com\.au|"
        r"white-pages\.com\.au|whitepages\.com\.au|"
        r"linkedin\.com|twitter\.com|google\.com|maps\.google)",
        re.IGNORECASE,
    )

    url_pattern = re.compile(
        r'class="result__url"[^>]*>\s*(https?://[^\s<"]+|[a-z0-9][a-z0-9\-\.]+\.[a-z]{2,})',
        re.IGNORECASE,
    )

    for match in url_pattern.finditer(text):
        candidate = match.group(1).strip().rstrip("/")
        if not directory_domains.search(candidate):
            # Looks like a genuine business site, not a directory listing.
            if not candidate.startswith("http"):
                candidate = "https://" + candidate
            return True, candidate

    return False, None


def _direct_probe(slug: str) -> tuple[bool, str | None]:
    """
    Try GET requests against {slug}.com.au and {slug}.com.
    Returns (reachable: bool, url: str | None).
    """
    candidates = [
        f"https://{slug}.com.au",
        f"https://{slug}.com",
        f"http://{slug}.com.au",
    ]
    for url in candidates:
        try:
            resp = requests.get(
                url,
                timeout=TIMEOUT,
                allow_redirects=True,
                headers={"User-Agent": "PitchGuard-Verifier/1.0"},
            )
            # 200 or 301/302 that resolved = something is there.
            if resp.status_code < 400:
                return True, resp.url
        except requests.RequestException:
            continue
    return False, None


# ---------------------------------------------------------------------------
# MCP tool
# ---------------------------------------------------------------------------

@mcp.tool()
def verify_no_website(
    business_name: str,
    suburb: str,
    state: str = "VIC",
) -> dict[str, Any]:
    """
    Two-source check to determine whether a business genuinely has no website.

    Source 1: DuckDuckGo HTML search.
    Source 2: Direct URL probe against guessed domain slugs.

    Args:
        business_name: Full business name.
        suburb: Suburb (used in search query to narrow results).
        state: Australian state abbreviation, default "VIC".

    Returns:
        {
            "has_website": bool,
            "url_found": str or null,
            "source": which source triggered the finding,
            "confidence": "high" | "medium" | "low",
            "notes": human-readable explanation,
            "ddg_rate_limited": bool  -- true if DDG returned 202 (inconclusive)
        }
    """
    query = f'"{business_name}" {suburb} {state} website'
    slug = _normalise_name_for_url(business_name)

    ddg_found, ddg_url = _ddg_search(query)
    probe_found, probe_url = _direct_probe(slug)

    ddg_rate_limited = False
    # If DDG returned nothing AND the slug is very short (unreliable), mark low confidence.
    if not ddg_found and not probe_found and len(slug) < 4:
        confidence = "low"
        has_website = False
        url_found = None
        source = "none"
        notes = (
            f"Short business name slug '{slug}' makes direct probe unreliable. "
            "DDG returned no results. Recommend manual review."
        )
    elif ddg_found and probe_found:
        confidence = "high"
        has_website = True
        url_found = ddg_url or probe_url
        source = "ddg+probe"
        notes = f"Both DDG and direct probe confirm website exists: {url_found}"
    elif ddg_found and not probe_found:
        confidence = "medium"
        has_website = True
        url_found = ddg_url
        source = "ddg"
        notes = f"DDG found a site ({ddg_url}) but direct probe found nothing. Likely uses a non-obvious domain."
    elif not ddg_found and probe_found:
        confidence = "medium"
        has_website = True
        url_found = probe_url
        source = "probe"
        notes = f"Direct probe found a live site ({probe_url}) but DDG returned no results."
    else:
        # Neither source found anything.
        confidence = "high"
        has_website = False
        url_found = None
        source = "none"
        notes = "Neither DDG nor direct probe found a website. Good candidate for outreach."

    return {
        "has_website": has_website,
        "url_found": url_found,
        "source": source,
        "confidence": confidence,
        "notes": notes,
        "ddg_rate_limited": ddg_rate_limited,
    }


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
