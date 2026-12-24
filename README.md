# DiskWala Relay • v7

Manage authorized Telegram channels from a private, owner-only dashboard. The user account reads sources, contacts the selected DiskWala and TeraBox converters, and posts verified results. SQLite stores the queue, schedules and preferences. The admin bot controls the worker.

## Upgrading from v6

Stop the old process and back up the complete data directory and .env privately. Pull the updated files and run `python -m pip install -r requirements.txt` inside your existing virtual environment. Start one process in the same directory. The first start adds database fields without resetting history or the live cursor. Use /start for a fresh dashboard. Previous queue totals remain available. Daily conversion and publication counters begin at zero after the upgrade. Restore the backup before rolling back to older code.

## Inline dashboard

| Open | What you can do |
|---|---|
| Connect account | Approve a QR, use local login, reconnect, or confirm logout. Pause first if a worker is busy. |
| Manage routes | Add one source and destination, import pairs, list channel IDs, export pairs, or open a route. |
| Connections | Check scan errors and cursors. Open a route and choose Check connection to fetch titles and check access. |
| Statistics | Compare daily conversion and send counts against limits. Reset reporting totals independently of daily usage. |
| All queues | Browse pending, cached, held and sent jobs. Check the destination before retrying uncertain deliveries. |
| Convert all now | Prepare eligible pending posts before their posting time. Daily caps still apply. Stop preconversion from the main screen. |
| Daily limits | Prepare jobs ahead of schedule on routes with a conversion cap. Normal scheduled publishing continues elsewhere. |
| Bulk limits / Posting time | Apply settings to every existing route. New routes retain the ordinary defaults. |
| Global config | Manage shared headers, footers, text removal, trusted converter pools and maintenance. |
| Owner tools | Manage separate clone processes, review connections, or maintain the database. |

Open a route to switch monitoring, preconversion or instant publishing on and off. **Instant send bypasses both posting windows and intervals** while honoring quotas. The Instant interval preset retains a five-second delay. Convert queue now prepares jobs for that route until the pending work drains. A cached post reuses the source media with the saved converted caption. The worker rechecks source URLs before delivery. A changed or missing source is held or retired. Pausing does not recall an outgoing Telegram request.

Time windows accept 24-hour times such as `22:00-06:00`. For exact slots choose Custom interval / slots. Daily limits reset at local midnight in TIMEZONE. Each converted post counts once, including multi-link posts. Shared source caps sum conversion counts across that source’s current routes. A limit of 0 disables the cap. Limits count posts, not external API calls. Converter errors and Telegram flood waits can delay processing. A matched storage-full error pauses the worker until the owner resolves it and taps Reset.

The home, statistics, monitor, progress and queue screens refresh every 30 seconds for up to ten minutes after opening by button. New actions stop that refresh. Input prompts expire after five minutes. Sensitive confirmations expire after 60 seconds. Maintenance requires a paused, idle relay. Clearing pending jobs preserves deduplication records. Resetting the database removes routes, job records, limits and filters, leaving the login and clone profiles intact. A later history scan after a database reset may republish old posts.

### Bulk route input

Send up to 30 rows in one message. The third column is an optional starting message ID. Existing pairs are reused. Supplying a starting ID requests a new history scan.

```text
@sourceOne @destinationOne
-1001234567890 -1009876543210 150
```

Other command shortcuts include `/list_chats`, `/add_filter global text`, `/add_filter 1 text` and `/set_limit 1 100 50`. Removal filters apply to ordinary caption text, preserving URLs. Use a single dash to clear a header or footer.

### Converter pools

Choose Converter bots → provider → Add or Replace. Verify usernames before confirming. Dashboard overrides take precedence over .env until Defaults is selected. The starred bot starts the rotation. Invalid or inaccessible bot names can fall through to the next entry. A timeout uses the retry schedule. Flood waits apply across the entire worker.

### Private clone profiles

From the primary dashboard choose Owner tools → Manage clones → Create profile. Send only a short name. Fill in `data/clones/NAME/.env` privately on the host using a distinct bot token and that instance's owner ID, API ID and API hash. Refresh and tap Start. Each child uses its own account login, queue, limits and working directory. Enabled profiles restart with the primary process. Stop disables automatic startup. Remove archives credentials as .env.disabled and keeps data. Profiles share the same host OS user. Use separate hosts or OS accounts for mutually untrusted operators.

### Session protection

