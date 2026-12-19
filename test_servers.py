"""Offline check for the server app-version check: python test_servers.py"""
import checker

import json, tempfile
from pathlib import Path

checker.time.sleep = lambda s: None
checker.HISTORY_FILE = Path(tempfile.mkdtemp()) / "version_history.jsonl"
sent = []
checker.send_message = sent.append
accepted = {"3.18.1", "3.19.1"}          # what the fake server accepts (or {1: Android set, 2: iOS set})
answers = []                             # optional overrides, consumed one per request
flaky = {}                               # version -> list of accepted answers, consumed one per request
calls = []


class Resp:
    def __init__(self, ok):
        self.status_code, self.content = 200, b"" if ok else b"\x08\x01"


def fake_post(url, data, **k):
    version = data[2:2 + data[1]].decode()
    calls.append((version, data[-1]))
    assert url.endswith("/plfe//client_upgrade") and data[0] == 0x0A and data[-2] == 0x10
    if flaky.get(version):
        return Resp(flaky[version].pop(0))
    if answers:
        a = answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a
    return Resp(version in (accepted[data[-1]] if isinstance(accepted, dict) else accepted))


checker.SESSION.post = fake_post
state = {"app_store": {"ingress_ios": {"version": "3.19.1"}}}

# Baseline: silent; finds the older version that is still accepted
checker.check_client_upgrade(state)
assert state["client_upgrade"]["accepted"] == {"Android": ["3.18.1", "3.19.1"], "iOS": ["3.18.1", "3.19.1"]} and not sent

# Every run checks again: accepted versions, the release before them, guesses for the next release
# (patch+1, next minor .1 and .2), no major-release guess
calls.clear()
checker.check_client_upgrade(state)
assert state["client_upgrade"]["probed"] == ["3.17.1", "3.18.1", "3.19.1", "3.19.2", "3.20.1", "3.20.2"], state["client_upgrade"]["probed"]
assert len(calls) == 12 and not sent

# 3.18.1 dropped (forced upgrade) and 3.20.1 accepted early: one message, flips confirmed
accepted = {"3.19.1", "3.20.1"}
checker.check_client_upgrade(state)
assert len(sent) == 1, sent
assert "v3.20.1</b> is now accepted (Android and iOS)" in sent[0] and "v3.18.1</b> is no longer accepted" in sent[0], sent
assert "Accepted now: v3.19.1, v3.20.1 (Android and iOS)" in sent[0] and "only)</b>" not in sent[0]

# Only .1 guesses for the next release; the known release before the oldest accepted one is checked
assert state["client_upgrade"]["releases"] == {"Android": ["3.18.1", "3.19.1", "3.20.1"], "iOS": ["3.18.1", "3.19.1", "3.20.1"]}
checker.check_client_upgrade(state)  # next run, nothing changed
assert len(sent) == 1 and state["client_upgrade"]["probed"] == ["3.18.1", "3.19.1", "3.20.1", "3.20.2", "3.21.1", "3.21.2"], state["client_upgrade"]["probed"]

# Rollback: 3.18.1 accepted again -> its own message, and the next run looks one release further back
sent.clear()
accepted = {"3.18.1", "3.19.1", "3.20.1"}
checker.check_client_upgrade(state)
assert len(sent) == 1 and "Forced upgrade rolled back" in sent[0] and "v3.18.1</b> is accepted again" in sent[0], sent
checker.check_client_upgrade(state)
assert "3.17.1" in state["client_upgrade"]["probed"] and len(sent) == 1
accepted = {"3.19.1", "3.20.1"}
checker.check_client_upgrade(state)
assert "no longer accepted" in sent[-1] and "rolled back" not in sent[-1]
sent.clear()

# A flip that the confirmation request doesn't repeat is not reported
sent.clear()
flaky["3.21.1"] = [True, True, False, False]  # accepted on both OSes, then not on the confirmation requests
checker.check_client_upgrade(state)
assert not sent and "3.21.1" not in state["client_upgrade"]["accepted"]["iOS"], (sent, state["client_upgrade"])

# A failed request: nothing changes this run
sent.clear()
before = dict(state["client_upgrade"]["accepted"])
answers[:] = [checker.requests.ConnectionError("down")]
accepted = set()
checker.check_client_upgrade(state)
assert not sent and state["client_upgrade"]["accepted"] == before

