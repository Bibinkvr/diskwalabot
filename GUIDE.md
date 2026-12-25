# DiskWala Relay guide

[Back to README](README.md)

Manage authorized Telegram channels from a private, owner-only dashboard. The user account reads sources, contacts the selected DiskWala and TeraBox converters, and uses the dashboard bot for publishing by default. SQLite stores the queue, schedules and preferences. The admin bot controls the worker.

[First launch](#first-launch) · [Features](#features) · [Conversion flow](#conversion-flow) · [Live and historical posts](#live-and-historical-posts) · [Inline dashboard](#inline-dashboard) · [Button paths](#button-paths)

## Source scanning and destination permissions

For existing routes select **Manage routes → Scan all sources → Confirm**. This restarts history discovery for enabled routes with history unpaused. Existing delivery records prevent repeat sends. New bulk imports start from the oldest accessible post unless a start ID is supplied. Live monitoring continues while older posts are queued.

Each route defaults to **40 successful conversions per day**. A route at its limit keeps scanning while other routes continue converting. Two routes can each convert 40 posts, even from the same source, unless you explicitly enable a shared source cap. To set different limits, open **Manage routes → Select route → Limits → Separate custom limits**. Enter the conversion limit, tap **Next number**, enter the posting limit and tap **Apply**. Zero disables that individual limit. The upgrade preserves existing nonzero limits and usage counts. Routes that relied on the old global cap receive a limit of 40 each. Independent destination jobs count separately. Albums and mixed posts count once per route. Retries and multi-link posts can involve more than 40 converter requests. Cached results can still publish after the cap. Lower route limits, flood waits and scheduling may reduce throughput. At 40 per day, 2,000 eligible jobs require at least 50 daily allowances. The counter survives restarts and resets at midnight in TIMEZONE.

The bot publishes text and uploads permitted media under its own identity. The worker temporarily stages one attachment at a time on disk and cleans it up after upload. Allow sufficient free disk space. Posting in a channel may display the channel name. No fallback sends through the member account. If **BotAccessRequired** appears, grant the bot the required rights and re-enable the route. Individual protected posts are marked **protected**. A route whose source enables content protection is paused. Ask the source owner for permission to share.

## Features

| Feature | How it works |
|---|---|
| Automatic link detection | Finds supported URLs in text, captions, embedded links and URL buttons. Posts without a recognized link are skipped. |
| Two conversion paths | DiskWala and TeraBox use separate [converter pools](#converter-pools). A mixed post waits for all its links to convert before publishing. |
| Independent routes | Each source keeps its own queue records. A named group shares its schedule, filters and limits. One source can feed multiple destinations. |
| Live monitoring and backfill | Scan new posts while importing older posts from a selected ID, an inclusive range or the full history. Pause history independently. |
| Media and captions | Supports photos, videos, documents and albums. Keep matching caption lines on single forwarded posts, add headers and footers, or remove selected text. [See what gets shared](#what-leaves-the-account). |
| Scheduled publishing | Prepare conversions ahead of time, then publish at fixed intervals or daily slots. Posting windows can cross midnight. |
| Quotas and rotation | Set daily conversion and publishing limits per route, share a conversion cap across a source, and rotate among eligible sources and converter bots. |
| Recovery and duplicate checks | SQLite saves scan positions, converted results and delivery states. Rescanning the same post or album on the same route preserves its delivery record. |
| Owner controls | Use inline channel pickers, numeric keypads, queue review, connection checks, statistics, [clone profiles](#private-clone-profiles) and [session protection](#session-protection). |

## Grouped routes and Auto-Pilot

1. Open **Manage routes → Sources** and register each readable source. Register bot destinations under **Destinations**. Select **Bot →** beside a saved source, then choose a destination. This creates a paused route that includes history. Existing routes can also serve as the primary route.
2. Pause the relay and let active jobs finish. Open **Manage routes → your route → Route settings & sources**. Choose **Rename** and **Edit sources**. Add saved sources or attach standalone routes to the same destination. Each new source imports history. Existing sources keep their cursors, jobs and delivery records.
3. Use **Capacity** to choose 1–40 prepared posts. **Auto-Pilot** fills available slots before posting time. It starts off on existing routes. Turn it on and enable the route, then resume the relay. The normal schedule still applies to delivery. A full prepared queue stops advance conversion while scanning continues. The default daily conversion budget is 40 for the entire group.
4. Check **Prepared queue** for source names and message IDs in preparation order. The home screen estimates the next posting slot. Actual delivery depends on eligible work, permissions, quotas and Telegram cooldowns.

The converter takes one eligible post per source in rotation. It skips empty and paused sources. Each group has independent scanning and publishing tasks. Conversion requests share a lock so one converter conversation finishes before another starts. Different destinations can publish concurrently.

Removing a source keeps its jobs on a paused standalone route. Removing the primary source promotes another enabled source. Conversions and sends already used still count toward today's group budget. A stopped or paused history scan can delay its own prepared posts. Review held jobs if they occupy queue space.

**Fetch by link** accepts a public or private Telegram post URL from a configured source. For example, send `https://t.me/example/123 10` for up to ten eligible posts from ID 123. A bounded request checks up to 1,000 messages, accepts counts of 1–40 and leaves existing cursors intact. Without a count, a new history scan begins at that ID and continues through the current latest post.

**Publishing identity** defaults to the dashboard bot. To post through your signed-in account, select **Publisher → Confirm** in route settings, or register a **User destination** and choose **User →** when creating a paused route. This applies to the entire group, including prepared posts. The selected sender must have posting permission. A permission failure never switches identities automatically.

The relay stores account-specific Telegram peer details in the local database and refreshes them on startup. Protect the database with the same care as session files. For single forwarded posts it stores verified reply IDs, including matching photo or document album members. If scheduled media disappears or changes identity, the job is held. Unrelated replies are excluded.

Before upgrading, stop the process and back up the data directory. The schema upgrades on startup. Existing routes keep their schedules and remain independent until grouped.

## Conversion flow

The dashboard bot accepts your settings. Your signed-in Telegram user account reads channels, contacts converters and passes approved results to the dashboard bot for publishing. Only use channels and content you have permission to share.

```mermaid
flowchart TD
    A["Source post or album"] --> B{"New for this route?"}
    B -->|No| C["Skip duplicate"]
    B -->|Yes| D{"Supported links?"}
    D -->|No| E["Ignore post"]
    D -->|Yes| F["Queue post with route ID"]
    F --> G{"For each distinct link"}
    G -->|DiskWala| H["@DW2DW_LinkConverterBot"]
    G -->|TeraBox| I["@TB2DW_2_LinkConverterBot"]
    H --> J{"All results matched and valid?"}
    I --> J
    J -->|No| K["Retry eligible failures or hold for review"]
    J -->|Yes| L["Save converted caption and URLs"]
    L --> M["Check schedule, quota and route status"]
    M --> N["Publish to the mapped destination"]
    N --> O{"Delivery confirmed?"}
    O -->|Yes| P["Mark sent"]
    O -->|Uncertain| Q["Review before resending"]
```

**Example.** Route 1 connects Source A to Destination A. Route 2 connects Source B to Destination B. If a post in Source A has one TeraBox link and one DiskWala link, the relay sends each URL to its own converter. It combines the two verified results into one post for Destination A. A missing result holds the post. The relay never substitutes the original link or sends the post to Destination B.

> By default, a single post with one recognized URL goes to the external converter in full, including its media and caption. Set `FORWARD_POST=0` for URL-only requests. Albums and multi-link posts always use URL-only requests.

## Live and historical posts

```mermaid
flowchart TD
    A["Enable a route"] --> B["Save the latest source ID"]
    B --> C["Monitor newer IDs"]
    B --> D{"Import older posts?"}
    D -->|Yes| E["Scan selected IDs oldest first"]
    D -->|No| F["Leave history idle"]
    C --> G["Live queue"]
    E --> H["History queue"]
    G --> I{"Next eligible turn"}
    H --> I
    I -->|Live preferred| J["Process a live post"]
    I -->|After four live attempts or when live is idle| K["Process a history post"]
    J --> L["Continue through conversion and publishing"]
    K --> L
```

### Example for 2,500 older posts

1. Open **Manage routes → Add route**. Choose the source and destination, then select **All history + live**. For a limited import, choose **Live only** and use **Old posts → Choose ID range** instead.
2. Open **Manage routes → your route → Old posts**. The worker reads up to 100 messages per history batch. A continuous run of 2,500 individual messages takes at least 25 history batches. Albums, gaps and unsupported links affect the number of jobs.
3. Check both percentages. **Scan** measures the message ID range covered. **Published** measures completed deliveries among discovered historical jobs in the range. A 100% scan can still have pending conversions.
4. Use **Pause history** to let live posts continue. **Resume history** uses the saved position. A worker restart also preserves progress.
5. Open **All queues → Held** to inspect failures. Confirm whether an uncertain delivery reached its destination before selecting **Retry** or **Skip**.

## Upgrading from v6 or v7

Stop the old process and back up the complete data directory and .env privately. Pull the updated files and run `python -m pip install -r requirements.txt` inside your existing virtual environment. Start one process in the same directory. The first start adds database fields without resetting history or the live cursor. Tap Start or send any message outside a prompt to reopen the dashboard. Previous queue totals remain available. Daily conversion and publication counters begin at zero after the upgrade. Restore the backup before rolling back to older code.

## Inline dashboard

| Open | What you can do |
|---|---|
| Connect account | Approve a QR, use local login, reconnect, or confirm logout. Pause first if a worker is busy. |
| Manage routes | Add one source and destination, import pairs, list channel IDs, export pairs, or open a route. |
| Connections | Check scan errors and cursors. Open a route and choose Check connection to fetch titles and check access. |
| Statistics | Compare daily conversion and send counts against limits. Reset reporting totals independently of daily usage. |
| All queues | Browse pending, cached, held, sent, skipped and duplicate jobs. Deleted shows missing source posts. Check the destination before retrying uncertain deliveries. |
| Convert all now | Prepare eligible pending posts before their posting time. Daily caps still apply. Stop preconversion from the main screen. |
| Convert to limits | Prepare jobs ahead of schedule on routes with a conversion cap. Normal scheduled publishing continues elsewhere. |
| Bulk limits / Posting time | Apply settings to every existing route. New routes retain the ordinary defaults. |
| Global config | Manage shared headers, footers, text removal, trusted converter pools and maintenance. |
| Owner tools | Manage separate clone processes, review connections, or maintain the database. |

Open a route to switch monitoring, preconversion or instant publishing on and off. **Instant send bypasses both posting windows and intervals** while honoring quotas. The Instant interval preset retains a five-second delay. Convert queue now prepares jobs for that route until the pending work drains. A cached post reloads verified converter media when available or uses the original media selected during conversion. The worker rechecks source URLs before delivery. A changed or missing source is held or retired. Pausing does not recall an outgoing Telegram request.

Time windows accept 24-hour times such as `22:00-06:00`. For exact slots choose Custom interval / slots. Daily limits reset at local midnight in TIMEZONE. Each converted post counts once, including multi-link posts. Shared source caps sum conversion counts across that source’s current routes. A limit of 0 disables the cap. Limits count posts, not external API calls. Converter errors and Telegram flood waits can delay processing. A matched storage-full error pauses the worker until the owner resolves it and taps Reset.

The home, statistics, monitor, progress and queue screens refresh every 30 seconds for up to ten minutes after opening by button. New actions stop that refresh. Input prompts expire after five minutes. Sensitive confirmations expire after 60 seconds. Maintenance requires a paused, idle relay. Clearing pending jobs preserves deduplication records. Resetting the database removes routes, job records, limits and filters, leaving the login and clone profiles intact. A later history scan after a database reset may republish old posts.

### Bulk route input

Send up to 30 rows in one message. The third column is an optional starting message ID. Existing pairs are reused. Supplying a starting ID requests a new history scan.

```text
@sourceOne @destinationOne
-1001234567890 -1009876543210 150
```

All management actions start from inline buttons. Typed slash commands open the dashboard without changing settings. Use **Close → Open dashboard** to return later. Enter text only when the bot prompts you for a value such as a custom caption, removal phrase, bot name or bulk list. Prompts expire after five minutes.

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
3. Run `python app.py`. Open the dashboard bot on a second screen, tap Start and press **Connect account** and choose **Connect account • QR**. On your phone open Telegram → Settings → Devices → Link Desktop Device. Scan and approve only a QR you requested on your own trusted host. This grants the host a full user session. The account must match OWNER_ID. The bot attempts to delete the temporary image after approval or expiry. Request a fresh QR if it expires. Two-step passwords are entered only on the host. Local OTP appears only with an interactive terminal or desktop. For a background VPS service requiring two-step verification, stop the service, run `python app.py --login` over private SSH, then restart. Never send login codes or passwords in chat.
4. Use one process per data directory. Keep the process running. The session persists in data/account.session and the queue in data/routes.db. Protect the entire directory like your account password. Revoke the session from Telegram Devices if exposed.
5. For continuous Linux operation after interactive login, run `pm2 start .venv/bin/python --name diskwala-relay --interpreter none -- app.py` from this directory if PM2 is installed. Stop any foreground instance first.

## Button paths

Open **Manage routes → Add route → Choose from my channels**. Select the source and destination. You can also send a public username or a numeric channel ID at either prompt. The user account needs only member read access to sources. The dashboard bot needs destination admin rights with Post Messages. The user account need not administer the destination. If it is absent from the picker, enter its @name or numeric ID. Protected sources are excluded.

| Task | Buttons |
|---|---|
| Monitor only new posts | Add route → Live only |
| Include the entire backlog | Add route → All history + live |
| Begin at a specific message | Add route → Start at ID → digits → Apply |
| See channel IDs | Manage routes → Channel IDs |
| Pause or enable a route | Manage routes → select a route → Pause route or Enable route |
| Schedule daily slots | Route → Time & interval → Custom interval / slots → 09:00,18:30 → Apply |
| Set daily caps | Route → Limits → Separate custom limits → conversion count → Next number → posting count → Apply |
| Change or clear captions | Route → Filters & caption → Edit or Clear header or footer |
| Add a removal phrase | Filters & caption → Removal text |
| Review a failed delivery | All queues → Held → Retry or Skip → Confirm |

Routes are enabled immediately. Default spacing is 30 seconds after a successful send. Use new on an empty test channel to set templates before posting. Daily slots allow a minute to begin conversion. Busy workers may miss slots and conversion can finish later. A single worker rotates among eligible sources. Long conversions delay scanning. Scans catch up in batches of 100, with a 12-second settling delay for albums. Job identity uses route and source post or album ID. Reposted URLs in different messages count as different jobs.

## What leaves the account

By default a single post with one recognized link is forwarded intact to its converter, including any original caption, media and attribution. Set FORWARD_POST=0 before launch for URL-only requests. Albums and multi-link posts always send each distinct recognized URL separately. DiskWala and TeraBox go to their respective bots. Posts without recognized links are ignored. Supported hosts are listed in core.py. No semantic advertising filter is applied to posts containing supported links.

The destination receives original supported media with a rebuilt caption, or a text post containing the header, converted URLs and footer. For a single forwarded post, the relay prefers the verified reply’s photo or document. It keeps matching plain-text caption lines such as the post number and Malayalam title, plus the converted link and short label. Backup headings, Telegram invites and buttons are omitted. Albums, mixed posts and URL-only mode keep the links-only caption. Both terasharefile.com/s/ and www.diskwala.com/app/ are recognized. If a previous version skipped terasharefile.com posts, select Old posts → Scan all → Confirm once to rescan. This also queues other eligible unseen history. The relay prefers a direct reply containing one distinct DiskWala URL. For DiskWala inputs the URL path must change. If DW2DW sends a standalone message, a forwarded single post can also match by identical Telegram photo or document ID and identical first nonempty caption line (whitespace normalized, at least six letters or digits). Only newer messages in the same bot chat qualify. This is a heuristic. Avoid concurrent manual conversions and reused media with identical titles. If the bot reuploads media under a new ID, a direct reply is required. TeraBox always requires a direct reply. Edits are checked until TIMEOUT seconds. Unmatched responses, unsupported domains, unchanged URLs and incomplete conversions are held. The script cannot independently confirm file identity or ownership of a returned link.

## Trial before large imports

Run `python -m unittest -v` for offline tests. Use two empty test destinations and a separate source for each. Send a DiskWala sample to one source and a TeraBox sample to the other. Check both converter chats, mapped destinations, account attribution and file contents. Try an album and restart before enabling history. If All queues → Held shows NoVerifiedReply, inspect the converter chat for setup, limits, missing reply threading or a different URL domain. Check the destination before retrying a review job because a disrupted send may have succeeded. No automatic raw fallback is used.

## Upgrading to the second TeraBox converter

Stop the old process. Keep your existing data directory and .env. Replace the Python files, then update the two settings in .env before restarting. Existing environment variables take precedence over .env.

```dotenv
DW_BOT=DW2DW_LinkConverterBot
TB_BOT=TB2DW_2_LinkConverterBot
```

Start the new TeraBox converter from the signed-in user account before resuming. Mixed posts are split by URL and published together after every link converts. Each provider uses only its own configured pool.

## Upgrading from v4

Stop the old process. Keep .env and data/ private and in place. Copy the new project files including account.py. Run `python -m pip install -r requirements.txt` in the existing virtual environment. Confirm OWNER_ID matches the Telegram user session before restarting. A different saved account is blocked at startup.

## Large channels and live priority

Select **Manage routes → route → Old posts** for progress, history controls and retries. To import a specific range only, start with Live only, then select Choose ID range. Enter the first message ID, tap Next number, enter the last ID and tap Apply. Both bounds are included. Deleted IDs leave gaps. Choose whole albums. A new scan range keeps pending work from earlier scans unless you stop history first.

| Button | Result |
|---|---|
| Refresh | Recalculate scan and publishing progress |
| Pause history / Resume history | Control historical work while live monitoring continues |
| Stop → Confirm | Stop pending history. Resume history restores the scan position and stopped jobs. |
| Scan all → Confirm | Rescan through the live cursor while retaining delivery records |
| Retry failed | Reset failed conversions on the route, excluding uncertain deliveries |

A scan reads up to 100 live and 100 historical messages per route. The worker gives live posts the next available slot, reserving one turn for eligible history after four live attempts. Conversion already in progress is never interrupted. Schedules, converter latency and Telegram flood waits still apply. Scan percentage measures the ID range covered, while publication percentage uses eligible jobs discovered in the selected range. A completed scan can still have pending deliveries.

Transient conversion failures retry after 60, 120 and 240 seconds at the earliest. Check All queues → Held after retries run out. A delivery timeout goes to review immediately. Check the destination before selecting Retry or Skip. Missing source posts or incomplete albums are retired before processing. In addition, a rolling audit checks up to 100 indexed source message IDs per enabled route about every five minutes. Missing posts retain their deduplication record. No destination posts are deleted. The audit does not monitor manual deletions at the destination.

### Multiple converter bots

The existing single-bot settings still work. To enable rotation, set DW_BOTS or TB_BOTS in .env to comma-separated usernames for that provider, then restart. For example, if both converters are configured for your account, use `TB_BOTS=TB2DW_2_LinkConverterBot,TB2DW_LinkConverterBot`. Use only trusted bots since each may receive the original post. Start each bot and verify its linked account before adding it. Round-robin positions persist separately per provider. Telegram flood waits pause the worker across all bots.


## Duplicate prevention

The relay checks source links before conversion and verified DiskWala links before saving results. It ignores common tracking parameters, www, protocol and trailing slashes. Different destinations have independent records. Mixed posts keep only fresh links. Fully duplicate jobs consume no new daily allowance, although two different source links can require converter requests to discover a matching result.

Use **All queues → Duplicates → Recheck** after clearing or skipping an earlier unsent job. Rechecking still respects the index. Uncertain sends stay held for review. Confirm the destination before manually retrying. Removing a route retains fingerprints for sent and uncertain deliveries. A full database reset clears them.

The index starts with jobs processed after upgrade. Older completed jobs retain message and album protection, but their links cannot be recovered from cleared payloads. Deleting a Telegram destination post does not automatically clear its fingerprint.
