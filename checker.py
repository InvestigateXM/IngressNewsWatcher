#!/usr/bin/env python3
"""Ingress news, support center, App Store, Betaspike version, events calendar and merch shop change monitor. Sends Telegram notifications on changes."""

import base64
import copy
import difflib
import hashlib
import json
import logging
import os
import re
import sys
import time
from html import escape, unescape
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urldefrag, urljoin

try:
    import fcntl
    _FCNTL_AVAILABLE = True
except ImportError:
    _FCNTL_AVAILABLE = False  # Windows — locking skipped

import requests
from bs4 import BeautifulSoup, Comment, NavigableString
from dotenv import load_dotenv

load_dotenv()

BASE_URL = "https://ingress.com"
NEWS_URL = f"{BASE_URL}/news"
ZENDESK_API_URL = "https://support.ingress.com/api/v2/help_center/en-us/articles?page[size]=100"
ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup?id=576505181&country=us"
EVENTS_URL = "https://prod-ingress.ingress.com/plfe/events"
SHOP_URL = "https://ingressmerch.myshopify.com"
BETASPIKE_VERSION_URL = "https://betaspike.admin.ingress.com/version"
STATE_FILE = Path(__file__).parent / "state.json"
LOCK_FILE = Path(__file__).parent / ".lock"
FULL_SCAN_INTERVAL = 3600  # seconds (1 hour)
NEWS_FETCH_WORKERS = 10    # concurrent article fetches
NON_ARTICLE_SLUGS = {"/news/events"}
DEBUG_DIR = Path(__file__).parent / "debug"  # raw HTML of incomplete/unstable article fetches
DEBUG_KEEP = 20            # newest debug dumps to keep
CONFIRM_DELAY = 5          # seconds to wait before re-fetching an article that looks changed

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger(__name__)

SESSION = requests.Session()
SESSION.headers["User-Agent"] = "IngressDiff/1.0 (https://github.com/InvestigateXM/IngressNewsWatcher)"


class RateLimitError(RuntimeError):
    """Raised when a server persistently returns 429 after all retries."""


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception as exc:
            log.warning("Could not read state file, starting fresh: %s", exc)
    return {"last_full_scan": None, "articles": {}, "support_articles": {}, "app_store": {}}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def fetch(url: str, method: str = "GET") -> requests.Response | None:
    """Fetch a URL, retrying on 429 with Retry-After backoff.
    Raises RateLimitError if the server keeps rate limiting after all retries."""
    for attempt in range(1, 4):
        try:
            resp = SESSION.request(method, url, timeout=15)
        except requests.RequestException as exc:
            log.warning("Request failed for %s: %s", url, exc)
            return None
        if resp.status_code != 429:
            if resp.status_code >= 400:
                log.warning("HTTP %d for %s", resp.status_code, url)
            return resp
        retry_after = int(resp.headers.get("Retry-After", 5 * attempt))
        log.warning("Rate limited by server (attempt %d/3), backing off %ds: %s", attempt, retry_after, url)
        time.sleep(retry_after)
    raise RateLimitError(f"Persistent rate limiting after 3 attempts: {url}")


# ---------------------------------------------------------------------------
# Listing page parsing
# ---------------------------------------------------------------------------

def parse_max_page(html: str) -> int:
    soup = BeautifulSoup(html, "lxml")
    nav = soup.find("nav", {"aria-label": "pagination"})
    if not nav:
        return 1
    page_nums = [
        int(m.group(1))
        for a in nav.find_all("a", href=True)
        if (m := re.search(r"page=(\d+)", a["href"]))
    ]
    return max(page_nums, default=1)


def parse_article_slugs(html: str) -> list[str]:
    """Return unique article slugs from a listing page, excluding non-article paths."""
    soup = BeautifulSoup(html, "lxml")
    seen = set()
    slugs = []
    for a in soup.find_all("a", href=re.compile(r"^/news/")):
        href = a["href"].rstrip("/")
        if href in NON_ARTICLE_SLUGS:
            continue
        if href not in seen:
            seen.add(href)
            slugs.append(href)
    return slugs


def crawl_listing(full_scan: bool) -> tuple[list[str], int]:
    """
    Fetch listing pages and return (all_slugs, max_page).
    Quick scan: page 1 only. Full scan: all pages.
    """
    log.info("(News Blog) Fetching listing page 1...")
    resp = fetch(NEWS_URL)
    if not resp or resp.status_code != 200:
        raise RuntimeError("Failed to fetch main news listing page")

    html_p1 = resp.text
    max_page = parse_max_page(html_p1)
    slugs = parse_article_slugs(html_p1)
    log.info("(News Blog) Page 1: %d articles found (max_page=%d)", len(slugs), max_page)

    if full_scan and max_page > 1:
        for page in range(2, max_page + 1):
            log.info("(News Blog) Fetching listing page %d/%d...", page, max_page)
            resp = fetch(f"{NEWS_URL}?page={page}")
            if not resp or resp.status_code != 200:
                log.warning("(News Blog) Failed to fetch page %d, skipping", page)
                continue
            page_slugs = parse_article_slugs(resp.text)
            log.info("(News Blog) Page %d: %d articles found", page, len(page_slugs))
            for s in page_slugs:
                if s not in slugs:
                    slugs.append(s)
        log.info("(News Blog) Full listing crawl complete: %d articles across %d pages", len(slugs), max_page)

    return slugs, max_page


# ---------------------------------------------------------------------------
# Article content extraction
# ---------------------------------------------------------------------------

def extract_content(html: str) -> tuple[str, str, str]:
    """
    Returns (title, content_hash, content_text).
    Strips CSS module class attrs before hashing so CSS-only deploys don't trigger false positives.
    """
    soup = BeautifulSoup(html, "lxml")
    article = soup.find("article", {"aria-labelledby": "news-title"})
    if not article:
        return "", "", ""

    # Remove share/footer section inside article before stripping classes
    for tag in article.find_all("div"):
        classes = " ".join(tag.get("class", []))
        if "share" in classes:
            tag.decompose()

    title_tag = article.find("h1", id="news-title")
    title = title_tag.get_text(strip=True) if title_tag else ""

    content_text = html_to_md(article)
    content_hash = hashlib.sha256(content_text.encode()).hexdigest()
    return title, content_hash, content_text


# Snapshot format stored in state["articles"/"support_articles"][...]["format"]. Entries without it hold
# the older plain-text snapshot and are re-baselined silently instead of being reported as edited.
CONTENT_FORMAT = "md2"
_MD_INLINE = {"strong": "**", "b": "**", "em": "*", "i": "*", "u": "__", "mark": "==",
              "del": "~~", "s": "~~", "strike": "~~", "code": "`"}
_MD_SKIP = {"script", "style", "svg", "link", "source", "noscript"}
_MD_BLOCK = {"p", "div", "figure", "figcaption", "table", "thead", "tbody", "ul", "ol", "blockquote",
             "section", "header", "footer", "pre"}


def html_to_md(el) -> str:
    """Render article HTML as a Markdown-like snapshot, one block per line. Formatting
    (bold, strikethrough, highlight, links, images, headings, table rows) stays visible as
    markers, so a formatting-only change alters the hash and shows up in the diff.
    CSS classes are ignored: their module hashes change on every site rebuild.
    Ids that links in the article point to are kept ("## Heading {#id}", or a "{#id}" line),
    so the report can jump to them."""
    refs = {a["href"].split("#", 1)[1] for a in el.find_all("a", href=True) if "#" in a["href"]}
    lines = (line.strip() for line in _md(el, refs).split("\n"))
    return "\n".join(line for line in lines if line)


def _without_id(el):
    """Copy of el without its id, so _md doesn't emit the anchor twice."""
    el = copy.copy(el)
    del el["id"]
    return el


def _md_table(table, refs: set) -> str:
    """One line per row. A merged cell (rowspan/colspan) is repeated in every position it covers,
    prefixed "↑ " (covered from above) or "← " (from the left): each row stays readable on its own,
    and the report can rebuild the merged cells."""
    rows = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
    grid: dict[tuple[int, int], str] = {}
    for r, tr in enumerate(rows):
        c = 0
        for cell in tr.find_all(["td", "th"], recursive=False):
            while (r, c) in grid:
                c += 1
            text = re.sub(r" {2,}", " ", _md(cell, refs).strip().replace("\n", " / ")).replace("|", "¦")
            span = lambda a: min(int(a) if str(a).isdigit() and int(a) > 0 else 1, 100)
            rs, cs = span(cell.get("rowspan", 1)), span(cell.get("colspan", 1))
            for dr in range(min(rs, len(rows) - r)):
                for dc in range(cs):
                    grid[(r + dr, c + dc)] = text if not (dr or dc) else ("↑ " if dr else "← ") + text
            c += cs
    width = max((c for _, c in grid), default=-1) + 1
    return "".join("\n| " + " | ".join(grid.get((r, c), "") for c in range(width)) + " |\n"
                   for r in range(len(rows)))


def _md(el, refs: set = frozenset()) -> str:
    if isinstance(el, NavigableString):
        return "" if isinstance(el, Comment) else re.sub(r"\s+", " ", str(el))
    name = el.name
    if name in _MD_SKIP:
        return ""
    anchor = el.get("id") if el.get("id") in refs else None
    if anchor and not re.fullmatch(r"h[1-6]", name):
        return f"\n{{#{anchor}}}\n" + _md(_without_id(el), refs)
    if name == "table":
        return _md_table(el, refs)
    if name == "img":
        return f'\n![{el.get("alt", "")}]({el.get("src", "")})\n' if el.get("src") else ""
    if name == "br":
        return "\n"
    if name == "hr":
        return "\n---\n"
    if name == "eve-date-format" and el.get("timestamp", "").isdigit():
        day = datetime.fromtimestamp(int(el["timestamp"]) / 1000, timezone.utc).date()
        return f"\n[Date: {day.isoformat()}]\n"
    inner = "".join(_md(c, refs) for c in el.children)
    core = inner.strip()
    # keep the whitespace around inline markers so "a <b>b</b> c" doesn't become "a**b**c"
    lead, trail = inner[:len(inner) - len(inner.lstrip())], inner[len(inner.rstrip()):]
    if name in _MD_INLINE:
        m = _MD_INLINE[name]
        return f"{lead}{m}{core}{m}{trail}" if core else inner
    if name == "a" and el.get("href"):
        return f'{lead}[{core}]({el["href"]}){trail}'
    if re.fullmatch(r"h[1-6]", name):
        return f'\n{"#" * int(name[1])} {core}{f" {{#{anchor}}}" if anchor else ""}\n'
    if name == "li":
        # ponytail: nested list items come out flat (no indentation); fine for diffing
        return f"\n- {core}\n"
    if name in _MD_BLOCK:
        return f"\n{inner}\n"
    return inner


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def _tg_token() -> str:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN not set in environment / .env")
    return token


def _tg_chat() -> str:
    chat = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not chat:
        raise RuntimeError("TELEGRAM_CHAT_ID not set in environment / .env")
    return chat


_tg_last_send: float = 0.0  # monotonic timestamp of last successful Telegram POST


