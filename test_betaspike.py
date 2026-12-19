"""Offline check for the betaspike version monitor: python test_betaspike.py"""
import checker

sent = []
checker.send_message = sent.append


def run(text, status=200):
    class Resp:
        status_code = status
    Resp.text = text
    checker.fetch = lambda url: Resp
    sent.clear()
    checker.check_betaspike(state)
    return list(sent)


OLD = "89b54bb4a72fa35b23a1df94d20886098441bcf6\n2026.12.14 11:02:12 PDT\n"
NEW = "0123456789abcdef0123456789abcdef01234567\n2026.12.20 09:15:00 PST\n"

state = {}
assert run(OLD) == [] and state["betaspike"]["commit"].startswith("89b54bb")  # silent baseline
assert run(OLD) == []                                                         # unchanged
msg = run(NEW)[0]
assert "New version deployed" in msg and "89b54bb4" in msg and "0123456789abcdef" in msg, msg
assert "2026.12.14 11:02:12 PDT → 2026.12.20 09:15:00 PST" in msg, msg
assert state["betaspike"]["built"] == "2026.12.20 09:15:00 PST"
assert run(OLD) == [] and state["betaspike"]["commit"].startswith("0123")    # older build from a lagging backend
assert run("<html>error</html>") == [] and run(NEW, status=503) == []        # garbage / errors ignored
print("ok")
