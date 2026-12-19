"""Offline check for the Wayback Machine queue: python test_archive.py"""
import os

import checker

checker.time.sleep = lambda s: None
os.environ["ARCHIVE_ORG_ACCESS_KEY"], os.environ["ARCHIVE_ORG_SECRET_KEY"] = "ak", "sk"


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers, self.text = status, body, headers or {}, str(body)

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body


posts, gets, replies = [], [], []
checker.SESSION.post = lambda url, **k: posts.append(k) or replies.pop(0)
checker.SESSION.get = lambda url, **k: gets.append(url) or (
    Resp(body={"available": 5, "processing": 0}) if url.endswith("/status/user")
    else Resp(body={"status": "success", "timestamp": "20261219100000"}))

state = {"archive": {"queue": [], "history": {}, "jobs": []}}
checker._archive = state["archive"]
A, B, C, D = (f"https://ingress.com/news/{x}" for x in "abcd")

# Queued during the run, link points at the capture time; same URL twice gives the same link
link = checker.archive_link(A)
assert link.startswith("https://web.archive.org/web/20") and link.endswith(A) and checker.archive_link(A) == link
for u in (B, C, D):
    checker.archive_link(u)

# Up to 3 submissions per run; auth header and UA sent; a 429 backs off and stops the run
replies[:] = [Resp(body={"url": A, "job_id": "j1"}), Resp(429, None, {"Retry-After": "120"})]
checker.process_archive_queue(state)
assert posts[0]["headers"]["Authorization"] == "LOW ak:sk" and posts[0]["data"]["url"] == A
assert checker.SESSION.headers["User-Agent"].startswith("IngressDiff/")
assert [q["url"] for q in state["archive"]["queue"]] == [B, C, D] and len(posts) == 2
assert state["archive"]["queue"][0]["attempts"] == 1 and checker.seconds_since(state["archive"]["queue"][0]["next"]) < 0
assert state["archive"]["jobs"][0]["id"] == "j1" and A in state["archive"]["history"]

# Next run: job j1 checked and done; B still backing off; C busy (retry later); D rejected for good
replies[:] = [Resp(body={"status": "error", "status_ext": "error:user-session-limit"}),
              Resp(body={"status": "error", "status_ext": "error:invalid-url-syntax", "message": "bad"})]
checker.process_archive_queue(state)
assert not state["archive"]["jobs"] and [q["url"] for q in state["archive"]["queue"]] == [B, C]
assert state["archive"]["queue"][1]["attempts"] == 1

# Per-URL limits: within 10 minutes the recent capture is reused, after 4 captures a day nothing is queued
assert checker.archive_link(A) == checker._wayback(state["archive"]["history"][A][-1], A)
state["archive"]["history"][A] = [
    (checker.datetime.now(checker.timezone.utc) - checker.timedelta(hours=h)).isoformat() for h in (5, 4, 3, 2)]
assert checker.archive_link(A) == "" and len(state["archive"]["queue"]) == 2

# No keys: archiving is off
del os.environ["ARCHIVE_ORG_ACCESS_KEY"]
assert checker.archive_link("https://ingress.com/news/e") == ""
print("ok")