def _tg_post(endpoint: str, max_retries: int = 5, **kwargs) -> None:
    """POST to a Telegram Bot API endpoint, retrying on 429 with the server-specified delay."""
    global _tg_last_send
    url = f"https://api.telegram.org/bot{_tg_token()}/{endpoint}"
    for attempt in range(1, max_retries + 1):
        # Enforce one message per second regardless of endpoint
        elapsed = time.monotonic() - _tg_last_send
        if elapsed < 1.0:
            time.sleep(1.0 - elapsed)
        try:
            resp = requests.post(url, timeout=30, **kwargs)
            _tg_last_send = time.monotonic()
        except Exception as exc:
            log.warning("Telegram %s error: %s", endpoint, exc)
            return
        if resp.ok:
            return
        try:
            body = resp.json()
        except Exception:
            body = {}
        if resp.status_code == 429:
            retry_after = body.get("parameters", {}).get("retry_after", 5)
            log.warning("Telegram rate limit hit, waiting %ds (attempt %d/%d)", retry_after, attempt, max_retries)
            time.sleep(retry_after + 1)
        else:
            log.warning("Telegram %s failed: %s", endpoint, resp.text)
            return
    log.warning("Telegram %s gave up after %d attempts", endpoint, max_retries)


def send_message(text: str) -> None:
    _tg_post(
        "sendMessage",
        json={"chat_id": _tg_chat(), "text": text, "parse_mode": "HTML",
              "disable_web_page_preview": False},
    )


def send_document(caption: str, filename: str, content: bytes, mime: str = "text/plain") -> None:
    _tg_post(
        "sendDocument",
        data={"chat_id": _tg_chat(), "caption": caption, "parse_mode": "HTML"},
        files={"document": (filename, content, mime)},
    )


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

# Wayback Machine Save Page Now 2 (https://web.archive.org/save). Limits from the SPN2 API docs:
# 7 captures/min and 30k/day per account, 5 captures per URL per day, job status kept ~1 hour.
ARCHIVE_API = "https://web.archive.org/save"
ARCHIVE_PER_RUN = 3          # submissions per run, ARCHIVE_SPACING apart: stays under 7/min
ARCHIVE_SPACING = 10         # seconds between submissions
ARCHIVE_PER_URL_DAY = 4      # stay under SPN2's 5 captures per URL per day
ARCHIVE_MIN_GAP = 10 * 60    # never capture the same URL twice within this many seconds
ARCHIVE_MAX_ATTEMPTS = 6     # transient failures (429, busy) before a URL is given up
_ARCHIVE_RETRY = {"error:user-session-limit", "error:too-many-requests", "error:no-browsers-available",
                  "error:celery", "error:internal-server-error", "error:service-unavailable", "error:cannot-fetch",
                  "error:job-failed", "error:proxy-error", "error:browsing-timeout", "error:gateway-timeout",
                  "error:read-timeout", "error:soft-time-limit-exceeded", "error:bad-gateway"}
_archive: dict = {"queue": [], "history": {}, "jobs": []}  # replaced by state["archive"] in run()


def _archive_auth() -> dict:
    keys = os.environ.get("ARCHIVE_ORG_ACCESS_KEY", ""), os.environ.get("ARCHIVE_ORG_SECRET_KEY", "")
    return {"Accept": "application/json", "Authorization": f"LOW {keys[0]}:{keys[1]}"} if all(keys) else {}


def _wayback(ts_iso: str, url: str) -> str:
    """Link to the capture closest to ts_iso; it becomes ours once the Wayback Machine has processed it."""
    return f"https://web.archive.org/web/{datetime.fromisoformat(ts_iso):%Y%m%d%H%M%S}/{url}"


def archive_link(url: str) -> str:
    """Queue url for the Wayback Machine (sent by process_archive_queue at the end of the run) and return
    the link its capture will have. "" if archiving is off (no API keys) or the URL hit its daily limit."""
    if not _archive_auth():
        return ""
    for item in _archive["queue"]:
        if item["url"] == url:
            return _wayback(item["ts"], url)
    recent = [t for t in _archive["history"].get(url, []) if seconds_since(t) < 86400]
    if recent and seconds_since(recent[-1]) < ARCHIVE_MIN_GAP:
        return _wayback(recent[-1], url)
    if len(recent) >= ARCHIVE_PER_URL_DAY:
        log.warning("(Archive) %s already captured %d times today, skipping", url, len(recent))
        return ""
    ts = now_iso()
    _archive["queue"].append({"url": url, "ts": ts, "attempts": 0, "next": ts})
    return _wayback(ts, url)


def _archive_json(resp: requests.Response) -> dict:
    try:
        body = resp.json()
        return body if isinstance(body, dict) else {}
    except ValueError:
        return {}


def process_archive_queue(state: dict) -> None:
    """Check recent capture jobs, then submit up to ARCHIVE_PER_RUN queued URLs to Save Page Now,
    backing off on 429 / busy errors as archive.org asks bots to."""
    auth = _archive_auth()
    if not auth:
        return
    arc = state["archive"]
    for job in list(arc["jobs"])[:5]:
        if seconds_since(job["at"]) > 50 * 60:  # status is only kept for about an hour
            arc["jobs"].remove(job)
            continue
        try:
            body = _archive_json(SESSION.get(f"{ARCHIVE_API}/status/{job['id']}", headers=auth, timeout=15))
        except requests.RequestException as exc:
            log.warning("(Archive) Status check failed for %s: %s", job["url"], exc)
            continue
        if body.get("status") == "success":
            log.info("(Archive) Captured %s", _wayback(
                datetime.strptime(body["timestamp"], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc).isoformat(), job["url"])
                if body.get("timestamp") else job["url"])
            arc["jobs"].remove(job)
        elif body.get("status") == "error":
            log.warning("(Archive) Capture of %s failed: %s %s", job["url"], body.get("status_ext"), body.get("message"))
            arc["jobs"].remove(job)

    due = [q for q in arc["queue"] if seconds_since(q["next"]) >= 0][:ARCHIVE_PER_RUN]
    if not due:
        return
    try:
        slots = _archive_json(SESSION.get(f"{ARCHIVE_API}/status/user", params={"_t": int(time.time())},
                                          headers=auth, timeout=15))
    except requests.RequestException as exc:
        log.warning("(Archive) Could not check capture slots: %s", exc)
        return
    if slots.get("available") == 0:
        log.info("(Archive) No free capture slots, %d URL(s) wait for the next run", len(arc["queue"]))
        return
    for n, item in enumerate(due):
        if n:
            time.sleep(ARCHIVE_SPACING)
        try:
            resp = SESSION.post(ARCHIVE_API, headers=auth, timeout=30, data={
                "url": item["url"], "skip_first_archive": "1",
                "if_not_archived_within": f"{ARCHIVE_MIN_GAP}"})  # seconds; SPN2's default would be 1 hour
            body, code = _archive_json(resp), resp.status_code
        except requests.RequestException as exc:
            body, code = {"status_ext": "error:read-timeout", "message": str(exc)}, 0
        if body.get("job_id"):
            log.info("(Archive) Submitted %s (job %s)", item["url"], body["job_id"])
            arc["queue"].remove(item)
            arc["history"].setdefault(item["url"], []).append(now_iso())
            arc["jobs"].append({"id": body["job_id"], "url": item["url"], "at": now_iso()})
            continue
        ext = body.get("status_ext", "")
        if code == 429 or code >= 500 or code == 0 or ext in _ARCHIVE_RETRY:
            item["attempts"] += 1
            if item["attempts"] >= ARCHIVE_MAX_ATTEMPTS:
                log.warning("(Archive) Giving up on %s after %d attempts: %s", item["url"], item["attempts"], ext or code)
                arc["queue"].remove(item)
                continue
            retry = resp.headers.get("Retry-After", "") if code else ""
            wait = int(retry) if retry.isdigit() else 60 * 2 ** item["attempts"]
            item["next"] = (datetime.now(timezone.utc) + timedelta(seconds=wait)).isoformat(timespec="seconds")
            log.warning("(Archive) %s not accepted (%s), retrying in %ds", item["url"], ext or f"HTTP {code}", wait)
            if code == 429:
                break  # rate limited: stop for this run
            continue
        log.warning("(Archive) %s rejected: HTTP %d %s %s", item["url"], code, ext, body.get("message", resp.text[:200]))
        arc["queue"].remove(item)
    for url in list(arc["history"]):
        arc["history"][url] = [t for t in arc["history"][url] if seconds_since(t) < 86400]
        if not arc["history"][url]:
            del arc["history"][url]


def _archive_line(url: str) -> str:
    link = archive_link(url)
    return f'\n🗄 <a href="{link}">Wayback Machine copy</a>' if link else ""


def notify_new(url: str, title: str, source: str) -> None:
    log.info("NEW [%s]: %s", source, url)
    send_message(f'🆕 <b>[{source}] New article:</b> <a href="{url}">{title}</a>{_archive_line(url)}')


# ---------------------------------------------------------------------------
# Edit report: a standalone HTML file rebuilt from the Markdown-like snapshots
# ---------------------------------------------------------------------------

# Images are one token; a link is "[" … text tokens … "](url)" so its text diffs word by word
_TOKEN = re.compile(r"!\[[^\]]*\]\([^)\s]*\)|\]\([^)\s]*\)|\*\*|__|==|~~|\*|`|\s+|[^\W_]+|\S")
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)\s]*)\)")
_LINK_END = re.compile(r"\]\(([^)\s]*)\)")
_MARK = {"**": "b", "__": "u", "==": "mark", "~~": "s", "*": "i", "`": "code"}


def _kind(line: str) -> tuple[str, str]:
    """Block type of a snapshot line and its content without the prefix (and without a heading's {#id})."""
    if m := re.fullmatch(r"(#{1,6}) (.*?)(?: \{#[^}\s]+\})?", line):
        return f"h{len(m[1])}", m[2]
    if m := re.fullmatch(r"\{#([^}\s]+)\}", line):
        return "anchor", m[1]
    if line.startswith("- "):
        return "li", line[2:]
    if line.startswith("| ") and line.endswith(" |"):
        return "tr", line[2:-2]
    if line == "---":
        return "hr", ""
    return "p", line


def _anchor(line: str) -> str:
    """The id a snapshot line carries ("## Heading {#id}" or "{#id}"), else ""."""
    m = re.search(r"\{#([^}\s]+)\}$", line)
    return m[1] if m else ""


def _href(href: str, base: str, view: str) -> str:
    """Absolute link target; a link to an anchor on the article itself jumps within the report instead
    (to the Previous version tab from there, otherwise to the Full article tab)."""
    target = urljoin(base, href)
    page, frag = urldefrag(target)
    if frag and page == urldefrag(base)[0]:
        return f'#{"p" if view == "p" else "f"}-{frag}'
    return target