By default existing Telethon session files keep working. To use optional encrypted session storage, generate a private key on the host with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` and set SESSION_KEY in the private environment. Stop the worker, move any existing account.session and its sidecars to a protected backup and sign in again. Keep the key separate from data backups. Losing the key prevents reuse of account.enc. This option protects the saved user session only. The queue contains private URLs and captions. Protect the entire data directory. A per-directory process lock prevents concurrent workers.

## First launch

Use Python 3.12 on a private computer or VPS. From the extracted relay folder on Linux run

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
```

On Windows PowerShell use `py -3.12 -m venv .venv`, then `.\.venv\Scripts\Activate.ps1`, `python -m pip install -r requirements.txt` and `Copy-Item .env.example .env`.

1. Set API_ID and API_HASH from https://my.telegram.org/apps, BOT_TOKEN from @BotFather and OWNER_ID to your personal numeric Telegram ID. Keep these local. Set LOGIN_UI=desktop for local Tk input dialogs with OK buttons on Windows or Linux with a graphical display and Tk installed.
2. In your user account open @DW2DW_LinkConverterBot and @TB2DW_2_LinkConverterBot. Start each and complete any DiskWala account setup they require. Verify the linked account with your own test files.
3. Run `python app.py`. Open the dashboard bot on a second screen, send /start and press **Connect account** and choose **Connect account • QR**. On your phone open Telegram → Settings → Devices → Link Desktop Device. Scan and approve only a QR you requested on your own trusted host. This grants the host a full user session. The account must match OWNER_ID. The bot attempts to delete the temporary image after approval or expiry. Request a fresh QR if it expires. Two-step passwords are entered only on the host. For a single screen, choose Local OTP with an interactive terminal or desktop. For a background VPS service requiring two-step verification, stop the service, run `python app.py --login` over private SSH, then restart. Never send login codes or passwords in chat.
4. Use one process per data directory. Keep the process running. The session persists in data/account.session and the queue in data/routes.db. Protect the entire directory like your account password. Revoke the session from Telegram Devices if exposed.
5. For continuous Linux operation after interactive login, run `pm2 start .venv/bin/python --name diskwala-relay --interpreter none -- app.py` from this directory if PM2 is installed. Stop any foreground instance first.

## Private dashboard

Send each command separately. Replace example names and IDs. Use joined private channel IDs beginning with -100 or public @names. Grant the user account posting rights in each destination. Protected channels are excluded. Only redistribute authorized posts.

| Command | Effect |
|---|---|
| /add @sourceA @targetA new | Start after the current newest message |
| /add -1001234567890 @targetB all | Scan from the oldest post and continue with new ones |
| /add @sourceA @targetC new | Independent second destination |
| /pause 1 or /resume 1 | Stop or restart route 1 |
| /history 1 | Rescan old posts, keeping existing job records |
| /schedule 1 120 | Wait at least 120 seconds between publications |
| /schedule 1 09:00,18:30 | Start processing one queued post per slot in Asia/Kolkata by default |
| /header 1 Today's files | Set a plain text heading |
| /footer 1 Join @mychannel | Set a footer. Use a single dash to clear either field |
| /retry 42 or /skip 42 | Resolve a held job using its job ID |

Routes are enabled immediately. Default spacing is 30 seconds after a successful send. Use new on an empty test channel to set templates before posting. Daily slots allow a minute to begin conversion. Busy workers may miss slots and conversion can finish later. A single worker rotates among eligible sources. Long conversions delay scanning. Scans catch up in batches of 100, with a 12-second settling delay for albums. Job identity uses route and source post or album ID. Reposted URLs in different messages count as different jobs.

## What leaves the account

By default a single post with one recognized link is forwarded intact to its converter, including any original caption, media and attribution. Set FORWARD_POST=0 before launch for URL-only requests. Albums and multi-link posts always send each distinct recognized URL separately. DiskWala and TeraBox go to their respective bots. Posts without recognized links are ignored. Supported hosts are listed in core.py. No semantic advertising filter is applied to posts containing supported links.

The destination receives original supported media with a rebuilt caption, or a text post containing the header, converted URLs and footer. For a single forwarded post, the relay prefers the verified reply’s photo or document. It keeps matching plain-text caption lines such as the post number and Malayalam title, plus the converted link and short label. Backup headings, Telegram invites and buttons are omitted. Albums, mixed posts and URL-only mode keep the links-only caption. Both terasharefile.com/s/ and www.diskwala.com/app/ are recognized. If a previous version skipped terasharefile.com posts, use /history ROUTE_ID once to rescan. This also queues other eligible unseen history. The relay prefers a direct reply containing one distinct DiskWala URL. For DiskWala inputs the URL path must change. If DW2DW sends a standalone message, a forwarded single post can also match by identical Telegram photo or document ID and identical first nonempty caption line (whitespace normalized, at least six letters or digits). Only newer messages in the same bot chat qualify. This is a heuristic. Avoid concurrent manual conversions and reused media with identical titles. If the bot reuploads media under a new ID, a direct reply is required. TeraBox always requires a direct reply. Edits are checked until TIMEOUT seconds. Unmatched responses, unsupported domains, unchanged URLs and incomplete conversions are held. The script cannot independently confirm file identity or ownership of a returned link.

