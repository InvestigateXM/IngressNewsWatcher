"""Offline check for article snapshots and the inline Telegram diff: python test_diff.py"""
import tempfile
from pathlib import Path

import checker

msgs, docs = [], []
checker.send_message = msgs.append
checker.send_document = lambda *a: docs.append(a)
ART = '<html><body><article aria-labelledby="news-title"><h1 id="news-title">T</h1>{}</article></body></html>'

# Snapshot keeps formatting: a strikethrough-only change alters the hash and shows as ~~ markers
_, h1, md1 = checker.extract_content(ART.format("<p>Event on <b>Saturday</b></p>"))
_, h2, md2 = checker.extract_content(ART.format("<p>Event on <s><b>Saturday</b></s></p>"))
assert h1 != h2 and "Event on **Saturday**" in md1 and "Event on ~~**Saturday**~~" in md2, (md1, md2)
_, _, md = checker.extract_content(ART.format(
    '<table><tr><th>Date</th><th>City</th></tr><tr><td>7-Nov</td><td><a href="https://t.me/x">Chat</a></td></tr></table>'
    '<ul><li>one</li><li>two <mark>new</mark></li></ul><img src="https://i/1.png" alt="pic">'))
assert "| Date | City |\n| 7-Nov | [Chat](https://t.me/x) |" in md, md
assert "- two ==new==" in md and "![pic](https://i/1.png)" in md, md

# HTML report: changed words marked, formatting rendered, formatting-only change flagged
old = "# T\n| Date | City |\n| 14-Nov | [Chat](https://t.me/x) |\nEvent on **Saturday**\nGone"
new = "# T\n| Date | City |\n| 21-Nov | [Chat](https://t.me/y) |\nEvent on ~~**Saturday**~~\nNew & <b>"
page, counts, sections = checker.build_edit_report("https://ingress.com/news/x", "T <x>", "Ingress News", old, new)
assert counts == {"changed": 3, "added": 0, "removed": 0}, counts
assert '<span class="del">14</span>' in page and '<span class="ins">21</span>' in page, page
assert "<th>Date</th>" in page                                     # table header shown with the changed row
assert '<span class="fmt"><a href="https://t.me/y">Chat</a></span>' in page  # link target changed
assert '<span class="fmt"><b><s>Saturday</s></b></span>' in page   # strikethrough added
assert '<span class="ins">New &amp; &lt;b&gt;</span>' in page and "T &lt;x&gt;" in page    # escaped
assert "<script" not in page                                       # works in viewers without JS

# Merged cells: stored in every row they cover, rebuilt as rowspan/colspan in the full views
_, _, md = checker.extract_content(ART.format(
    '<table><tr><th>Site</th><th colspan="2">Events</th></tr>'
    '<tr><td rowspan="2">Tucson</td><td>Fri</td><td>Lab 1</td></tr><tr><td>Sat</td><td>Lab 2</td></tr></table>'))
assert "| Site | Events | ← Events |\n| Tucson | Fri | Lab 1 |\n| ↑ Tucson | Sat | Lab 2 |" in md, md
page, counts, sections = checker.build_edit_report("https://u", "T", "Ingress News", md, md.replace("Lab 2", "Lab 3"))
full = page[page.index('class="view v2"'):]
assert '<th colspan="2">Events</th>' in full and '<td rowspan="2">Tucson</td>' in full, full
assert '<td class="cont"><div class="clip">Tucson</div></td>' in page and sections == ["T"]

# In-page anchors: links to the article's own anchors jump within the report, per tab
_, _, md = checker.extract_content(ART.format(
    '<ul><li><a href="#ov">Overview</a></li><li><a href="https://ingress.com/news/x#ov">Abs</a></li></ul>'
    '<h3 id="ov">Overview</h3><div id="bb"><p>Bounty</p></div><a href="#bb">B</a><h3 id="unused">U</h3>'))
assert "### Overview {#ov}" in md and "{#bb}" in md and "{#unused}" not in md, md
page, _, sections = checker.build_edit_report("https://ingress.com/news/x", "T", "Ingress News", md, md.replace("Bounty", "Bounty Blitz"))
full, prev = page[page.index('id="article"'):page.index('id="previous"')], page[page.index('id="previous"'):]
assert '<h3 id="f-ov">' in full and '<span id="f-bb"></span>' in full and '<h3 id="p-ov">' in prev
assert '<a href="#f-ov">Overview</a>' in full and '<a href="#f-ov">Abs</a>' in full and '<a href="#p-ov">Overview</a>' in prev
assert 'href="#f-chg-1"' in page and 'id="f-chg-1"' in full and sections == ["Overview"]

# Notification: one HTML document with a summary caption; no document when nothing visible changed
checker.notify_edited("https://u", "T", old, new, "Ingress News", "/news/x")
caption, name, body, mime = docs[-1]
assert "3 changed" in caption and name.startswith("news-x-") and name.endswith(".html") and mime == "text/html"
assert "Title:" not in caption and "Wayback" not in caption       # no title change, archiving off
checker.notify_edited("https://u", "New", old, new, "Ingress News", "/news/x", old_title="Old")
assert "<b>Title:</b> <s>Old</s> → New" in docs[-1][0], docs[-1][0]
docs.pop()
checker.notify_edited("https://u", "T", "a", "a", "Ingress News", "/news/x")
assert len(docs) == 1 and "Article updated" in msgs[-1]

# Old plain-text snapshot (no format marker) is upgraded silently on the next fetch
checker.STATE_FILE = Path(tempfile.mkdtemp()) / "state.json"
state = {"articles": {"/news/x": {"title": "T", "content_hash": "old", "content_text": "old"}}}
msgs.clear()
assert checker._process_article("/news/x", "T", h1, md1, state, checker.now_iso()) == "unchanged"
assert state["articles"]["/news/x"]["format"] == checker.CONTENT_FORMAT and not msgs
assert checker._process_article("/news/x", "T", h2, md2, state, checker.now_iso()) == "edited"
assert "1 changed" in docs[-1][0], docs
print("ok")