def _render_tokens(toks: list[tuple[str, str]], side: str, base: str, view: str = "c") -> str:
    """Render (token, status) pairs as HTML. status is '' (unchanged), 'del' or 'ins'.
    side 'old' skips inserted tokens, 'new' skips deleted ones, 'both' shows both inline.
    Markers (**, ~~, …) switch formatting on and off; a marker that was itself added or removed
    flags the text it covers as a formatting change. Same for a link whose target changed."""
    vis = [(t, st) for t, st in toks if not (side == "old" and st == "ins" or side == "new" and st == "del")]
    out, active, link = [], {}, None  # active: tag -> formatting changed?; link: (href, changed)
    for i, (tok, st) in enumerate(vis):
        if tok in _MARK:
            # ponytail: a literal "*" or "`" in article text toggles formatting; closed at line end
            tag = _MARK[tok] if not (side == "both" and st == "del") else "x" + _MARK[tok]
            if tag in active:
                del active[tag]
            else:
                active[tag] = bool(st)
            continue
        if tok == "[" and link is None:
            close = next((j for j in range(i + 1, len(vis)) if _LINK_END.fullmatch(vis[j][0])), None)
            if close is not None:
                ends = [vis[close]]  # 'both' may hold the old and the new target next to each other
                while close + len(ends) < len(vis) and _LINK_END.fullmatch(vis[close + len(ends)][0]):
                    ends.append(vis[close + len(ends)])
                link = (_LINK_END.fullmatch(ends[-1][0])[1], bool(st) or any(s for _, s in ends))
                continue
        if link and _LINK_END.fullmatch(tok):
            if i + 1 == len(vis) or not _LINK_END.fullmatch(vis[i + 1][0]):
                link = None
            continue
        if m := _IMAGE.fullmatch(tok):
            html = f'<img src="{escape(urljoin(base, m[2]))}" alt="{escape(m[1])}" loading="lazy">'
        else:
            html = escape(tok, quote=False)
        for tag in active:
            if not tag.startswith("x"):
                html = f"<{tag}>{html}</{tag}>"
        if link:
            html = f'<a href="{escape(_href(link[0], base, view))}">{html}</a>'
        cls = st or ("fmt" if any(active.values()) or (link and link[1]) else "")
        if cls and out and out[-1].startswith(f'<span class="{cls}">'):
            out[-1] = out[-1][:-len("</span>")] + html + "</span>"  # one highlight per changed run
        else:
            out.append(f'<span class="{cls}">{html}</span>' if cls else html)
    return "".join(out)


def _cells(toks: list[tuple[str, str]], side: str, base: str, view: str) -> list[tuple[str, str]]:
    """Split a table row's tokens at its | separators and render each cell.
    Returns (html, cont): cont is "↑" / "←" for a position covered by a merged cell, else ""."""
    if side == "both":
        toks = [t for t in toks if t != ("|", "del")]  # a removed separator: its text joins the neighbour cell
    toks = [t for t in toks if not (side == "old" and t[1] == "ins" or side == "new" and t[1] == "del")]
    cells, cur = [], []
    for t in toks:
        if t[0] == "|":
            cells.append(cur)
            cur = []
        else:
            cur.append(t)
    out = []
    for c in cells + [cur]:
        words = [i for i, t in enumerate(c) if not t[0].isspace()]
        cont = c[words[0]][0] if words and c[words[0]][0] in ("↑", "←") else ""
        out.append((_render_tokens(c[words[0] + 1:] if cont else c, side, base, view).strip(), cont))
    return out


def _block(kind: str, toks: list[tuple[str, str]], side: str, base: str, view: str, anchor: str):
    """HTML for one block; for a table row, its list of cells (see _cells). view is the report tab:
    'c' changes, 'f' full article, 'p' previous version; the last two carry the article's anchors."""
    aid = f' id="{escape(view)}-{escape(anchor)}"' if anchor and view != "c" else ""
    if kind == "tr":
        return _cells(toks, side, base, view)
    if kind == "hr":
        return "<hr>"
    if kind == "anchor":
        return f"<span{aid}></span>"
    return f"<{kind}{aid}>{_render_tokens(toks, side, base, view)}</{kind}>"


def _line_html(old: str | None, new: str | None, side: str, base: str, view: str = "c"):
    """One snapshot line as an HTML block (cells for a table row). Given both versions, changed words are marked."""
    if old is None or new is None:
        line = new if old is None else old
        kind, body = _kind(line)
        toks = [] if kind == "anchor" else [(t, "") for t in _TOKEN.findall(body)]
        return _block(kind, toks, side, base, view, _anchor(line))
    (ka, a), (kb, b) = _kind(old), _kind(new)
    ta, tb = _TOKEN.findall(a), _TOKEN.findall(b)
    toks = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ta, tb, autojunk=False).get_opcodes():
        if op == "equal":
            toks += [(t, "") for t in ta[i1:i2]]
        else:
            toks += [(t, "del") for t in ta[i1:i2]] + [(t, "ins") for t in tb[j1:j2]]
    html = _block(ka if side == "old" else kb, toks, side, base, view, _anchor(old if side == "old" else new))
    if ka == kb or isinstance(html, list):
        return html
    return f'<div class="fmt">{html}</div>'  # block type changed, e.g. text -> heading


def _table(rows: list[tuple[list, str, str]], merge: bool) -> str:
    """rows: (cells, css class). The first row is the header. merge=True rebuilds merged cells
    (rowspan/colspan); merge=False shows every position, the covered ones greyed out."""
    out = []
    for r, (cells, cls, aid) in enumerate(rows):
        tag, tds = ("th" if r == 0 else "td"), []
        for c, (html, cont) in enumerate(cells):
            attrs = ""
            if merge:
                if cont:
                    continue
                rs = 1
                while r + rs < len(rows) and c < len(rows[r + rs][0]) and rows[r + rs][0][c][1] == "↑":
                    rs += 1
                cs = 1
                while c + cs < len(cells) and cells[c + cs][1] == "←":
                    cs += 1
                attrs = (f' rowspan="{rs}"' if rs > 1 else "") + (f' colspan="{cs}"' if cs > 1 else "")
            elif cont:  # repeated part of a merged cell: greyed out, a few lines are enough for context
                attrs, html = ' class="cont"', f'<div class="clip">{html}</div>'
            tds.append(f"<{tag}{attrs}>{html}</{tag}>")
        attrs = (f' class="{cls}"' if cls else "") + (f' id="{aid}"' if aid else "")
        out.append(f"<tr{attrs}>" + "".join(tds) + "</tr>")
    return f'<div class="scroll"><table>{"".join(out)}</table></div>'


def _group(items: list[tuple[str, object, str]], merge: bool = True) -> str:
    """Join (kind, html, css class) blocks, wrapping runs of table rows / list items in their
    table / list. The first row of each table is shown as its header."""
    items = [(*it, "")[:4] for it in items]
    out, i = [], 0
    while i < len(items):
        kind, html, cls, aid = items[i]
        if kind not in ("tr", "li"):
            attrs = (f' class="{cls}"' if cls else "") + (f' id="{aid}"' if aid else "")
            out.append(f"<div{attrs}>{html}</div>" if attrs else html)
            i += 1
            continue
        j = i
        while j < len(items) and items[j][0] == kind:
            j += 1
        if kind == "tr":
            out.append(_table([(h, c, a) for _, h, c, a in items[i:j]], merge))
        else:
            lis = (h.replace("<li", "<li" + (f' class="{c}"' if c else "") + (f' id="{a}"' if a else ""), 1)
                   for _, h, c, a in items[i:j])
            out.append(f'<ul>{"".join(lis)}</ul>')
        i = j
    return "\n".join(out)


def _table_header(lines: list[str], i: int) -> str | None:
    """The first row of the table that snapshot line i belongs to (None if i is that row)."""
    k = i
    while k > 0 and _kind(lines[k - 1])[0] == "tr":
        k -= 1
    return lines[k] if k < i else None


_REPORT_CSS = """
:root{--bg:#f5f6f8;--card:#fff;--fg:#1f2328;--mute:#656d76;--line:#d0d7de;--ins:#ccf3d6;--insfg:#0a5d24;
--del:#ffd8d6;--delfg:#8e1519;--fmt:#fff0b3;--acc:#0969da}
@media(prefers-color-scheme:dark){:root{--bg:#0d1117;--card:#161b22;--fg:#e6edf3;--mute:#8d96a0;--line:#30363d;
--ins:#1d4428;--insfg:#aff5b4;--del:#4c1d1d;--delfg:#ffc1bd;--fmt:#4a3c0d;--acc:#4493f8}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:980px;margin:auto;padding:16px}a{color:var(--acc)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin:12px 0}
h1.t{font-size:1.3em;margin:.2em 0}.meta{color:var(--mute);font-size:.9em}
.stats span{display:inline-block;margin:6px 6px 0 0;padding:2px 10px;border-radius:99px;font-size:.85em;font-weight:600}
.s-chg{background:var(--fmt)}.s-add{background:var(--ins);color:var(--insfg)}.s-rem{background:var(--del);color:var(--delfg)}
.legend{font-size:.85em;color:var(--mute)}.legend span{padding:0 4px;border-radius:3px;margin-right:8px}
.ins{background:var(--ins);color:var(--insfg);text-decoration:none;border-radius:2px}
.del{background:var(--del);color:var(--delfg);text-decoration:line-through;border-radius:2px}
.fmt{background:var(--fmt);border-radius:2px;box-shadow:0 0 0 1px #d4a72c55}
.tabs{display:flex;gap:6px;margin-top:14px;flex-wrap:wrap}
.tabs a{padding:7px 14px;border:1px solid var(--line);border-radius:8px;background:var(--card);font-weight:600;font-size:.95em;color:var(--fg);text-decoration:none}
.tabs a.l1,.wrap:has(#article:target,#article :target) .tabs a.l2,.wrap:has(#previous:target,#previous :target) .tabs a.l3{background:var(--acc);color:#fff;border-color:var(--acc)}
.wrap:has(#article:target,#article :target,#previous:target,#previous :target) .tabs a.l1{background:var(--card);color:var(--fg);border-color:var(--line)}
.view{display:none}.v1{display:block}.view:target{display:block}.view:has(:target){display:block}
.wrap:has(#article:target,#article :target,#previous:target,#previous :target) .v1{display:none}
.doc :target{scroll-margin-top:16px;outline:2px solid var(--acc);outline-offset:3px;border-radius:4px}
.hunk .jump{float:right;font-size:.85em;font-weight:600;padding:8px 14px 0}
.hunk{background:var(--card);border:1px solid var(--line);border-radius:10px;margin:12px 0;overflow:hidden}
.hunk .ctx{padding:8px 14px;color:var(--mute);font-size:.9em;border-bottom:1px dashed var(--line)}
.pair{display:grid;grid-template-columns:1fr 1fr}.pair.one{grid-template-columns:1fr}
.side{padding:10px 14px;min-width:0}.side+.side{border-left:1px solid var(--line)}
.side .lbl{font-size:.75em;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--mute);margin-bottom:4px}
.side.old .lbl{color:var(--delfg)}.side.new .lbl{color:var(--insfg)}
.side.removed{background:color-mix(in srgb,var(--del) 35%,transparent)}.side.added{background:color-mix(in srgb,var(--ins) 35%,transparent)}
@media(max-width:720px){.pair{grid-template-columns:1fr}.side+.side{border-left:0;border-top:1px solid var(--line)}}
.side p,.side h1,.side h2,.side h3,.side h4,.side h5,.side h6,.side ul{margin:.2em 0}
.doc{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:8px 18px}
.doc .c-chg,.doc tr.c-chg td{box-shadow:inset 4px 0 0 #d4a72c}.doc .c-add,.doc tr.c-add td{box-shadow:inset 4px 0 0 #2da44e;background:color-mix(in srgb,var(--ins) 30%,transparent)}
.doc .c-rem,.doc tr.c-rem td{box-shadow:inset 4px 0 0 #cf222e;background:color-mix(in srgb,var(--del) 30%,transparent);text-decoration:line-through;opacity:.8}
.doc>div.c-chg,.doc>div.c-add,.doc>div.c-rem{padding-left:10px;margin-left:-10px}
.scroll{overflow-x:auto}table{border-collapse:collapse;margin:.4em 0;font-size:.92em}
th,td{min-width:7em;border:1px solid var(--line);padding:4px 8px;text-align:left;vertical-align:top}th{background:color-mix(in srgb,var(--line) 40%,transparent)}
img{max-width:100%;height:auto;border-radius:6px}td.cont,th.cont{color:var(--mute);font-style:italic}
.clip{max-height:5em;overflow:hidden;-webkit-mask-image:linear-gradient(#000 55%,transparent);mask-image:linear-gradient(#000 55%,transparent)}
.hunk .sec{padding:8px 14px 0;font-weight:700;font-size:.9em}mark{background:#ffe066;color:#000}code{font-size:.9em}
"""


