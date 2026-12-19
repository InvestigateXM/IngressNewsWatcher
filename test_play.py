"""Offline check for the Google Play listing check: python test_play.py"""
import json, tempfile
from pathlib import Path
import checker

checker.HISTORY_FILE = Path(tempfile.mkdtemp()) / "version_history.jsonl"
sent = []
checker.send_message = sent.append
checker.server_status_line = lambda v: "\n🟢 Ingress servers already accept this version (Android and iOS)."
page = {}


class Resp:
    status_code = 200

    @property
    def text(self):  # same layout as the real listing's embedded data
        notes = json.dumps(page["notes"])
        return ('<div>junk [[["1.2.3"] not a match</div>'
                f'[[["{page["version"]}"]],[[[36]],[[[29,"10"]]]]],null,null,null,[null,[null,{notes}]],'
                f'[["{page["date"]}",[{page["ts"]},798000000]]],null,null,[0,4,0,1]')


checker.fetch = lambda url, **k: Resp()
state = {"client_upgrade": {"accepted": {"Android": ["3.18.1"]}}}


def run(**kw):
    page.update(kw)
    state.get("play_store", {}).pop("checked", None)  # skip the 10-minute wait
    checker.check_play_store(state)


# Baseline: silent
run(version="3.18.1", date="Dec 4, 2026", ts=1796400000, notes="Fixes<br>• Mission maps")
assert not sent and state["play_store"]["version"] == "3.18.1" and state["play_store"]["notes"] == "Fixes\n• Mission maps"
assert state["play_store"]["rollout_started"] is None
state["client_upgrade"]["accepted"]["Android"].append("3.19.1")  # the servers accept the next version

# Within 10 minutes: no request at all
page["version"] = "9.9.9"
checker.check_play_store(state)
assert state["play_store"]["version"] == "3.18.1"

# "Updated on" moves, same version: staged rollout started, with the newer server-accepted version as a hint
run(version="3.18.1", date="Dec 18, 2026", ts=1797613789)
assert len(sent) == 1 and "2026-12-18 17:09 UTC" in sent[0] and "still shows <b>v3.18.1</b>" in sent[0], sent
assert "accept on Android: v3.19.1" in sent[0], sent

# Nothing changed: silent
run()
assert len(sent) == 1

# New version shown to everyone: rollout finished, with its notes and since when it rolled out
run(version="3.19.1", ts=1797613789, notes="New<br>• <b>stuff</b> & more")
assert "<b>v3.19.1</b> is now available to everyone" in sent[-1] and "Staged rollout since 2026-12-18 17:09 UTC" in sent[-1], sent
assert "New\n• &lt;b&gt;stuff&lt;/b&gt; &amp; more" in sent[-1] and "🟢 Ingress servers" in sent[-1], sent

# Deployed mid-rollout (servers already accept a newer version): the rollout start is the "Updated on" time
saved = state.pop("play_store")
run(version="3.18.1", date="Dec 18, 2026", ts=1797613789, notes="a")
assert state["play_store"]["rollout_started"] == 1797613789 and len(sent) == 2
state["play_store"] = saved

# A version published to everyone at once (no rollout seen): no "since" line
run(version="3.20.1", date="Jan 2, 2027", ts=1798900000, notes="x")
assert "v3.20.1</b> is now available" in sent[-1] and "Staged rollout since" not in sent[-1], sent

# Release notes revised
run(notes="y")
assert "Release notes revised for <b>v3.20.1</b>" in sent[-1] and "<b>Previous notes:</b>\nx" in sent[-1], sent

# A stale (cached) older listing is ignored
n = len(sent)
run(version="3.19.1", ts=1797613789, notes="old")
assert len(sent) == n and state["play_store"]["version"] == "3.20.1"

# Layout changed: logged, nothing reported or saved
page["date"] = "18.12.2026"
run(version="3.21.1")
assert len(sent) == n and state["play_store"]["version"] == "3.20.1"

h = [json.loads(line) for line in checker.HISTORY_FILE.read_text().splitlines()]
assert [(e["event"], e["version"]) for e in h] == [
    ("play_rollout_started", "3.19.1"), ("play_released", "3.19.1"), ("play_released", "3.20.1")], h
print("ok")
