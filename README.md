# IngressNewsWatcher

A Python script that monitors the [Ingress](https://ingress.com/news) news blog and [Ingress Support Center](https://support.ingress.com) for changes, sending Telegram notifications when articles are added, edited, or removed.

## Features

- Detects **new**, **edited**, and **deleted** articles on both the Ingress news blog and the Zendesk support center
- Watches the [in-game events calendar](https://prod-ingress.ingress.com/plfe/events) for new events, edits (e.g. extended end dates) and events pulled before their end date; new-event messages note any skipped internal event IDs
- Watches the [Ingress merch shop](https://ingressmerch.myshopify.com) (public Shopify `products.json` feed) for new products, price / stock / title / description changes, and removed products
- Sends a **unified diff** as a `.txt` file attachment when an article is edited, showing exactly what changed with 3 lines of context
- **Two-tier scan**: checks page 1 of the news blog every run (for fast detection of new posts) and performs a full scan of all pages once per hour
- Guards against false edit alerts from incomplete page loads: a page missing its closing `</article>`/`</html>` is re-fetched, and any apparent edit is confirmed with a second fetch before it is reported
- Robust against site CSS rebuilds — only fires on actual content changes, not navigation/footer/styling updates
- Respects Telegram's rate limits (1 message/second enforced, automatic retry on 429)

## Requirements

- Python 3.10+
- A Telegram bot token and channel/chat ID

## Setup

**1. Clone the repository**
```bash
git clone https://github.com/InvestigateXM/IngressNewsWatcher.git
cd IngressNewsWatcher
```

**2. Create a virtual environment and install dependencies**
```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
```

**3. Configure credentials**
```bash
cp .env.example .env
```
Edit `.env` and fill in your Telegram bot token and chat ID. For a channel, prefix the chat ID with `-100` (e.g. `-1001234567890`).

**4. Run once to build the initial state**
```bash
venv/bin/python checker.py
```
This crawls all pages and saves a `state.json` baseline. No notifications are sent on the first run.

**5. Schedule with cron (Linux/VPS)**
```cron
*/5 * * * * cd /path/to/IngressNewsWatcher && venv/bin/python checker.py >> /var/log/ingressnewswatcher.log 2>&1
```

## Notifications

Article snapshots keep formatting (bold, strikethrough, highlights, links, images, merged table cells), so formatting-only edits are caught too. To also save each new or edited article in the Wayback Machine, put archive.org API keys ([get them here](https://archive.org/account/s3.php)) into `.env` as `ARCHIVE_ORG_ACCESS_KEY` / `ARCHIVE_ORG_SECRET_KEY`. Without keys, archiving is skipped (anonymous Save Page Now requests are refused from most server IPs). Submissions follow the Save Page Now 2 limits: they are queued in `state.json` and sent at most 3 per run, 10 s apart (SPN2 allows 7/min); each URL at most 4 times a day (SPN2 allows 5) and never twice within 10 minutes; `429` and busy errors back off exponentially (honouring `Retry-After`); job results are checked on later runs and failures logged.

| Event | Message |
|-------|---------|
| New article | 🆕 `[Source] New article:` with link (+ 🗄 Wayback Machine link if archiving is set up) |
| Edited article | ✏️ `[Source] Article updated:` with link, a title change if any, the number of changed/added/removed blocks and the sections they're in, plus an `.html` report: **Changes** (each changed block before/after with its formatting, removed words red, added words green, formatting changes yellow, a *Show in article* link), **Full article** (current version with changes marked) and **Previous version**. Images are embedded so the file also works offline / on phones |
| Deleted article | 🗑️ `[Source] Article removed:` with link |

Source is either `Ingress News` or `Support Center`.

| Event | Message |
|-------|---------|
| New calendar event | 🗓️ `[Ingress Events] New event:` with dates, location, internal ID, and a skipped-ID note if applicable |
| Changed calendar event | ✏️ `[Ingress Events] Event updated:` with `old → new` per changed field |
| Event removed before its end date | 🗑️ `[Ingress Events] Event removed before its end date:` |
| New merch product | 🛍️ `[Ingress Merch] New product:` with price and stock |
| Changed merch product | ✏️ / 📦 `[Ingress Merch] Product updated:` with `old → new` per changed field (📦 = stock only) |
| Merch product removed | 🗑️ `[Ingress Merch] Product removed:` |
| App versions accepted by the Ingress servers changed | 📲 `[Ingress Servers] App versions changed`: 🟢 a version newly accepted (a release is rolling out), ⛔ a version no longer accepted (forced upgrade), ↩️ an older version accepted again (forced upgrade rolled back), ⚠️ the newest version blocked again while older ones still work (new version pulled; it stays watched). Every change is appended to `server_history.jsonl` (one JSON object per line: UTC time, platform, version, event) (events: `baseline`, `accepted`, `accepted_older`, `forced`, `pulled`, `rollback`). Each platform is tracked on its own (Android-only bugfixes, a version skipped on one platform): events say "(Android only)", the title too if only one platform changed, and "Accepted now" lists each platform when they differ. Checks, per platform, the accepted versions and every known release above the oldest of them, the next likely releases (x.y.(z+1), x.(y+1).1 and x.(y+1).2) and the known release before the oldest accepted one, plus the App Store version, every minute; see [docs/client-upgrade-spec.md](docs/client-upgrade-spec.md) |
| New Betaspike admin build | 🚀 `[Betaspike] New version deployed` with `old → new` commit hash and build time (from [`/version`](https://betaspike.admin.ingress.com/version)) |
| Shop closed / reopened | 🔒 `[Ingress Merch] Shop closed` / 🔓 `[Ingress Merch] Shop reopened:` (while closed, the shop is only rechecked every 30 min) |

Recurring events (First Saturday, Second Sunday) moving to their next date and events leaving the calendar after they end are silent.

## Files

| File | Description |
|------|-------------|
| `checker.py` | Main script |
| `requirements.txt` | Python dependencies |
| `.env.example` | Credentials template |
| `.env` | Your credentials (gitignored) |
| `state.json` | Persisted article state (gitignored) |
| `debug/` | Raw HTML of the last 20 incomplete article fetches, with response headers (gitignored) |