def build_edit_report(url: str, title: str, source: str, old_text: str, new_text: str) -> tuple[str, dict, list[str]]:
    """Standalone HTML page showing what changed between two snapshots, with formatting.
    Returns (html, counts, section names). Pure HTML/CSS: tabs switch via link targets (:target / :has),
    so it also works in viewers without JS; without :has support the Changes tab simply stays visible."""
    a, b = old_text.splitlines(), new_text.splitlines()
    ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    counts = {"changed": 0, "added": 0, "removed": 0}
    hunks, full = [], []

    jumps = 0

    def ctx_html(lines, idx):
        return f'<div class="ctx">{_group([(_kind(lines[idx])[0], _line_html(lines[idx], None, "new", url), "")])}</div>'

    def side(cls, lbl, lines, idx, html):
        header = _table_header(lines, idx) if _kind(lines[idx])[0] == "tr" else None
        items = ([("tr", _line_html(header, None, "new", url), "")] if header else []) + [(_kind(lines[idx])[0], html, "")]
        return f'<div class="side {cls}"><div class="lbl">{lbl}</div>{_group(items, merge=False)}</div>'

    def section(lines, idx):
        """Text of the last heading at or before line idx."""
        for k in range(min(idx, len(lines) - 1), -1, -1):
            if _kind(lines[k])[0].startswith("h"):
                return k, _plain(_kind(lines[k])[1])
        return None, ""

    sections = []
    for n, (op, i1, i2, j1, j2) in enumerate(ops):
        if op == "equal":
            full += [(_kind(l)[0], _line_html(l, None, "new", url, "f"), "") for l in b[j1:j2]]
            continue
        jumps += 1
        first_full = len(full)  # the hunk's first block in the full article gets the jump target
        sec_line, sec = section(b, j1) if j1 < len(b) else section(a, i1)
        if sec and sec not in sections:
            sections.append(sec)
        prev = ops[n - 1] if n else None
        show_ctx = prev and prev[0] == "equal" and _kind(b[j1 - 1])[0] != "tr" and sec_line != j1 - 1
        ctx = (f'<a class="jump" href="#f-chg-{jumps}">Show in article ↓</a>'
               + (f'<div class="sec">§ {escape(sec, quote=False)}</div>' if sec else "<div class=\"sec\">&nbsp;</div>")) + (ctx_html(b, j1 - 1) if show_ctx else "")
        pairs = min(i2 - i1, j2 - j1)
        parts = []
        for k in range(pairs):
            o, nw = a[i1 + k], b[j1 + k]
            counts["changed"] += 1
            parts.append('<div class="pair">' + side("old", "Before", a, i1 + k, _line_html(o, nw, "old", url))
                         + side("new", "After", b, j1 + k, _line_html(o, nw, "new", url)) + "</div>")
            full.append((_kind(nw)[0], _line_html(o, nw, "both", url, "f"), "c-chg"))
        for k in range(i1 + pairs, i2):
            counts["removed"] += 1
            parts.append('<div class="pair one">' + side("old removed", "Removed", a, k, _line_html(a[k], None, "old", url)) + "</div>")
            full.append((_kind(a[k])[0], _line_html(a[k], None, "old", url, "f"), "c-rem"))
        for k in range(j1 + pairs, j2):
            counts["added"] += 1
            parts.append('<div class="pair one">' + side("new added", "Added", b, k, _line_html(b[k], None, "new", url)) + "</div>")
            full.append((_kind(b[k])[0], _line_html(b[k], None, "new", url, "f"), "c-add"))
        if first_full < len(full):
            full[first_full] = (*full[first_full][:3], f"f-chg-{jumps}")
        hunks.append(f'<div class="hunk">{ctx}{"".join(parts)}</div>')

    stats = "".join(f'<span class="s-{c}">{n} {label}</span>' for c, n, label in (
        ("chg", counts["changed"], "changed"), ("add", counts["added"], "added"), ("rem", counts["removed"], "removed")) if n)
    old_doc = _group([(_kind(l)[0], _line_html(l, None, "old", url, "p"), "") for l in a])
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Changed: {escape(title)}</title><style>{_REPORT_CSS}</style></head><body><div class="wrap">
<div class="card"><div class="meta">{escape(source)} · detected {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC</div>
<h1 class="t"><a href="{escape(url)}">{escape(title)}</a></h1><div class="stats">{stats}</div>
{f'<div class="meta" style="margin-top:6px">In: {escape(", ".join(sections))}</div>' if sections else ""}
<div class="legend" style="margin-top:8px"><span class="del">removed text</span><span class="ins">added text</span><span class="fmt">formatting changed</span></div></div>
<div class="tabs"><a href="#changes" class="l1">Changes</a><a href="#article" class="l2">Full article</a><a href="#previous" class="l3">Previous version</a></div>
<div class="view v1" id="changes">{"".join(hunks) or '<div class="card">No visible changes.</div>'}</div>
<div class="view v2" id="article"><div class="doc">{_group(full)}</div></div>
<div class="view v3" id="previous"><div class="doc">{old_doc}</div></div>
</div></body></html>"""
    return page, counts, sections


def _plain(md: str) -> str:
    """Snapshot text without links targets and formatting markers, e.g. for a heading."""
    return re.sub(r"\*\*|__|==|~~|[*`\[]", "", re.sub(r"\]\([^)\s]*\)", "", md)).strip()


def _embed_images(page: str, budget: int = 15_000_000) -> str:
    """Inline <img> sources as data: URIs, since phone file viewers don't load remote images.
    Google-hosted images are fetched at 1000px wide. Images that fail or exceed the budget stay remote."""
    done: dict[str, str] = {}
    left = budget

    def inline(m):
        nonlocal left
        src = m[1]
        if src not in done:
            done[src] = src
            url = unescape(src)
            if "googleusercontent.com/" in url:
                url = re.sub(r"=[\w-]*$", "", url) + "=w1000"
            try:
                r = SESSION.get(url, timeout=15)
                ctype = r.headers.get("Content-Type", "").split(";")[0]
                if r.ok and ctype.startswith("image/") and len(r.content) <= left:
                    left -= len(r.content)
                    done[src] = f"data:{ctype};base64,{base64.b64encode(r.content).decode()}"
            except requests.RequestException as exc:
                log.warning("Could not embed image %s: %s", url, exc)
        return f'<img src="{done[src]}"'

    return re.sub(r'<img src="([^"]+)"', inline, page)


def notify_edited(url: str, title: str, old_text: str, new_text: str, source: str, key: str,
                  old_title: str = "") -> None:
    """Send the edit as a standalone HTML report: changed blocks before/after with their formatting,
    the full article with changes highlighted, and the previous version."""
    log.info("EDITED [%s]: %s (%d -> %d chars)", source, url, len(old_text), len(new_text))
    header = f'✏️ <b>[{source}] Article updated:</b> <a href="{url}">{escape(title, quote=False)}</a>'
    if old_title and old_title != title:
        header += f"\n<b>Title:</b> <s>{escape(old_title, quote=False)}</s> → {escape(title, quote=False)}"
    header += _archive_line(url)
    page, counts, sections = build_edit_report(url, title, source, old_text, new_text)
    if not any(counts.values()):
        send_message(header)
        return
    summary = " · ".join(f"{n} {k}" for k, n in counts.items() if n)
    if sections:
        shown = ", ".join(sections[:4]) + (f" +{len(sections) - 4} more" if len(sections) > 4 else "")
        summary += f"\nIn: {escape(shown, quote=False)}"
    page = _embed_images(page)
    name = f'{re.sub(r"[^a-z0-9-]", "-", key.lstrip("/").lower())}-{datetime.now(timezone.utc):%Y%m%d-%H%M}.html'
    send_document(f"{header}\n{summary}", name, page.encode("utf-8"), "text/html")


def notify_deleted(url: str, title: str, source: str) -> None:
    log.info("DELETED [%s]: %s", source, url)
    send_message(f'🗑️ <b>[{source}] Article removed:</b> <a href="{url}">{title}</a>')


# ---------------------------------------------------------------------------
# Zendesk support center
# ---------------------------------------------------------------------------

def fetch_zendesk_articles() -> list[dict]:
    """Fetch all articles from the Zendesk Help Center API, following cursor pagination."""
    articles = []
    url = ZENDESK_API_URL
    page = 1
    log.info("(Support Center) Fetching articles...")
    while url:
        resp = fetch(url)
        if not resp or resp.status_code != 200:
            raise RuntimeError(f"Failed to fetch Zendesk articles (page {page}): {url}")
        data = resp.json()
        batch = data.get("articles", [])
        articles.extend(batch)
        log.info("(Support Center) Page %d: %d articles fetched (%d total so far)", page, len(batch), len(articles))
        meta = data.get("meta", {})
        if meta.get("has_more") and meta.get("after_cursor"):
            url = f"{ZENDESK_API_URL}&page[after]={meta['after_cursor']}"
            page += 1
        else:
            url = None
    log.info("(Support Center) Fetching complete: %d articles across %d page(s)", len(articles), page)
    return articles


def extract_support_content(body_html: str) -> tuple[str, str]:
    """Render a Zendesk article body as a snapshot. Returns (content_hash, content_text)."""
    content_text = html_to_md(BeautifulSoup(body_html or "", "lxml"))
    content_hash = hashlib.sha256(content_text.encode()).hexdigest()
    return content_hash, content_text


def check_support_articles(state: dict, baseline_mode: bool = False) -> None:
    """Fetch all Zendesk articles, compare to state, and notify on changes."""
    if "support_articles" not in state:
        state["support_articles"] = {}

    try:
        articles = fetch_zendesk_articles()
    except RateLimitError as exc:
        log.error("Skipping support center check: %s", exc)
        send_message("⚠️ <b>[Support Center]</b> Rate limited by support.ingress.com. Support check skipped this run.")
        return
    except RuntimeError as exc:
        log.error("Skipping support center check: %s", exc)
        return

    current_ids = {str(a["id"]) for a in articles}
    known_ids = set(state["support_articles"].keys())
    now = now_iso()
    counts = {"new": 0, "edited": 0, "removed": 0, "unchanged": 0}

    # Deletions: article IDs no longer returned by the API
    removed_ids = known_ids - current_ids
    if removed_ids:
        log.info("(Support Center) %d article(s) no longer in API, marking as removed", len(removed_ids))
    for article_id in list(removed_ids):
        stored = state["support_articles"][article_id]
        notify_deleted(stored["html_url"], stored["title"], "Support Center")
        del state["support_articles"][article_id]
        counts["removed"] += 1

    # New and edited articles
    log.info("(Support Center) Checking %d articles for changes...", len(articles))
    for article in articles:
        article_id = str(article["id"])
        title = article.get("title") or article.get("name", "")
        html_url = article["html_url"]
        content_hash, content_text = extract_support_content(article.get("body", ""))

        stored = state["support_articles"].get(article_id)
        if stored is not None and stored.get("format") != CONTENT_FORMAT:
            stored.update({"title": title, "html_url": html_url, "content_hash": content_hash,
                           "content_text": content_text, "format": CONTENT_FORMAT})
            log.info("(Support Center) Snapshot upgraded to %s: %s", CONTENT_FORMAT, article_id)
            counts["unchanged"] += 1
            continue
        if stored is None:
            state["support_articles"][article_id] = {
                "title": title,
                "html_url": html_url,
                "content_hash": content_hash,
                "content_text": content_text,
                "format": CONTENT_FORMAT,
                "first_seen": now,
                "last_changed": now,
            }
            if not baseline_mode:
                notify_new(html_url, title, "Support Center")
            counts["new"] += 1
        elif stored["content_hash"] != content_hash:
            old_text = stored.get("content_text", "")
            state["support_articles"][article_id].update({
                "title": title,
                "html_url": html_url,
                "content_hash": content_hash,
                "content_text": content_text,
                "last_changed": now,
            })
            notify_edited(html_url, title, old_text, content_text, "Support Center", f"support-{article_id}",
                          old_title=stored.get("title", ""))
            counts["edited"] += 1
        else:
            log.debug("(Support Center) No change: %s", article_id)
            counts["unchanged"] += 1

    if counts["new"] == 0 and counts["edited"] == 0 and counts["removed"] == 0:
        log.info("(Support Center) No changes found (%d checked)", counts["unchanged"])
    else:
        log.info("(Support Center) Done: %d new, %d edited, %d removed, %d unchanged",
                 counts["new"], counts["edited"], counts["removed"], counts["unchanged"])


# ---------------------------------------------------------------------------
# App Store monitor
# ---------------------------------------------------------------------------

def notify_app_update(version: str, release_date: str, notes: str, store_url: str,
                      old_notes: str = "", notes_revised: bool = False, server_line: str = "") -> None:
    formatted_date = release_date[:10]  # YYYY-MM-DD from ISO timestamp
    store_link = f'<a href="{store_url}">View on App Store</a>'

    if notes_revised:
        header = f'📱 <b>[Ingress iOS]</b> Release notes revised for <b>v{version}</b> ({formatted_date}) — {store_link}\n\n'
        body = (notes or "No release notes provided.")
        body += f"\n\n\n<b>Previous notes:</b>\n{old_notes}" if old_notes else ""
    else:
        header = f'📱 <b>[Ingress iOS]</b> New update available: <b>v{version}</b> ({formatted_date}) — {store_link}{server_line}\n\n'
        body = (notes or "No release notes provided.")

    full_text = header + body

    if len(full_text) <= 4096:
        send_message(full_text)
    else:
        caption = header.strip()
        send_document(caption, f"changelog-v{version}.txt", body.encode("utf-8"))


def _version_key(v: str) -> tuple:
    return tuple(int(p) if p.isdigit() else 0 for p in v.split("."))


def check_app_store(state: dict, baseline_mode: bool = False) -> None:
    """Fetch the latest Ingress iOS version from the iTunes Lookup API and notify on updates."""
    if "app_store" not in state:
        state["app_store"] = {}

    log.info("(App Store) Fetching latest Ingress iOS version...")
    try:
        # Apple's CDN caches each exact URL for 24h, and different edges hold different
        # snapshots. A unique param forces a fresh origin response every time.
        resp = fetch(f"{ITUNES_LOOKUP_URL}&_={int(time.time())}")
    except RateLimitError as exc:
        log.error("(App Store) Rate limited, skipping: %s", exc)
        return
    if not resp or resp.status_code != 200:
        log.warning("(App Store) Failed to fetch iTunes data (HTTP %s)", resp.status_code if resp is not None else "none")
        return

    try:
        result = resp.json().get("results", [{}])[0]
        version = result["version"]
        notes = result.get("releaseNotes", "")
        release_date = result.get("currentVersionReleaseDate", "")
        store_url = result.get("trackViewUrl", "https://apps.apple.com/app/id576505181")
    except (KeyError, IndexError, ValueError) as exc:
        log.warning("(App Store) Could not parse iTunes response: %s", exc)
        return

    notes_hash = hashlib.sha256(notes.encode()).hexdigest()
    now = now_iso()
    stored = state["app_store"].get("ingress_ios")

    if stored is None:
        state["app_store"]["ingress_ios"] = {
            "version": version,
            "release_notes_hash": notes_hash,
            "release_notes": notes,
            "release_date": release_date,
            "first_seen": now,
            "last_changed": now,
        }
        log.info("(App Store) Baseline saved: Ingress iOS v%s", version)
    elif _version_key(version) < _version_key(stored["version"]):
        log.warning("(App Store) Ignoring stale response v%s (have v%s)", version, stored["version"])
    elif stored["version"] != version:
        log.info("(App Store) New version detected: v%s -> v%s", stored["version"], version)
        state["app_store"]["ingress_ios"].update({
            "version": version,
            "release_notes_hash": notes_hash,
            "release_notes": notes,
            "release_date": release_date,
            "last_changed": now,
        })
        notify_app_update(version, release_date, notes, store_url, server_line=server_status_line(version))
        _history([{"time": now, "platform": "iOS", "version": version, "event": "app_store_released",
                   "published": release_date}])
    elif stored["release_notes_hash"] != notes_hash:
        log.info("(App Store) Release notes revised for v%s", version)
        state["app_store"]["ingress_ios"].update({
            "release_notes_hash": notes_hash,
            "release_notes": notes,
            "last_changed": now,
        })
        notify_app_update(version, release_date, notes, store_url,
                          old_notes=stored.get("release_notes", ""), notes_revised=True)
    else:
        log.info("(App Store) No change: Ingress iOS v%s", version)


# ---------------------------------------------------------------------------
# Ingress servers: which app versions they accept (see docs/client-upgrade-spec.md)
# ---------------------------------------------------------------------------

CLIENT_UPGRADE_URL = "https://prod-ingress.ingress.com/plfe//client_upgrade"
UPGRADE_OS = {1: "Android", 2: "iOS"}


def client_upgrade(version: str, os_: int) -> bool | None:
    """Ask the servers about an app version: True = accepted, False = upgrade forced, None = error or an
    answer we don't know (logged). Request body is ClientUpgradeRequestProto {version=1, operating_system=2}."""
    v = version.encode()[:127]  # one-byte protobuf length
    try:
        r = SESSION.post(CLIENT_UPGRADE_URL, data=bytes([0x0A, len(v)]) + v + bytes([0x10, os_]), timeout=20,
                         headers={"Accept": "application/octet-stream", "Content-Type": "application/octet-stream"})
    except requests.RequestException as exc:
        log.warning("(Servers) Version check failed for %s on %s: %s", version, UPGRADE_OS[os_], exc)
        return None
    if r.status_code == 200 and r.content in (b"", b"\x08\x01"):
        return r.content == b""  # empty = needs_upgrade false; 08 01 = needs_upgrade true
    log.warning("(Servers) Unexpected answer for %s on %s: HTTP %d, body %s",
                version, UPGRADE_OS[os_], r.status_code, r.content[:64].hex() or "(empty)")
    return None


def _next_versions(v: str) -> list[str]:
    """Likely next release numbers. Releases end in .1 (3.17.1, 3.18.1, 3.19.1), so x.y.0 isn't tried;
    a platform may skip .1 (x.y.2 first); major releases are too rare to guess."""
    a, b, c = (list(_version_key(v)) + [0, 0, 0])[:3]
    return [f"{a}.{b}.{c + 1}", f"{a}.{b + 1}.1", f"{a}.{b + 1}.2"]  # .2: a platform may skip .1


def _prev_versions(v: str) -> list[str]:
    """Guesses for the release before v, used only while no earlier release is known."""
    a, b, c = (list(_version_key(v)) + [0, 0, 0])[:3]
    return ([f"{a}.{b}.{c - 1}"] if c > 1 else []) + ([f"{a}.{b - 1}.1"] if b else [])


def server_status_line(version: str) -> str:
    """One line for the App Store message: does the server already accept this version?"""
    res = {name: client_upgrade(version, os_) for os_, name in UPGRADE_OS.items()}
    if None in res.values():
        return ""
    yes = [n for n, ok in res.items() if ok]
    if len(yes) == len(res):
        return "\n🟢 Ingress servers already accept this version (Android and iOS)."
    if not yes:
        return "\n⏳ Ingress servers don't accept this version yet."
    return f"\n🟡 Ingress servers accept this version on {', '.join(yes)} only."


# app version timeline, one JSON object per line: {"time", "platform", "version", "event"}, for charts.
# Server events below ("baseline" marks the versions found on the first run); store events:
# "app_store_released", "play_rollout_started" and "play_released" (these also have "published")
HISTORY_FILE = Path(__file__).parent / "version_history.jsonl"


def _history(entries: list[dict]) -> None:
    if entries:
        with HISTORY_FILE.open("a", encoding="utf-8") as f:
            f.writelines(json.dumps(e) + "\n" for e in entries)


HISTORY_EVENTS = {"new": "accepted", "older": "accepted_older", "back": "rollback",
                  "dropped": "forced", "pulled": "pulled"}


def check_client_upgrade(state: dict) -> None:
    """Which app versions the Ingress servers accept, per platform. Notifies when a new version becomes
    accepted (a release is rolling out), when one is dropped (players on it must upgrade), when the newest
    one is dropped while older ones still work (pulled) and when an older one is accepted again (a forced
    upgrade was rolled back). Platforms are tracked separately: releases can differ (Android-only
    bugfixes, a version skipped on one platform). Every change is appended to HISTORY_FILE.
    Known releases per platform are the versions the servers ever accepted there. Checked, per platform:
    the accepted versions and every known release above the oldest of them (gaps, pulled versions),
    guesses for the next release from the newest known one, the known release just before the oldest
    accepted one (so a rollback is noticed) and the App Store version. All checked versions are asked on
    both platforms. Runs every minute (about 12-16 tiny requests)."""
    cu = state.setdefault("client_upgrade", {})
    app = state.get("app_store", {}).get("ingress_ios", {}).get("version", "")
    app = app if re.fullmatch(r"\d+\.\d+\.\d+", app) else ""  # an odd string could get an odd answer forever
    old = cu.get("accepted")
    names = list(UPGRADE_OS.values())
    key = _version_key
    releases = {n: set(cu.get("releases", {}).get(n, [])) | set((old or {}).get(n, [])) for n in names}
    pulled = {n: set(cu.get("pulled", {}).get(n, [])) for n in names}  # newest versions blocked again
    seed = {v for rs in releases.values() for v in rs} | ({app} if app else set())
    if not seed:
        return
    # the first run repeats until it finds nothing new, so versions already further ahead aren't reported later
    for _ in range(5 if old is None else 1):
        probe = set(seed if old is None else ()) | ({app} if app else set())
        for n in names:
            accepted = set((old or {}).get(n, [])) or releases[n] or seed  # a platform with nothing known yet borrows
            oldest = min(accepted, key=key)
            probe |= accepted | {r for r in releases[n] if key(r) >= key(oldest)}
            probe |= set(_next_versions(max(accepted | releases[n], key=key)))
            earlier = [r for r in releases[n] if key(r) < key(oldest)]
            probe |= {max(earlier, key=key)} if earlier else set(_prev_versions(oldest))
        probe = sorted(probe, key=key)
        log.info("(Servers) Checking which app versions are accepted: %s", ", ".join(probe))
        results = {}
        for os_, name in UPGRADE_OS.items():
            for v in probe:
                results[(v, name)] = client_upgrade(v, os_)
                if results[(v, name)] is None:
                    log.warning("(Servers) Skipping this run, no state change")
                    return
        now = {name: [v for v in probe if results[(v, name)]] for name in names}
        if old is not None or all(set(now[n]) <= releases[n] for n in names):
            break
        for n in names:
            releases[n] |= set(now[n])
    checked = now_iso()
    history = []  # this run's changes: time, platform, version, event
    if old is not None:
        # a flip is only reported if a second request a few seconds later agrees
        flips = [(v, name) for (v, name), ok in results.items() if ok != (v in old.get(name, []))]
        if flips:
            time.sleep(CONFIRM_DELAY)
        os_id = {name: os_ for os_, name in UPGRADE_OS.items()}
        for v, name in flips:
            if client_upgrade(v, os_id[name]) != results[(v, name)]:
                log.warning("(Servers) %s on %s flapped, not reporting this run", v, name)
                now[name] = sorted(set(now[name]) ^ {v}, key=key)  # keep the old state for it
        events = {}  # (kind, version) -> platforms
        for n in names:
            # newest version this platform really had: pulled ones don't count
            top = max((releases[n] - pulled[n]) | set(old.get(n, [])), key=key, default="0")
            for v in now[n]:
                if v not in old.get(n, []):
                    if key(v) >= key(top) or v in pulled[n]:
                        kind = "new"  # also a pulled version released again
                    else:  # older than this platform's newest version
                        kind = "back" if v in releases[n] else "older"
                    pulled[n].discard(v)
                    events.setdefault((kind, v), []).append(n)
            for v in old.get(n, []):
                if v not in now[n]:
                    # newer than everything still accepted: the new version was pulled again, nobody is forced
                    if now[n] and key(v) > max(map(key, now[n])):
                        pulled[n].add(v)  # still checked (known release); "new" if it comes back
                        events.setdefault(("pulled", v), []).append(n)
                    else:
                        events.setdefault(("dropped", v), []).append(n)

        def where(oses):
            return "Android and iOS" if len(oses) == len(names) else f"{oses[0]} only"

        text = {"new": "🟢 <b>v{v}</b> is now accepted ({w})",
                "older": "🟢 <b>v{v}</b> is now accepted ({w}), although a newer version already is",
                "back": "↩️ <b>v{v}</b> is accepted again ({w}): a forced upgrade was rolled back",
                "dropped": "⛔ <b>v{v}</b> is no longer accepted ({w}): players on it must upgrade",
                "pulled": "⚠️ <b>v{v}</b> is no longer accepted ({w}), while older versions still are: the new version was pulled"}
        order = {"back": 0, "pulled": 1, "dropped": 2, "new": 3, "older": 4}
        lines = []
        for (kind, v), oses in sorted(events.items(), key=lambda e: (order[e[0][0]], key(e[0][1]))):
            log.info("%s [Servers]: %s on %s", kind.upper(), v, ", ".join(oses))
            lines.append(text[kind].format(v=v, w=where(oses)))
            history += [{"time": checked, "platform": n, "version": v, "event": HISTORY_EVENTS[kind]} for n in oses]
        if lines:
            touched = sorted({n for oses in events.values() for n in oses}, key=names.index)
            platform = "" if len(touched) == len(names) else f" ({touched[0]} only)"
            kinds = {k for k, _ in events}
            title = ("Forced upgrade rolled back" if "back" in kinds else
                     "New version pulled" if "pulled" in kinds else "App versions changed")
            fmt = lambda vs: ", ".join("v" + v for v in vs) or "none of the checked versions"
            if all(now[n] == now[names[0]] for n in names):
                summary = f"Accepted now: {fmt(now[names[0]])} (Android and iOS)"
            else:
                summary = "Accepted now:\n" + "\n".join(f"• {n}: {fmt(now[n])}" for n in names)
            send_message(f"📲 <b>[Ingress Servers] {title}{platform}</b>\n" + "\n".join(lines) + f"\n\n{summary}")
    else:
        log.info("(Servers) Baseline saved: %s", "; ".join(f"{n} {', '.join(vs)}" for n, vs in now.items()))
        history += [{"time": checked, "platform": n, "version": v, "event": "baseline"} for n in names for v in now[n]]
    _history(history)
    for n in names:
        releases[n] |= set(now[n])
    cu.update({"accepted": now, "releases": {n: sorted(releases[n], key=key) for n in names},
               "pulled": {n: sorted(pulled[n], key=key) for n in names}, "probed": probe, "checked": checked})


# ---------------------------------------------------------------------------
# Google Play: public listing of the Android app
# ---------------------------------------------------------------------------

PLAY_URL = "https://play.google.com/store/apps/details?id=com.nianticproject.ingress&hl=en_US&gl=US"
PLAY_INTERVAL = 10 * 60  # seconds; the page is ~200 KB compressed
_PLAY_VERSION = re.compile(r'\[\[\["(\d+(?:\.\d+)+)"\]\]')
_PLAY_NOTES = re.compile(r'\[null,\[null,"((?:[^"\\]|\\.)*)"\]\],\[\["[A-Z][a-z]{2} \d')
_PLAY_UPDATED = re.compile(r'\[\["([A-Z][a-z]{2} \d{1,2}, \d{4})",\[(\d+),')


def _utc(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def check_play_store(state: dict) -> None:
    """The public Google Play listing (seen logged out) shows the version everyone gets, not one in a
    staged rollout, while "Updated on" moves as soon as a release is published. So: "Updated on" changes
    with the same version = a staged rollout probably started; a new version shown = the rollout finished.
    Rollout percentages are only visible to the developer. Checked every PLAY_INTERVAL; no official API, so
    the data is read from the page (a layout change is logged, never reported as an update)."""
    stored = state.get("play_store")
    if stored and seconds_since(stored.get("checked")) < PLAY_INTERVAL:
        return
    log.info("(Play Store) Fetching the Ingress listing...")
    try:
        resp = fetch(PLAY_URL)
    except RateLimitError as exc:
        log.error("(Play Store) Rate limited, skipping: %s", exc)
        return
    if not resp or resp.status_code != 200:
        log.warning("(Play Store) Failed to fetch the listing (HTTP %s)", resp.status_code if resp is not None else "none")
        return
    v, u = _PLAY_VERSION.search(resp.text), _PLAY_UPDATED.search(resp.text)
    if not v or not u:
        log.warning("(Play Store) Version or update date not found (page layout changed?), skipping")
        return
    n = _PLAY_NOTES.search(resp.text)
    version, updated = v.group(1), int(u.group(2))
    notes = escape(json.loads(f'"{n.group(1)}"'), quote=False).replace("&lt;br&gt;", "\n") if n else ""
    now = now_iso()
    android = state.get("client_upgrade", {}).get("accepted", {}).get("Android", [])
    newer = [x for x in android if _version_key(x) > _version_key(version)]  # servers ahead: a rollout is on
    if stored is None:
        state["play_store"] = {"version": version, "updated": updated, "notes": notes, "checked": now,
                               "rollout_started": updated if newer else None}
        log.info("(Play Store) Baseline saved: v%s, updated %s%s", version, _utc(updated),
                 f" (rollout of v{newer[-1]} under way)" if newer else "")
        return
    stored["checked"] = now
    link = f'<a href="{PLAY_URL}">View on Google Play</a>'
    if _version_key(version) < _version_key(stored["version"]) or updated < stored["updated"]:
        log.warning("(Play Store) Ignoring stale listing v%s (%s), have v%s (%s)",
                    version, _utc(updated), stored["version"], _utc(stored["updated"]))
    elif version != stored["version"]:
        log.info("NEW [Play Store]: v%s -> v%s", stored["version"], version)
        since = stored.get("rollout_started")
        days = (int(time.time()) - since) // 86400 if since else 0
        since_line = f"\nStaged rollout since {_utc(since)} ({days} day{'s' * (days != 1)})" if since else ""
        send_message(f"📱 <b>[Ingress Android]</b> <b>v{version}</b> is now available to everyone on Google Play "
                     f"(published {_utc(updated)}) — {link}{since_line}{server_status_line(version)}\n\n"
                     f"{notes or 'No release notes provided.'}"[:4096])
        _history([{"time": now, "platform": "Android", "version": version, "event": "play_released",
                   "published": _utc(updated)}])
        stored.update({"version": version, "updated": updated, "notes": notes, "rollout_started": None})
    elif updated != stored["updated"]:
        log.info("NEW [Play Store]: listing updated %s, still v%s", _utc(updated), version)
        hint = (f"\nVersions newer than v{version} the Ingress servers accept on Android: "
                + ", ".join("v" + x for x in newer)) if newer else ""
        send_message(f"📱 <b>[Ingress Android]</b> A Play Store update was published on <b>{_utc(updated)}</b>, "
                     f"but the public listing still shows <b>v{version}</b>: a staged rollout has probably started — "
                     f"{link}{hint}")
        _history([{"time": now, "platform": "Android", "version": newer[-1] if newer else None,
                   "event": "play_rollout_started", "published": _utc(updated)}])
        stored.update({"updated": updated, "rollout_started": stored.get("rollout_started") or updated})
    elif notes != stored["notes"]:
        log.info("(Play Store) Release notes revised for v%s", version)
        send_message(f"📱 <b>[Ingress Android]</b> Release notes revised for <b>v{version}</b> — {link}\n\n"
                     f"{notes or 'No release notes provided.'}\n\n\n<b>Previous notes:</b>\n{stored['notes']}"[:4096])
        stored["notes"] = notes
    else:
        log.info("(Play Store) No change: v%s, updated %s", version, _utc(updated))


# ---------------------------------------------------------------------------
# Betaspike admin version
# ---------------------------------------------------------------------------

def check_betaspike(state: dict) -> None:
    """Notify when the betaspike admin backend reports a new build (commit hash + build time)."""
    try:
        resp = fetch(BETASPIKE_VERSION_URL)
    except RateLimitError as exc:
        log.error("(Betaspike) Rate limited, skipping: %s", exc)
        return
    if not resp or resp.status_code != 200:
        log.warning("(Betaspike) Failed to fetch version (HTTP %s)", resp.status_code if resp is not None else "none")
        return
    lines = resp.text.split()
    if len(lines) < 2 or not re.fullmatch(r"[0-9a-f]{7,40}", lines[0]):
        log.warning("(Betaspike) Unexpected response: %r", resp.text[:200])
        return
    commit, built = lines[0], " ".join(lines[1:])  # e.g. "2026.12.14 11:02:12 PDT"

    stored = state.get("betaspike")
    if stored is None:
        state["betaspike"] = {"commit": commit, "built": built, "last_changed": now_iso()}
        log.info("(Betaspike) Baseline saved: %s (%s)", commit[:10], built)
        return
    if stored["commit"] == commit:
        log.info("(Betaspike) No change: %s (%s)", commit[:10], built)
        return
    # ponytail: compares the "YYYY.MM.DD HH:MM:SS" prefix as text and ignores the PDT/PST suffix,
    # so only a build within an hour of the DST switch could be misjudged
    if built[:19] < stored["built"][:19]:
        log.warning("(Betaspike) Ignoring older build %s (%s), have %s (%s)",
                    commit[:10], built, stored["commit"][:10], stored["built"])
        return
    log.info("NEW [Betaspike]: %s (%s) -> %s (%s)", stored["commit"][:10], stored["built"], commit[:10], built)
    send_message(f"🚀 <b>[Betaspike] New version deployed</b>\n"
                 f"<b>Commit:</b> <code>{stored['commit']}</code> → <code>{commit}</code>\n"
                 f"<b>Built:</b> {escape(stored['built'], quote=False)} → {escape(built, quote=False)}")
    state["betaspike"] = {"commit": commit, "built": built, "last_changed": now_iso()}


# ---------------------------------------------------------------------------
# Events calendar
# ---------------------------------------------------------------------------

def _text(el) -> str:
    return " ".join(el.get_text(" ").split()) if el else ""


def parse_events(page: bytes) -> dict[str, dict]:
    """Parse the events page into {event_id: fields}. The ID comes from the calendar icon's alt text,
    e.g. calendar_icon_event_2026MidAutumnPaid1_1234 -> event_2026MidAutumnPaid1_1234.
    Status (ACTIVE/UPCOMING) and duration are left out: they change with time, not with edits."""
    soup = BeautifulSoup(page, "lxml")
    events = {}
    for row in soup.select("div.row"):
        title = _text(row.select_one(".title-content-layout > div"))
        labels = {_text(l).rstrip(":"): l for l in row.select(".yellow-text.exo-bold-400")}
        value = lambda k: _text(labels[k].find_next_sibling("div")) if k in labels else ""
        cal = row.select_one("img.calendarIcon")
        logo = row.select_one("img.eventLogo")
        key = cal["alt"].removeprefix("calendar_icon_") if cal and cal.get("alt") else title
        events[key] = {
            "Title": title,
            "Tagline": _text(row.select_one(".teal-small-bold-text-text")),
            "Description": _text(row.select_one(".teal-small-text")),
            "Start": value("START"),
            "End": value("END"),
            "Location": value("LOCATION"),
            "Registration": " / ".join(_text(p) for p in row.select(".poc-link")),
            "Logo": logo.get("src", "") if logo else "",
        }
    return events


def _event_num(key: str) -> int | None:
    m = re.search(r"_(\d+)$", key)
    return int(m.group(1)) if m else None


def _event_ended(fields: dict) -> bool:
    try:
        end = datetime.fromisoformat(fields["End"].split()[0]).replace(tzinfo=timezone.utc)
    except (ValueError, IndexError):
        return False
    return end < datetime.now(timezone.utc)


def notify_event_new(key: str, f: dict, skipped: tuple[int, int] | None) -> None:
    log.info("NEW [Events]: %s", key)
    lines = [f'🗓️ <b>[Ingress Events] New event:</b> <a href="{EVENTS_URL}">{escape(f["Title"], quote=False)}</a>']
    lines += [f"<i>{escape(f['Tagline'], quote=False)}</i>"] if f["Tagline"] else []
    lines += [escape(f["Description"], quote=False)] if f["Description"] else []
    lines.append("")
    lines += [f"<b>{k}:</b> {escape(f[k], quote=False)}" for k in ("Start", "End", "Location")]
    lines.append(f"<b>ID:</b> <code>{escape(key, quote=False)}</code>")
    if skipped:
        a, b = skipped
        lines.append(f"\n⚠️ Skipped event ID{'s' if b > a else ''} {a}{f'–{b}' if b > a else ''} (not on the calendar yet)")
    send_message("\n".join(lines))


def notify_event_changed(key: str, old: dict, new: dict, changed: list[str]) -> None:
    log.info("EDITED [Events]: %s (%s)", key, ", ".join(changed))
    lines = [f'✏️ <b>[Ingress Events] Event updated:</b> <a href="{EVENTS_URL}">{escape(new["Title"], quote=False)}</a>', ""]
    lines += [f"<b>{k}:</b> {escape(old.get(k, ''), quote=False)} → {escape(new[k], quote=False)}" for k in changed]
    send_message("\n".join(lines))


def check_events(state: dict) -> None:
    """Fetch the in-game events calendar and notify on new, changed, or early-removed events."""
    log.info("(Events) Fetching events calendar...")
    try:
        resp = fetch(EVENTS_URL)
    except RateLimitError as exc:
        log.error("(Events) Rate limited, skipping: %s", exc)
        return
    if not resp or resp.status_code != 200:
        log.warning("(Events) Failed to fetch events (HTTP %s)", resp.status_code if resp is not None else "none")
        return

    # The page sends no Content-Type, so hand bs4 the raw bytes rather than a guessed decode
    current = parse_events(resp.content)
    if not current:
        log.warning("(Events) No events parsed — page layout may have changed, skipping")
        return

    # Own baseline (not the global baseline_mode) so existing deployments don't announce every current event
    if "events" not in state:
        state["events"] = {"items": current, "max_id": max(filter(None, map(_event_num, current)), default=0)}
        log.info("(Events) Baseline saved: %d events", len(current))
        return

    stored = state["events"]["items"]
    max_id = state["events"]["max_id"]

    # Lowest ID first, so events published together don't flag each other as skipped
    for key in sorted(current.keys() - stored.keys(), key=lambda k: _event_num(k) or 0):
        num = _event_num(key)
        skipped = (max_id + 1, num - 1) if num and max_id and num > max_id + 1 else None
        max_id = max(max_id, num or 0)
        notify_event_new(key, current[key], skipped)

    for key in current.keys() & stored.keys():
        old, new = stored[key], current[key]
        changed = [k for k in new if old.get(k) != new[k]]
        if not changed:
            continue
        if set(changed) <= {"Start", "End"} and _event_ended(old):
            log.info("(Events) Recurring event rolled over to next date: %s", key)
        else:
            notify_event_changed(key, old, new, changed)

    for key in stored.keys() - current.keys():
        if _event_ended(stored[key]):
            log.info("(Events) Event ended and left the calendar: %s", key)
        else:
            log.info("DELETED [Events]: %s", key)
            send_message(f'🗑️ <b>[Ingress Events] Event removed before its end date:</b> '
                         f'<a href="{EVENTS_URL}">{escape(stored[key]["Title"], quote=False)}</a> '
                         f'(was scheduled to end {escape(stored[key]["End"], quote=False)})')

    state["events"] = {"items": current, "max_id": max_id}


# ---------------------------------------------------------------------------
# Merch shop
# ---------------------------------------------------------------------------

SHOP_CLOSED_RECHECK_SECONDS = 30 * 60


class ShopClosedError(RuntimeError):
    """The storefront is password-protected: products.json answers 401 with an empty body."""


def fetch_products() -> list[dict]:
    """Fetch all published products from the public Shopify products feed."""
    products = []
    for page in range(1, 21):
        resp = fetch(f"{SHOP_URL}/products.json?limit=250&page={page}")
        if resp is not None and resp.status_code == 401:
            raise ShopClosedError("Shop is password-protected (HTTP 401)")
        if not resp or resp.status_code != 200:
            raise RuntimeError(f"Failed to fetch shop products (page {page})")
        batch = resp.json().get("products", [])
        products += batch
        if len(batch) < 250:
            break
    return products


def parse_product(p: dict) -> dict:
    """Reduce a product to the fields worth alerting on. updated_at and image URLs are left out:
    they change on every inventory sale / CDN version bump."""
    prices = sorted({float(v["price"]) for v in p["variants"]})
    price = f"${prices[0]:.2f}" + (f" – ${prices[-1]:.2f}" if prices[-1] != prices[0] else "")
    return {
        "Title": p["title"],
        "Price": price,
        "Stock": "In stock" if any(v.get("available") for v in p["variants"]) else "Sold out",
        "Description": _text(BeautifulSoup(p.get("body_html") or "", "lxml")),
        "Handle": p["handle"],
    }


def check_shop(state: dict) -> None:
    """Notify on new products, price/stock/title/description changes, and removed products.
    While the shop is closed, only probe every SHOP_CLOSED_RECHECK_SECONDS and notify on close/reopen."""
    closed = state.get("shop_closed")
    if closed and seconds_since(closed.get("last_check")) < SHOP_CLOSED_RECHECK_SECONDS:
        return
    log.info("(Shop) Fetching products...")
    try:
        products = fetch_products()
    except ShopClosedError:
        if not closed:
            log.info("CLOSED [Shop]: storefront is password-protected, rechecking every %d min",
                     SHOP_CLOSED_RECHECK_SECONDS // 60)
            send_message(f'🔒 <b>[Ingress Merch] Shop closed</b> (password-protected): {SHOP_URL}')
            closed = {"since": now_iso()}
        closed["last_check"] = now_iso()
        state["shop_closed"] = closed
        return
    except RateLimitError as exc:
        log.error("(Shop) Rate limited, skipping: %s", exc)
        return
    except (RuntimeError, ValueError, KeyError) as exc:
        log.warning("(Shop) Skipping: %s", exc)
        return
    if not products:
        log.warning("(Shop) Feed returned no products, skipping")
        return
    if state.pop("shop_closed", None):
        log.info("REOPENED [Shop]")
        send_message(f'🔓 <b>[Ingress Merch] Shop reopened:</b> {SHOP_URL}')

    current = {str(p["id"]): parse_product(p) for p in products}

    # Own baseline (not the global baseline_mode) so existing deployments don't announce the whole catalogue
    if "shop" not in state:
        state["shop"] = current
        log.info("(Shop) Baseline saved: %d products", len(current))
        return

    stored = state["shop"]

    def link(f: dict) -> str:
        return f'<a href="{SHOP_URL}/products/{f["Handle"]}">{escape(f["Title"], quote=False)}</a>'

    for pid in current.keys() - stored.keys():
        f = current[pid]
        log.info("NEW [Shop]: %s", f["Title"])
        send_message(f'🛍️ <b>[Ingress Merch] New product:</b> {link(f)}\n'
                     f'<b>Price:</b> {f["Price"]} · {f["Stock"]}')

    for pid in current.keys() & stored.keys():
        old, new = stored[pid], current[pid]
        changed = [k for k in ("Title", "Price", "Stock", "Description") if old.get(k) != new[k]]
        if not changed:
            continue
        log.info("EDITED [Shop]: %s (%s)", new["Title"], ", ".join(changed))
        icon = "📦" if changed == ["Stock"] else "✏️"
        lines = [f'{icon} <b>[Ingress Merch] Product updated:</b> {link(new)}', ""]
        lines += [f"<b>{k}:</b> {escape(old.get(k, ''), quote=False)} → {escape(new[k], quote=False)}" for k in changed]
        send_message("\n".join(lines)[:4096])

    for pid in stored.keys() - current.keys():
        log.info("DELETED [Shop]: %s", stored[pid]["Title"])
        send_message(f'🗑️ <b>[Ingress Merch] Product removed:</b> {escape(stored[pid]["Title"], quote=False)}')

    state["shop"] = current


# ---------------------------------------------------------------------------
# Main check loop
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def seconds_since(iso_ts: str | None) -> float:
    if not iso_ts:
        return float("inf")
    try:
        dt = datetime.fromisoformat(iso_ts)
        return (datetime.now(timezone.utc) - dt).total_seconds()
    except ValueError:
        return float("inf")


def _page_complete(raw: bytes) -> bool:
    """True if the raw HTML contains the closing article and html tags.
    lxml silently auto-closes a document that was cut off mid-transfer, so a truncated
    page would otherwise parse fine and look like an article that lost its second half."""
    lowered = raw.lower()
    return b"</article>" in lowered and b"</html>" in lowered


def _dump_debug(slug: str, reason: str, resp: requests.Response) -> None:
    """Save the raw response of a suspicious fetch to debug/ so it can be inspected later."""
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        name = f"{stamp}-{reason}-{re.sub(r'[^a-z0-9-]', '-', slug.lstrip('/'))}.html"
        headers = "\n".join(f"{k}: {v}" for k, v in resp.headers.items())
        (DEBUG_DIR / name).write_bytes(f"<!-- {resp.url}\n{headers}\n-->\n".encode() + resp.content)
        for old in sorted(DEBUG_DIR.glob("*.html"))[:-DEBUG_KEEP]:
            old.unlink()
    except OSError as exc:
        log.warning("(News Blog) Could not write debug dump for %s: %s", slug, exc)


def _fetch_article(slug: str) -> tuple[str, str, str]:
    """Fetch and extract a single article. Runs in worker threads.
    Retries once if the page arrives incomplete (cut off mid-transfer).
    Returns (title, content_hash, content_text), or raises RateLimitError / returns ("","","") on error."""
    for attempt in (1, 2):
        resp = fetch(f"{BASE_URL}{slug}")
        if resp is None:
            log.warning("(News Blog) Skipping %s (fetch failed)", slug)
            return "", "", ""
        if resp.status_code != 200:
            log.warning("(News Blog) Skipping %s (HTTP %d)", slug, resp.status_code)
            return "", "", ""
        if _page_complete(resp.content):
            break
        log.warning(
            "(News Blog) Incomplete page for %s (attempt %d/2): %d bytes received, "
            "Content-Length=%s, Transfer-Encoding=%s, Content-Encoding=%s",
            slug, attempt, len(resp.content), resp.headers.get("Content-Length"),
            resp.headers.get("Transfer-Encoding"), resp.headers.get("Content-Encoding"),
        )
        _dump_debug(slug, "incomplete", resp)
        if attempt == 2:
            log.warning("(News Blog) Skipping %s this run (page incomplete twice)", slug)
            return "", "", ""
        time.sleep(2)
    title, content_hash, content_text = extract_content(resp.text)
    if not content_hash:
        log.warning("(News Blog) Could not extract content from %s (%d bytes)", slug, len(resp.content))
        _dump_debug(slug, "noarticle", resp)
        return "", "", ""
    return title, content_hash, content_text


def _process_article(slug: str, title: str, content_hash: str, content_text: str,
                     state: dict, now: str, baseline_mode: bool = False) -> str:
    """Compare pre-fetched article content against state, notify if changed, update state.
    Runs in the main thread. Returns 'new', 'edited', or 'unchanged'."""
    stored = state["articles"].get(slug)
    if stored is not None and stored.get("format") != CONTENT_FORMAT:
        stored.update({"title": title, "content_hash": content_hash, "content_text": content_text,
                       "format": CONTENT_FORMAT})
        log.info("(News Blog) Snapshot upgraded to %s: %s", CONTENT_FORMAT, slug)
        return "unchanged"
    if stored is None:
        state["articles"][slug] = {
            "title": title,
            "content_hash": content_hash,
            "content_text": content_text,
            "format": CONTENT_FORMAT,
            "first_seen": now,
            "last_changed": now,
        }
        if not baseline_mode:
            notify_new(f"{BASE_URL}{slug}", title, "Ingress News")
        return "new"
    elif stored["content_hash"] != content_hash:
        old_text, old_title = stored.get("content_text", ""), stored.get("title", "")
        state["articles"][slug].update({
            "title": title,
            "content_hash": content_hash,
            "content_text": content_text,
            "last_changed": now,
        })
        notify_edited(f"{BASE_URL}{slug}", title, old_text, content_text, "Ingress News", slug, old_title=old_title)
        return "edited"
    else:
        log.debug("(News Blog) No change: %s", slug)
        return "unchanged"


def run() -> None:
    baseline_mode = not STATE_FILE.exists()
    state = load_state()
    global _archive
    _archive = state.setdefault("archive", {"queue": [], "history": {}, "jobs": []})

    if baseline_mode:
        log.info("No state.json found — baseline run, saving state without sending notifications")

    full_scan = seconds_since(state.get("last_full_scan")) >= FULL_SCAN_INTERVAL
    scan_type = "full" if full_scan else "quick"
    log.info("Starting %s scan", scan_type)

    try:
        current_slugs, _ = crawl_listing(full_scan)
    except RateLimitError as exc:
        log.error("Aborting run: %s", exc)
        send_message("⚠️ <b>[Ingress News]</b> Rate limited by ingress.com while fetching the news listing. Run aborted.")
        return
    except RuntimeError as exc:
        log.error("Aborting run: %s", exc)
        return

    current_set = set(current_slugs)
    known_set = set(state["articles"].keys())

    # Detect deletions: known articles no longer appearing in any listing page
    if full_scan:
        missing = known_set - current_set
        if missing:
            log.info("(News Blog) Checking %d article(s) missing from listing...", len(missing))
        for slug in list(missing):
            resp = fetch(f"{BASE_URL}{slug}", method="HEAD")
            if resp and resp.status_code == 404:
                title = state["articles"][slug].get("title", slug)
                notify_deleted(f"{BASE_URL}{slug}", title, "Ingress News")
                del state["articles"][slug]
            else:
                log.debug("(News Blog) %s missing from listing but still reachable, keeping", slug)

    # Fetch all article pages concurrently, then process results in the main thread
    log.info("(News Blog) Fetching %d articles concurrently (%d workers)...", len(current_slugs), NEWS_FETCH_WORKERS)
    fetched: dict[str, tuple[str, str, str]] = {}
    rate_limited_slugs: list[str] = []

    with ThreadPoolExecutor(max_workers=NEWS_FETCH_WORKERS) as executor:
        future_to_slug = {executor.submit(_fetch_article, slug): slug for slug in current_slugs}
        for future in as_completed(future_to_slug):
            slug = future_to_slug[future]
            try:
                fetched[slug] = future.result()
            except RateLimitError:
                log.error("(News Blog) Rate limited fetching %s", slug)
                rate_limited_slugs.append(slug)

    if rate_limited_slugs:
        send_message(
            f"⚠️ <b>[Ingress News]</b> Rate limited by ingress.com for "
            f"{len(rate_limited_slugs)} article(s). They will be retried next run."
        )

    # Confirm apparent edits with a second fetch before notifying, so a one-off bad response
    # (e.g. a page cut off mid-transfer) doesn't produce a false "removed text" / "re-added text" pair.
    suspects = [
        slug for slug, (_, content_hash, _) in fetched.items()
        if content_hash and slug in state["articles"]
        and state["articles"][slug].get("format") == CONTENT_FORMAT  # old snapshots are just upgraded
        and state["articles"][slug]["content_hash"] != content_hash
    ]
    if suspects:
        log.info("(News Blog) %d article(s) look changed, re-fetching to confirm...", len(suspects))
        time.sleep(CONFIRM_DELAY)
    for slug in suspects:
        try:
            confirm = _fetch_article(slug)
        except RateLimitError:
            log.error("(News Blog) Rate limited confirming %s, will retry next run", slug)
            del fetched[slug]
            continue
        if confirm[1] != fetched[slug][1]:
            log.warning(
                "(News Blog) Unstable content for %s (%d chars, then %d chars on re-fetch), "
                "not reporting this run",
                slug, len(fetched[slug][2]), len(confirm[2]),
            )
            del fetched[slug]

    log.info("(News Blog) Checking %d articles for changes...", len(fetched))
    now = now_iso()
    news_counts: dict[str, int] = {"new": 0, "edited": 0, "unchanged": 0, "error": len(rate_limited_slugs)}
    for slug in current_slugs:
        if slug not in fetched:
            continue  # was rate limited
        title, content_hash, content_text = fetched[slug]
        if not content_hash:
            news_counts["error"] += 1
            continue
        result = _process_article(slug, title, content_hash, content_text, state, now, baseline_mode)
        news_counts[result] += 1

    if news_counts["new"] == 0 and news_counts["edited"] == 0:
        log.info("(News Blog) No changes found (%d checked)", news_counts["unchanged"])
    else:
        log.info("(News Blog) Done: %d new, %d edited, %d unchanged",
                 news_counts["new"], news_counts["edited"], news_counts["unchanged"])

    # Support center, App Store, Betaspike and events are checked every run (single lightweight requests each)
    check_support_articles(state, baseline_mode)
    check_app_store(state, baseline_mode)
    check_client_upgrade(state)
    check_play_store(state)
    check_betaspike(state)
    check_events(state)
    check_shop(state)
    process_archive_queue(state)

    if full_scan:
        state["last_full_scan"] = now_iso()

    save_state(state)

    if baseline_mode:
        log.info("Baseline complete — %d news, %d support articles, App Store version saved. "
                 "Notifications will fire from the next run onwards.",
                 len(state["articles"]), len(state["support_articles"]))
    else:
        log.info("Scan complete (%s)", scan_type)


if __name__ == "__main__":
    if _FCNTL_AVAILABLE:
        _lock_fh = open(LOCK_FILE, "w")
        try:
            fcntl.flock(_lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log.info("Another instance is still running, skipping this run.")
            _lock_fh.close()
            sys.exit(0)
    run()
