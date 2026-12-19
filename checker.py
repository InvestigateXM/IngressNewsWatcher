#!/usr/bin/env python3
"""Ingress news, support center, App Store, Betaspike version, events calendar and merch shop change monitor. Sends Telegram notifications on changes."""

import difflib
import hashlib
import json
import logging
import os
import re
import sys
import time
from html import escape
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
    _FCNTL_AVAILABLE = True
except ImportError:
    _FCNTL_AVAILABLE = False  # Windows — locking skipped

import requests
from bs4 import BeautifulSoup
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

    # Strip class attributes — CSS module hashes change on every CSS rebuild
    for tag in article.find_all(True):
        tag.attrs.pop("class", None)

    # Replace img tags with a text placeholder so image changes are detected in the hash/diff
    for img in article.find_all("img"):
        src = img.get("src", "")
        img.replace_with(f"\n[Image: {src}]\n" if src else "")

    title_tag = article.find("h1", id="news-title")
    title = title_tag.get_text(strip=True) if title_tag else ""

    content_text = article.get_text(separator="\n", strip=True)
    content_hash = hashlib.sha256(content_text.encode()).hexdigest()
    return title, content_hash, content_text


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


def send_document(caption: str, filename: str, content: bytes) -> None:
    _tg_post(
        "sendDocument",
        data={"chat_id": _tg_chat(), "caption": caption, "parse_mode": "HTML"},
        files={"document": (filename, content, "text/plain")},
    )


# ---------------------------------------------------------------------------
# Notifications
# ---------------------------------------------------------------------------

def notify_new(url: str, title: str, source: str) -> None:
    log.info("NEW [%s]: %s", source, url)
    send_message(f'🆕 <b>[{source}] New article:</b> <a href="{url}">{title}</a>')


def notify_edited(url: str, title: str, old_text: str, new_text: str, source: str, key: str) -> None:
    log.info("EDITED [%s]: %s (%d -> %d chars)", source, url, len(old_text), len(new_text))

    old_lines = [l + "\n" for l in old_text.splitlines()]
    new_lines = [l + "\n" for l in new_text.splitlines()]
    diff_lines = list(difflib.unified_diff(old_lines, new_lines, fromfile="before", tofile="after", n=3))
    diff_text = "".join(diff_lines)

    caption = f'✏️ <b>[{source}] Article updated:</b> <a href="{url}">{title}</a>'

    if diff_text.strip():
        safe_name = re.sub(r"[^a-z0-9-]", "-", key.lstrip("/")) + ".txt"
        send_document(caption, safe_name, diff_text.encode("utf-8"))
    else:
        send_message(caption)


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
    """Strip HTML from a Zendesk article body. Returns (content_hash, content_text)."""
    soup = BeautifulSoup(body_html or "", "lxml")
    content_text = soup.get_text(separator="\n", strip=True)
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
        if stored is None:
            state["support_articles"][article_id] = {
                "title": title,
                "html_url": html_url,
                "content_hash": content_hash,
                "content_text": content_text,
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
            notify_edited(html_url, title, old_text, content_text, "Support Center", f"support-{article_id}")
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
                      old_notes: str = "", notes_revised: bool = False) -> None:
    formatted_date = release_date[:10]  # YYYY-MM-DD from ISO timestamp
    store_link = f'<a href="{store_url}">View on App Store</a>'

    if notes_revised:
        header = f'📱 <b>[Ingress iOS]</b> Release notes revised for <b>v{version}</b> ({formatted_date}) — {store_link}\n\n'
        body = (notes or "No release notes provided.")
        body += f"\n\n\n<b>Previous notes:</b>\n{old_notes}" if old_notes else ""
    else:
        header = f'📱 <b>[Ingress iOS]</b> New update available: <b>v{version}</b> ({formatted_date}) — {store_link}\n\n'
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
        notify_app_update(version, release_date, notes, store_url)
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
    if stored is None:
        state["articles"][slug] = {
            "title": title,
            "content_hash": content_hash,
            "content_text": content_text,
            "first_seen": now,
            "last_changed": now,
        }
        if not baseline_mode:
            notify_new(f"{BASE_URL}{slug}", title, "Ingress News")
        return "new"
    elif stored["content_hash"] != content_hash:
        old_text = stored.get("content_text", "")
        state["articles"][slug].update({
            "title": title,
            "content_hash": content_hash,
            "content_text": content_text,
            "last_changed": now,
        })
        notify_edited(f"{BASE_URL}{slug}", title, old_text, content_text, "Ingress News", slug)
        return "edited"
    else:
        log.debug("(News Blog) No change: %s", slug)
        return "unchanged"


def run() -> None:
    baseline_mode = not STATE_FILE.exists()
    state = load_state()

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
    check_betaspike(state)
    check_events(state)
    check_shop(state)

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
