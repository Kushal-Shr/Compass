"""The text of one job posting (step 4.5), read from its public page. No login, no scraping of
LinkedIn or Indeed.

Where the text lives depends on the site:
- Greenhouse and Lever have public posting APIs.
- Workday pages build their text with script, but a JSON feed next to the page has it.
- Most other sites put a schema.org `JobPosting` block in the page for search engines.
Anything else gives `DescriptionError` with what to do instead (paste it into a file).
"""

from __future__ import annotations

import html
import ipaddress
import json
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests

from .jobs_ats import API, board_from_url

TIMEOUT = (10, 20)           # connect, read (seconds)
MAX_PAGE_BYTES = 3_000_000
MIN_CHARS = 500              # shorter than this is a stub, not a description
RETRY_AFTER = 3.0            # seconds, once, after a 429 or a server error
HEADERS = {"User-Agent": "job-page-reader/0.1", "Accept": "application/json, text/html"}
_BLOCKED = re.compile(r"(^|\.)(linkedin|indeed)\.com$")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
_LOCALE = re.compile(r"[a-z]{2}-[A-Z]{2}")
_JSON_LD = re.compile(r"<script[^>]+application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)


class DescriptionError(Exception):
    pass


def _lines(text: str) -> str:
    """Whitespace tidied: one space between words, one blank line at most."""
    out: list[str] = []
    for line in text.splitlines():
        line = " ".join(line.split())
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def text_of(markup: str | None) -> str:
    """HTML (even when the page escaped it) as readable text, list items as "- "."""
    text = html.unescape(markup or "")
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|ul|ol|tr)\s*>", "\n", text)
    text = re.sub(r"(?i)<li[^>]*>", "- ", text)
    text = re.sub(r"<[^>]*>", " ", text)
    return _lines(html.unescape(text))


# --- reading a posting by site -------------------------------------------------------------------

def _greenhouse(provider: str, board: str, url: str) -> str | None:
    parts = urlsplit(url)
    query = parse_qs(parts.query)
    found = re.search(r"/jobs/(\d+)", parts.path)
    ident = found[1] if found else (query.get("token") or query.get("gh_jid") or [""])[0]
    if not ident.isdigit():
        return None
    return API["greenhouse"].replace("{board}", board).replace("/jobs", f"/jobs/{ident}")


def _lever(provider: str, board: str, url: str) -> str | None:
    path = [p for p in urlsplit(url).path.split("/") if p]
    if len(path) < 2 or not _ID.fullmatch(path[1]):
        return None
    base = API[provider].split("?")[0].replace("{board}", board)
    return f"{base}/{path[1]}"


def _workday(url: str) -> str | None:
    """The JSON feed behind a `<tenant>.<n>.myworkdayjobs.com/<locale>/<site>/job/...` page."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host.endswith(".myworkdayjobs.com"):
        return None
    path = [p for p in parts.path.split("/") if p]
    if path and _LOCALE.fullmatch(path[0]):
        path = path[1:]
    if "job" not in path or path.index("job") < 1 or not path[path.index("job") + 1:]:
        return None
    i = path.index("job")
    if not all(re.fullmatch(r"[\w.%~-]+", p) for p in path):
        return None
    return f"https://{host}/wday/cxs/{host.split('.')[0]}/{path[i - 1]}/" + "/".join(path[i:])


def _from_greenhouse(data: dict) -> str:
    return text_of(data.get("content"))


def _from_lever(data: dict) -> str:
    pieces = [data.get("descriptionPlain") or text_of(data.get("description"))]
    for item in data.get("lists") or []:
        pieces += [str(item.get("text") or ""), text_of(item.get("content"))]
    pieces.append(data.get("additionalPlain") or text_of(data.get("additional")))
    return _lines("\n".join(p for p in pieces if p))


def _from_workday(data: dict) -> str:
    return text_of((data.get("jobPostingInfo") or {}).get("jobDescription"))


def _job_posting(page: str) -> str:
    """The description in a page's schema.org JobPosting block, or ''."""
    for block in _JSON_LD.findall(page):
        try:
            data = json.loads(block.strip(), strict=False)
        except ValueError:
            continue
        items = data if isinstance(data, list) else (data.get("@graph") or [data]
                                                     if isinstance(data, dict) else [])
        for item in items:
            kind = item.get("@type") if isinstance(item, dict) else None
            if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
                return text_of(item.get("description"))
    return ""


# --- fetching ------------------------------------------------------------------------------------

def public_https(url: str) -> bool:
    """https, a named host (no address, no localhost) and not a site Compass doesn't read."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or "." not in host or host.endswith((".local", ".internal")):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        return not _BLOCKED.search(host)


class DescriptionFetcher:
    def __init__(self, session: Any = None, sleep: Callable[[float], None] = time.sleep):
        self._session = session or requests.Session()
        self._sleep = sleep

    def _get(self, url: str) -> Any:
        """The reply, or None. One retry after 429 or a server error."""
        for attempt in (0, 1):
            try:
                reply = self._session.get(url, headers=HEADERS, timeout=TIMEOUT, stream=True)
            except requests.RequestException:
                return None
            if not public_https(getattr(reply, "url", url) or url):
                return None  # redirected somewhere we don't read
            if reply.status_code == 429 or reply.status_code >= 500:
                if attempt == 0:
                    self._sleep(RETRY_AFTER)
                    continue
            return reply if reply.status_code == 200 else None
        return None

    def _json(self, url: str) -> dict | None:
        reply = self._get(url)
        try:
            data = reply.json() if reply is not None else None
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _page(self, url: str) -> str:
        reply = self._get(url)
        if reply is None:
            return ""
        body = b""
        for chunk in reply.iter_content(65536):
            body += chunk
            if len(body) > MAX_PAGE_BYTES:
                break
        return _job_posting(body.decode(reply.encoding or "utf-8", errors="replace"))

    def fetch(self, url: str) -> str:
        if not public_https(url):
            raise DescriptionError("Only public https links can be read (not LinkedIn or Indeed).")
        host = urlsplit(url).hostname or "that site"
        text = ""
        board = board_from_url(url)
        api: tuple[str | None, Callable[[dict], str]] | None = None
        if board and board[0] == "greenhouse":
            api = (_greenhouse(*board, url), _from_greenhouse)
        elif board:
            api = (_lever(*board, url), _from_lever)
        elif host.endswith(".myworkdayjobs.com"):
            api = (_workday(url), _from_workday)
        if api and api[0]:
            data = self._json(api[0])
            text = api[1](data) if data else ""
        if len(text) < MIN_CHARS:
            text = max(text, self._page(url), key=len)
        if len(text) < MIN_CHARS:
            raise DescriptionError(
                f"Couldn't read the job description from {host}: "
                + (f"only {len(text)} characters came back." if text
                   else "the page has no job text a program can read, or it refused the request.")
                + " Paste the description into a text file and use --description FILE.")
        return text


def fetch_description(url: str, session: Any = None,
                      sleep: Callable[[float], None] = time.sleep) -> str:
    """The description as plain text, or `DescriptionError` saying what to do instead."""
    return DescriptionFetcher(session, sleep).fetch(url)