## Trial before large imports

Run `python -m unittest -v` for offline tests. Use two empty test destinations and a separate source for each. Send a DiskWala sample to one source and a TeraBox sample to the other. Check both converter chats, mapped destinations, account attribution and file contents. Try an album and restart before enabling history. If Held jobs shows NoVerifiedReply, inspect the converter chat for setup, limits, missing reply threading or a different URL domain. Check the destination before retrying a review job because a disrupted send may have succeeded. No automatic raw fallback is used.

## Upgrading to the second TeraBox converter

Stop the old process. Keep your existing data directory and .env. Replace the Python files, then update the two settings in .env before restarting. Existing environment variables take precedence over .env.

```dotenv
DW_BOT=DW2DW_LinkConverterBot
TB_BOT=TB2DW_2_LinkConverterBot
```

Start the new TeraBox converter from the signed-in user account before resuming. Mixed posts are split by URL and published together after every link converts. Each provider uses only its own configured pool.

## Upgrading from v4

Stop the old process. Keep .env and data/ private and in place. Copy the new project files including account.py. Run `python -m pip install -r requirements.txt` in the existing virtual environment. Confirm OWNER_ID matches the Telegram user session before restarting. A different saved account is blocked at startup.

## v6 • Large channels and live priority

Stop the old worker and back up the entire private data directory first. Update the code, keep your existing .env and data directory, then restart one worker. The schema upgrades automatically. Existing jobs remain in the history queue. The first scan of each upgraded route snapshots unseen messages as history and monitors subsequent messages as live. Rollback requires restoring the backup.

To process everything, send `/add @source @destination all`. For a bounded import, use `/add @source @destination new` followed by `/history 1 100 2600` with your actual route and message IDs. IDs are the final numbers of Telegram post links. Both ends are included. Deleted IDs leave gaps. Select complete albums because a boundary that cuts an adjacent album excludes it.

| Dashboard command | Result |
|---|---|
| /progress 1 | Show ID coverage, scanned and ignored groups, publication ratio and states for the current range. Includes refresh, retry, interval and stop buttons. |
| /hpause 1 | Pause history discovery and delivery while live processing continues |
| /hresume 1 | Resume history |
| /hstop 1 confirm | Stop pending history for this route. A later history scan can requeue stopped jobs. |
| /history 1 | Rescan through the live cursor, retaining delivery records |
| /history 1 100 2600 | Set a new historical scan range. Already queued jobs outside the range remain unless you stop history first. |
| /retryfailed 1 | Reset all failed conversions on this route, excluding uncertain deliveries |
| /schedule 1 60 | Apply a 60-second interval to both queues |

A scan reads up to 100 live and 100 historical messages per route. The worker gives live posts the next available slot, reserving one turn for eligible history after four live attempts. Conversion already in progress is never interrupted. Schedules, converter latency and Telegram flood waits still apply. Scan percentage measures the ID range covered, while publication percentage uses eligible jobs discovered in the selected range. A completed scan can still have pending deliveries.

Transient conversion failures retry after 60, 120 and 240 seconds at the earliest. Check Held jobs after retries run out. A delivery timeout goes to review immediately. Check the destination before using /retry JOB or /skip JOB. Missing source posts or incomplete albums are retired before processing. In addition, a rolling audit checks up to 100 indexed source message IDs per enabled route about every five minutes. Missing posts retain their deduplication record. No destination posts are deleted. The audit does not monitor manual deletions at the destination.

### Multiple converter bots

The existing single-bot settings still work. To enable rotation, set DW_BOTS or TB_BOTS in .env to comma-separated usernames for that provider, then restart. For example, if both converters are configured for your account, use `TB_BOTS=TB2DW_2_LinkConverterBot,TB2DW_LinkConverterBot`. Use only trusted bots since each may receive the original post. Start each bot and verify its linked account before adding it. Round-robin positions persist separately per provider. Telegram flood waits pause the worker across all bots.
