# Ingress forced-upgrade check: request and response spec

Source: Primed recon (`D:\Code\Primed\docs\recon\3.12.2-static-gaps.md` §2.1–2.2, `docs/protos/2.166.1/client_upgrade.proto`, `os.proto`), confirmed against production on 2026-12-19.

## Request

The request is unauthenticated, with no cookies, tokens or N2 handshake. It is a plain HTTPS POST.

```
POST https://prod-ingress.ingress.com/plfe//client_upgrade
Accept: application/octet-stream
Content-Type: application/octet-stream      (optional; the app's UnityWebRequest sends the body raw)

<body: serialized ClientUpgradeRequestProto>
```

- The double slash in `/plfe//client_upgrade` is what the app sends. `/plfe/client_upgrade` (single slash) also works.
- `GET` returns `405`. Only `POST` is valid.

### Body: `ClientUpgradeRequestProto` (proto3)

```proto
message ClientUpgradeRequestProto {
  string version = 1;                          // e.g. "3.18.1"
  ClientOperatingSystem operating_system = 2;  // OS_UNKNOWN=0, OS_ANDROID=1, OS_IOS=2, OS_DESKTOP=3
}
```

Wire bytes, hand-encoded:

```
0a <len(version)> <version as ASCII>  10 <os>
```

| version | os | body (hex) |
|---|---|---|
| `3.18.1` | Android (1) | `0a06332e31382e311001` |
| `3.18.1` | iOS (2) | `0a06332e31382e311002` |
| `3.12.2` | Android (1) | `0a06332e31322e321001` |

## Response

Always `200` for a non-empty version (except see 400 below), no `content-type` header, body = serialized `ClientUpgradeResponseProto`:

```proto
message ClientUpgradeResponseProto {
  bool needs_upgrade = 1;
  bool is_prime = 2;   // never seen set
}
```

| HTTP | Body (hex) | Meaning |
|---|---|---|
| 200 | *(empty)* | `needs_upgrade = false`: this version is **accepted** (proto3 omits false fields) |
| 200 | `0801` | `needs_upgrade = true`: this version is **rejected / forced upgrade** |
| 400 | *(empty)* | malformed request (e.g. missing `version`); the app also treats 400 as "upgrade required" |

Treat any other body (for example one containing `10 01` = `is_prime`) as "changed, look at it".

## Server semantics (observed 2026-12-19)

The server uses an **exact-match allowlist**, not a minimum version. On 2026-12-19 only `3.18.1` was accepted:

| version sent | Android | iOS |
|---|---|---|
| `3.18.0`, `3.12.2`, `2.94.1`, `2.0.0` | `0801` | `0801` |
| **`3.18.1`** | **empty (accepted)** | **empty (accepted)** |
| `3.18.2`, `3.19.0`, `4.0.0`, `9.99.99` (future) | `0801` | `0801` |
| `3.18.1.1`, `garbage` | `0801` | `0801` |
| *(no version field)* | 400 | 400 |

**Rollout observed 2026-12-19:** after the 3.19.1 release, the allowlist held **both `3.18.1` and `3.19.1`** (empty body on Android and iOS), while `3.19.0` stayed rejected. So the new version is accepted first. The forced upgrade happens later, when the old version is dropped.

Consequences for monitoring:

- **"A new version is forced"** = the current version (`3.18.1`) flips from empty to `0801`.
- **You can't discover the new version number by probing high versions**, because unknown future versions are also rejected. Either probe likely next numbers (patch+1, minor+1 with patch 0, and so on), or take the number from the Play Store or App Store listing and confirm it here.
- **The allowlist may hold more than one version during a rollout.** A candidate turning from `0801` to empty before the current version is dropped means a new version is accepted but not yet forced. That's an early signal.
- **The Android and iOS lists matched on this date.** Check both, since they could diverge.

## Suggested polling logic

```
known = "3.18.1"
every N hours (hourly is plenty; it's one tiny request):
    for os in (1, 2):
        cur = check(known, os)                # expect empty
        for cand in candidates(known):        # e.g. 3.18.2, 3.18.3, 3.19.0, 3.20.0, 4.0.0
            if check(cand, os) is empty: report "new version accepted: cand (os)"
        if cur == "0801": report "current version forced out: known (os)"
    when a candidate is accepted and the old one is rejected: known = cand
```

Minimal check function (Python standard library only):

```python
import urllib.request

def check(version: str, os_: int = 1) -> bytes:
    v = version.encode()
    body = bytes([0x0A, len(v)]) + v + bytes([0x10, os_])
    req = urllib.request.Request(
        "https://prod-ingress.ingress.com/plfe//client_upgrade", data=body, method="POST",
        headers={"Accept": "application/octet-stream", "Content-Type": "application/octet-stream"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()          # b"" = accepted, b"\x08\x01" = needs_upgrade

assert check("3.18.1") == b""    # as of 2026-12-19
```

`len(v)` fits in one byte for any realistic version string (< 128 chars). Longer strings would need a proper varint.

## Notes

- `qa-ingress.ingress.com` answers the same endpoint but accepts any version (empty body for everything), so it is useless for monitoring. Use `prod-ingress`.
- **This check is advisory.** The app shows the blocking upgrade dialog itself, so the response only tells you which versions the server considers current.
