"""Extract M3U8 stream URLs from video hosting page URLs."""

import json
import re
from typing import Optional

import aiohttp

from utils.colors import Colors, printc

# Browser-like headers to avoid bot detection on video hosting sites
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "DNT": "1",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}


def is_direct_m3u8_url(url: str) -> bool:
    """Return True if the URL points directly to an M3U8 playlist file."""
    clean = url.split("?")[0].rstrip("/").lower()
    return clean.endswith(".m3u8")


async def extract_m3u8_from_page(
    session: aiohttp.ClientSession,
    page_url: str,
) -> Optional[str]:
    """
    Fetch a video page and return the best M3U8 stream URL found in it.

    Tries two strategies in order:
    1. Parse a ``flashvars_XXXX`` JavaScript object and select the
       highest-quality HLS ``mediaDefinition``.
    2. Generic regex scan of the raw HTML for any ``.m3u8`` URL, preferring
       those that contain ``master`` in their path.

    Args:
        session: Existing aiohttp client session.
        page_url: URL of the web page hosting the video.

    Returns:
        An M3U8 URL string, or None if extraction failed.
    """
    printc("Fetching page to extract M3U8 stream URL...", Colors.BLUE)

    try:
        # ssl=False: some video hosting sites use certificate chains where the
        # intermediate CA's Basic Constraints extension is not marked critical,
        # which Python's strict SSL rejects but browsers accept.
        async with session.get(
            page_url, headers=BROWSER_HEADERS, ssl=False
        ) as response:
            if response.status == 410:
                printc(
                    "Failed to fetch page: HTTP 410 Gone — the video has been deleted or removed",
                    Colors.RED,
                )
                return None
            if response.status != 200:
                printc(f"Failed to fetch page: HTTP {response.status}", Colors.RED)
                return None
            html = await response.text()
    except Exception as e:
        printc(f"Error fetching page: {e}", Colors.RED)
        return None

    m3u8_url = _extract_from_flashvars(html) or _extract_by_regex(html)

    if m3u8_url:
        printc(f"Extracted M3U8 URL: '{m3u8_url}'", Colors.GREEN)
    else:
        printc("No M3U8 stream URL found in page source", Colors.RED)

    return m3u8_url


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _extract_from_flashvars(html: str) -> Optional[str]:
    """
    Parse a ``var flashvars_XXXXXX = {...};`` JS object and return the
    highest-quality direct HLS (.m3u8) URL from ``mediaDefinitions``.
    """
    match = re.search(r"var\s+flashvars_\d+\s*=\s*\{", html)
    if not match:
        return None

    start = match.end() - 1  # index of the opening '{'
    json_str = _extract_balanced_braces(html, start)
    if not json_str:
        return None

    try:
        data = json.loads(json_str)
    except (json.JSONDecodeError, ValueError):
        return None

    candidates: list[tuple[int, str]] = []
    f1_candidates: list[tuple[int, str]] = []  # single-use tokens, last resort

    for defn in data.get("mediaDefinitions", []):
        video_url = defn.get("videoUrl", "")
        # Only accept direct M3U8 URLs (skip API endpoints)
        if not video_url or ".m3u8" not in video_url:
            continue
        try:
            quality = int(defn.get("quality", 0))
        except (ValueError, TypeError):
            quality = 0
        # Prefer non-f=1 URLs; keep f=1 (single-use CDN tokens) as last resort
        if "f=1" in video_url:
            f1_candidates.append((quality, video_url))
        else:
            candidates.append((quality, video_url))

    # Use best non-f=1 URL; fall back to f=1 if that's all we have
    best = candidates or f1_candidates
    if not best:
        return None

    best.sort(key=lambda x: x[0], reverse=True)
    return best[0][1]


def _extract_balanced_braces(text: str, start: int) -> Optional[str]:
    """
    Return the complete JSON object from ``text[start:]`` where ``start``
    points to the opening ``{``.  Handles nested objects and string literals
    (including backslash escapes) correctly.
    """
    depth = 0
    in_string = False
    i = start
    n = len(text)

    while i < n:
        c = text[i]
        if in_string:
            if c == "\\":
                i += 2  # skip next character (escaped)
                continue
            if c == '"':
                in_string = False
        else:
            if c == '"':
                in_string = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return text[start : i + 1]
        i += 1

    return None


def _extract_by_regex(html: str) -> Optional[str]:
    """
    Generic fallback: scan raw HTML for any ``.m3u8`` URL.
    Prefers URLs that contain ``master`` (master playlists) over segment playlists.
    Handles backslash-escaped forward slashes common in JS string literals.
    """
    # Un-escape \/ → / before searching
    html_clean = html.replace("\\/", "/")

    for pattern in (
        r'"(https?://[^"]+\.m3u8[^"]*)"',  # double-quoted JS/JSON string
        r"'(https?://[^']+\.m3u8[^']*)'",  # single-quoted JS string
        r"(https?://\S+\.m3u8(?:\?\S*)?)",  # bare URL
    ):
        matches = re.findall(pattern, html_clean)
        if matches:
            master = [u for u in matches if "master" in u.lower()]
            return master[0] if master else matches[0]

    return None