# Per platform: an Android-only bugfix, then Android drops the version iOS still uses
sent.clear()
answers.clear()
state = {"app_store": {"ingress_ios": {"version": "3.19.1"}}}
accepted = {"3.18.1", "3.19.1"}
checker.check_client_upgrade(state)
accepted = {1: {"3.18.1", "3.19.1", "3.19.2"}, 2: {"3.18.1", "3.19.1"}}
checker.check_client_upgrade(state)
assert len(sent) == 1 and "App versions changed (Android only)</b>" in sent[0] and "v3.19.2</b> is now accepted (Android only)" in sent[0], sent
assert "• Android: v3.18.1, v3.19.1, v3.19.2\n• iOS: v3.18.1, v3.19.1" in sent[0], sent
accepted = {1: {"3.18.1", "3.19.2"}, 2: {"3.18.1", "3.19.1"}}
checker.check_client_upgrade(state)
assert "v3.19.1</b> is no longer accepted (Android only)" in sent[-1] and "rolled back" not in sent[-1], sent

# iOS catching up on a version Android already had is a rollout, not a rollback
accepted = {1: {"3.18.1", "3.19.2"}, 2: {"3.18.1", "3.19.1", "3.19.2"}}
checker.check_client_upgrade(state)
assert "v3.19.2</b> is now accepted (iOS only)" in sent[-1] and "rolled back" not in sent[-1], sent

# A platform that skips .1: Android goes from 3.19.2 straight to 3.20.2 and is still noticed
sent.clear()
accepted = {1: {"3.19.2", "3.20.2"}, 2: {"3.18.1", "3.19.1", "3.19.2"}}
checker.check_client_upgrade(state)
assert "v3.20.2</b> is now accepted (Android only)" in sent[-1], sent

# A rollback on one platform only
sent.clear()
accepted = {1: {"3.19.2", "3.20.2"}, 2: {"3.19.1", "3.19.2"}}
checker.check_client_upgrade(state)
accepted = {1: {"3.19.2", "3.20.2"}, 2: {"3.18.1", "3.19.1", "3.19.2"}}
checker.check_client_upgrade(state)
assert "Forced upgrade rolled back (iOS only)</b>" in sent[-1] and "v3.18.1</b> is accepted again (iOS only)" in sent[-1], sent

# A new version accepted early, then pulled again before any older version was forced out
sent.clear()
checker.HISTORY_FILE.unlink()
state = {"app_store": {"ingress_ios": {"version": "3.19.1"}}}
accepted = {"3.18.1", "3.19.1"}
checker.check_client_upgrade(state)
accepted = {"3.18.1", "3.19.1", "3.20.1"}
checker.check_client_upgrade(state)
accepted = {"3.18.1", "3.19.1"}
checker.check_client_upgrade(state)
assert "New version pulled</b>" in sent[-1] and "v3.20.1</b> is no longer accepted (Android and iOS), while older" in sent[-1], sent
assert "must upgrade" not in sent[-1] and state["client_upgrade"]["pulled"] == {"Android": ["3.20.1"], "iOS": ["3.20.1"]}
checker.check_client_upgrade(state)
assert {"3.20.1", "3.20.2"} <= set(state["client_upgrade"]["probed"]), state["client_upgrade"]["probed"]  # still watched, fix guessed
accepted = {"3.18.1", "3.19.1", "3.20.1"}
checker.check_client_upgrade(state)
assert "v3.20.1</b> is now accepted (Android and iOS)" in sent[-1] and "rolled back" not in sent[-1], sent

# Pulled on one platform only
accepted = {1: {"3.18.1", "3.19.1"}, 2: {"3.18.1", "3.19.1", "3.20.1"}}
checker.check_client_upgrade(state)
assert "New version pulled (Android only)</b>" in sent[-1], sent

