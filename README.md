# IngressNewsWatcher

A Python script that watches Ingress sources for changes and sends Telegram notifications:

- the [Ingress news blog](https://ingress.com/news) and the [Ingress Support Center](https://support.ingress.com): new, edited and removed articles
- the iOS App Store: new Ingress versions and revised release notes
- Google Play: staged rollouts starting, new versions available to everyone, revised release notes
- the Ingress servers: which app versions they accept, per platform (rollouts, forced upgrades, pulled versions, rollbacks)
- the [in-game events calendar](https://prod-ingress.ingress.com/plfe/events)
- the [Ingress merch shop](https://ingressmerch.myshopify.com)
- the [Betaspike admin backend](https://betaspike.admin.ingress.com/version): new deployments

It is meant to run every minute from cron.

## Features

- **Formatting-aware article snapshots**: bold, italics, underline, strikethrough, highlights, code, links, images, headings, lists and tables (including merged cells) are kept, so formatting-only edits are caught too
- **HTML edit reports**: an edited article comes with a standalone `.html` file showing each change before/after, the full current article with changes marked and the previous version; images are embedded so it also works offline and on phones
- **Two-tier news scan**: page 1 of the news listing every run (fast detection of new posts), all pages and deletion checks once an hour
- **False-alarm guards**: a page cut off mid-transfer is re-fetched, an apparent edit is confirmed by a second fetch a few seconds later, and pages without an article are skipped; both kinds of bad pages are dumped to `debug/`
- **Server version check** per platform with guessed next releases, confirmation of every change and a change history file for later charts (see below)
- **Optional Wayback Machine archiving** of new and edited articles, within the Save Page Now 2 limits
- **Shop back-off**: while the shop is closed (password page), it is only rechecked every 30 minutes
- **Stale-data guards**: older App Store versions and older Betaspike builds (from caching CDNs) are ignored
- Respects Telegram's rate limits (at most 1 message per second, automatic retry on 429); HTTP errors are logged with their status code
- A lock file prevents overlapping runs if one takes longer than a minute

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
Edit `.env` and fill in your Telegram bot token and chat ID. For a channel, prefix the chat ID with `-100` (e.g. `-1001234567890`). The archive.org keys are optional (see [Wayback Machine archiving](#wayback-machine-archiving)).

**4. Run once to build the initial state**
```bash
venv/bin/python checker.py
```
This crawls all pages and saves a `state.json` baseline. No notifications are sent on the first run.

**5. Schedule with cron (Linux/VPS)**
```cron
* * * * * cd /path/to/IngressNewsWatcher && venv/bin/python checker.py >> /var/log/ingressnewswatcher.log 2>&1
```

**6. Rotate the log (optional)**, e.g. `/etc/logrotate.d/ingressnewswatcher` to keep 7 days:
```
/var/log/ingressnewswatcher.log {
    daily
    rotate 7
    maxage 7
    compress
    delaycompress
    missingok
    notifempty
}
```

## Notifications

### Articles

| Event | Message |
|-------|---------|
| New article | 🆕 `[Source] New article:` with link (+ 🗄 Wayback Machine link if archiving is set up) |
| Edited article | ✏️ `[Source] Article updated:` with link, a title change if any, the number of changed/added/removed blocks and the sections they're in, plus the `.html` report: **Changes** (each changed block before/after, removed words red, added words green, formatting changes yellow, a *Show in article* link), **Full article** (current version with changes marked) and **Previous version**. Links to anchors in the same article jump within the report |
| Deleted article | 🗑️ `[Source] Article removed:` with link |
| Rate limited | ⚠️ `[Source]` note; the affected articles are retried next run |

Source is either `Ingress News` or `Support Center`. When the snapshot format changes in a script update, stored snapshots are re-taken silently on the next run instead of being reported as edits.

### App Store, Google Play and Ingress servers

| Event | Message |
|-------|---------|
| New iOS version on the App Store | 📱 `[Ingress iOS] New update available:` with version, date, store link, release notes and whether the Ingress servers already accept it (🟢 both platforms / 🟡 one platform only / ⏳ not yet). Long release notes come as a `.txt` file |
| Release notes revised | 📱 `[Ingress iOS] Release notes revised` with the new and the previous notes |
| Google Play update published, listing still shows the old version | 📱 `[Ingress Android] A Play Store update was published on …`: a staged rollout has probably started; with the publish time and the newer versions the servers already accept on Android |
| New version on Google Play | 📱 `[Ingress Android] vX is now available to everyone` (rollout finished) with publish time, since when it was rolling out, whether the servers accept it, and the release notes |
| Google Play release notes revised | 📱 `[Ingress Android] Release notes revised` with the new and the previous notes |
| Accepted app versions changed | 📲 `[Ingress Servers] App versions changed`, `New version pulled` or `Forced upgrade rolled back`, with one line per change and the versions accepted now (see below) |

**Google Play.** There is no public API and the rollout percentage is only visible to the developer. But the public listing (seen logged out) shows the version everyone gets, not one in a staged rollout, while its "Updated on" time moves as soon as a release is published. So "Updated on" changing with the same version means a staged rollout probably started, and a new version shown means it finished. The listing is checked every 10 minutes (the page is ~200 KB); the data is read from the page, so a layout change is logged, never reported as an update.

**Server version check.** The servers answer whether an app version must be upgraded (`client_upgrade`, see [docs/client-upgrade-spec.md](docs/client-upgrade-spec.md)). Every minute the script asks about a small set of versions on both Android and iOS:

- the versions accepted so far and every known release above the oldest of them (so a blocked version in a gap, or a pulled one, stays watched)
- the next likely releases from the newest known one: x.y.(z+1), x.(y+1).1 and x.(y+1).2 (releases start at .1; .2 covers a platform that skips .1; major releases aren't guessed)
- the known release just before the oldest accepted one (to notice a rollback)
- the current App Store version

Each platform is tracked on its own, since Android and iOS releases can differ (Android-only bugfixes, a version skipped on one platform). Possible lines:

| Line | Meaning |
|------|---------|
| 🟢 `vX is now accepted` | a new version is rolling out (also a pulled version released again) |
| 🟢 `vX is now accepted, although a newer version already is` | an older version newly accepted on a platform that already has a newer one |
| ⛔ `vX is no longer accepted: players on it must upgrade` | forced upgrade |
| ⚠️ `vX is no longer accepted, while older versions still are` | the newest version was pulled again; it stays watched |
| ↩️ `vX is accepted again` | a forced upgrade was rolled back |

Each line says `(Android and iOS)` or `(Android only)` / `(iOS only)`; the title says so too when only one platform changed, and "Accepted now" lists each platform separately when they differ. A change is only reported if a second request a few seconds later agrees, and a run with a failed request changes nothing. The first run saves a silent baseline and keeps looking until nothing new turns up.

Every server change, App Store release and Google Play rollout start / release is appended to `version_history.jsonl`, one JSON object per line, for later charts:
```json
{"time": "2026-12-19T09:29:19+00:00", "platform": "Android", "version": "3.20.1", "event": "pulled"}
```
Server events: `baseline` (versions found on the first run), `accepted`, `accepted_older`, `forced`, `pulled`, `rollback`. Store events: `app_store_released`, `play_rollout_started` (version: the newest version the servers accept on Android, if any) and `play_released`; these also have a `published` time from the store. Times are UTC.

### Events, shop and Betaspike

| Event | Message |
|-------|---------|
| New calendar event | 🗓️ `[Ingress Events] New event:` with dates, location, internal ID, and a note on skipped internal event IDs if any |
| Changed calendar event | ✏️ `[Ingress Events] Event updated:` with `old → new` per changed field |
| Event removed before its end date | 🗑️ `[Ingress Events] Event removed before its end date:` |
| New merch product | 🛍️ `[Ingress Merch] New product:` with price and stock |
| Changed merch product | ✏️ / 📦 `[Ingress Merch] Product updated:` with `old → new` per changed field (📦 = stock only) |
| Merch product removed | 🗑️ `[Ingress Merch] Product removed:` |
| Shop closed / reopened | 🔒 `[Ingress Merch] Shop closed` / 🔓 `[Ingress Merch] Shop reopened:` |
| New Betaspike admin build | 🚀 `[Betaspike] New version deployed` with `old → new` commit hash and build time |

Recurring events (First Saturday, Second Sunday) moving to their next date and events leaving the calendar after they end are silent.

## Wayback Machine archiving

To also save each new or edited article in the Wayback Machine, put archive.org API keys ([get them here](https://archive.org/account/s3.php)) into `.env` as `ARCHIVE_ORG_ACCESS_KEY` / `ARCHIVE_ORG_SECRET_KEY`. Without keys, archiving is skipped (anonymous Save Page Now requests are refused from most server IPs, and some server IPs are blocked by web.archive.org altogether).

Submissions follow the Save Page Now 2 limits: they are queued in `state.json` and sent at most 3 per run, 10 s apart (SPN2 allows 7/min); each URL at most 4 times a day (SPN2 allows 5) and never twice within 10 minutes; `429` and busy errors back off exponentially (honouring `Retry-After`) and a URL is given up after 6 such failures; job results are checked on later runs and failures logged.

## Tests

Offline tests with faked network responses, no credentials needed:
```bash
for t in test_*.py; do python $t; done
```
Each prints `ok` when it passes.

## Files

| File | Description |
|------|-------------|
| `checker.py` | Main script |
| `requirements.txt` | Python dependencies |
| `.env.example` | Credentials template |
| `.env` | Your credentials (gitignored) |
| `state.json` | Snapshots and state of every source, plus the archive queue (gitignored) |
| `version_history.jsonl` | Timeline of server-accepted app versions and store releases (gitignored) |
| `debug/` | Raw HTML and response headers of the last 20 incomplete or article-less page fetches (gitignored) |
| `.lock` | Lock file against overlapping runs (gitignored) |
| `docs/client-upgrade-spec.md` | Notes on the `client_upgrade` server endpoint |
| `test_*.py` | Offline tests |
