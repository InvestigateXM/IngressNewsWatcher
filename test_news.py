"""Offline check for the news blog truncation guard: python test_news.py"""
import tempfile
from pathlib import Path

import checker

checker.time.sleep = lambda s: None
checker.DEBUG_DIR = Path(tempfile.mkdtemp())

BODY = "First paragraph. " + "Long text. " * 50 + "The end."
FULL = (f'<html><body><article aria-labelledby="news-title"><h1 id="news-title">T</h1>'
        f'<p>{BODY}</p></article></body></html>')
CUT = FULL[:len(FULL) // 2]  # connection dropped mid-sentence


class Resp:
    status_code = 200
    url = "https://ingress.com/news/x"
    headers = {}

    def __init__(self, html):
        self.text, self.content = html, html.encode()


def serve(*pages):
    queue = list(pages)
    checker.fetch = lambda url, method="GET": Resp(queue.pop(0))
    return queue


# Truncated page is detected and retried; complete retry is used
left = serve(CUT, FULL)
title, h, text = checker._fetch_article("/news/x")
assert text.endswith("The end.") and not left
assert any(checker.DEBUG_DIR.iterdir())

# Truncated twice: article skipped this run instead of reporting a change
serve(CUT, CUT)
assert checker._fetch_article("/news/x") == ("", "", "")

# Complete page without the article element: skipped and dumped for inspection
serve("<html><body><article>Something went wrong</article></body></html>")
assert checker._fetch_article("/news/x") == ("", "", "")
assert any("noarticle" in p.name for p in checker.DEBUG_DIR.iterdir())

# Full run: a change that doesn't survive the confirmation re-fetch is not notified
sent = []
checker.notify_edited = lambda *a, **k: sent.append(a)
checker.crawl_listing = lambda full: (["/news/x"], 1)
for name in ("check_support_articles", "check_app_store", "check_events", "check_shop", "check_betaspike", "check_client_upgrade", "check_play_store"):
    setattr(checker, name, lambda *a: None)
checker.STATE_FILE = Path(tempfile.mkdtemp()) / "state.json"
_, h_full, t_full = checker.extract_content(FULL)
state = {"last_full_scan": None, "articles": {"/news/x": {"title": "T", "content_hash": h_full,
                                                          "content_text": t_full,
                                                          "format": checker.CONTENT_FORMAT}}}
checker.save_state(state)

shorter = FULL.replace("The end.", "The en")  # complete page, different content
serve(shorter, FULL)                          # flaps back on confirmation
checker.run()
assert sent == []

serve(shorter, shorter)                       # real edit: stable on confirmation
checker.run()
assert len(sent) == 1
print("ok")