# History: every change with time, platform, version and event
h = [json.loads(line) for line in checker.HISTORY_FILE.read_text().splitlines()]
assert "history" not in state["client_upgrade"]
assert all(set(e) == {"time", "platform", "version", "event"} and e["time"].endswith("+00:00") for e in h), h
assert [(e["platform"], e["version"], e["event"]) for e in h] == [
    ("Android", "3.18.1", "baseline"), ("Android", "3.19.1", "baseline"),
    ("iOS", "3.18.1", "baseline"), ("iOS", "3.19.1", "baseline"),
    ("Android", "3.20.1", "accepted"), ("iOS", "3.20.1", "accepted"),
    ("Android", "3.20.1", "pulled"), ("iOS", "3.20.1", "pulled"),
    ("Android", "3.20.1", "accepted"), ("iOS", "3.20.1", "accepted"),
    ("Android", "3.20.1", "pulled")], h

def fresh(acc, app="3.19.1"):
    global accepted, state
    sent.clear()
    state, accepted = {"app_store": {"ingress_ios": {"version": app}}}, acc
    checker.check_client_upgrade(state)
    return state

# A gap: 3.18.1 still accepted, 3.19.1 blocked, 3.20.1 accepted. The gap stays watched; its return is a rollback
fresh({"3.18.1", "3.19.1"})
accepted = {"3.18.1", "3.20.1"}
checker.check_client_upgrade(state)
assert "v3.19.1</b> is no longer accepted (Android and iOS): players on it must upgrade" in sent[-1], sent
assert "v3.20.1</b> is now accepted" in sent[-1], sent
checker.check_client_upgrade(state)
assert "3.19.1" in state["client_upgrade"]["probed"], state["client_upgrade"]["probed"]
accepted = {"3.18.1", "3.19.1", "3.20.1"}
checker.check_client_upgrade(state)
assert "v3.19.1</b> is accepted again" in sent[-1] and "rolled back" in sent[-1], sent

# Two new versions pulled at once: both stay watched, a return counts as new
fresh({"3.19.1", "3.20.1", "3.21.1"})
accepted = {"3.19.1"}
checker.check_client_upgrade(state)
assert sent[-1].count("while older versions still are") == 2, sent
checker.check_client_upgrade(state)
assert {"3.20.1", "3.21.1"} <= set(state["client_upgrade"]["probed"]), state["client_upgrade"]["probed"]
accepted = {"3.19.1", "3.21.1"}
checker.check_client_upgrade(state)
assert "v3.21.1</b> is now accepted (Android and iOS)" in sent[-1] and "rolled back" not in sent[-1], sent
assert state["client_upgrade"]["pulled"]["iOS"] == ["3.20.1"]

# App Store ahead of the servers: an older hotfix is a normal new version, not "although a newer one is"
fresh({"3.19.1"}, app="3.20.1")
accepted = {"3.19.1", "3.19.2"}
checker.check_client_upgrade(state)
assert "v3.19.2</b> is now accepted (Android and iOS)\n" in sent[-1] and "although" not in sent[-1], sent
assert "3.20.1" not in state["client_upgrade"]["releases"]["iOS"]

# Everything blocked on a platform (forced to a version we can't guess); the App Store version finds it
fresh({"3.19.1"})
accepted = {1: {"3.19.1"}, 2: {"3.21.3"}}
checker.check_client_upgrade(state)
assert "v3.19.1</b> is no longer accepted (iOS only): players on it must upgrade" in sent[-1], sent
assert "• iOS: none of the checked versions" in sent[-1], sent
state["app_store"]["ingress_ios"]["version"] = "3.21.3"
checker.check_client_upgrade(state)
assert "v3.21.3</b> is now accepted (iOS only)" in sent[-1], sent

# An odd App Store version string is not sent to the servers
fresh({"3.19.1"})
state["app_store"]["ingress_ios"]["version"] = "3.20"
checker.check_client_upgrade(state)
assert "3.20" not in state["client_upgrade"]["probed"] and not sent

# The first run keeps looking until nothing new turns up: no later "new version" for one already accepted
fresh({"3.19.1", "3.20.1", "3.21.1"})
assert state["client_upgrade"]["accepted"]["Android"] == ["3.19.1", "3.20.1", "3.21.1"], state["client_upgrade"]

# App Store message line
accepted = {"3.22.1"}
assert "already accept" in checker.server_status_line("3.22.1") and "don't accept" in checker.server_status_line("3.23.1")
print("ok")
