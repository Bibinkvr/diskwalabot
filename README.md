# DiskWala Relay

One Telegram user account reads allowed channels, contacts the two external converters and publishes through that account. A separate Telegram bot provides the private owner dashboard. No hosted database is needed.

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
3. Run `python app.py`. Open the dashboard bot on a second screen, send /start and press **Connect account • QR**. On your phone open Telegram → Settings → Devices → Link Desktop Device. Scan and approve only a QR you requested on your own trusted host. This grants the host a full user session. The account must match OWNER_ID. The bot attempts to delete the temporary image after approval or expiry. Request a fresh QR if it expires. Two-step passwords are entered only on the host. For a single screen, choose Local OTP with an interactive terminal or desktop. For a background VPS service requiring two-step verification, stop the service, run `python app.py --login` over private SSH, then restart. Never send login codes or passwords in chat.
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

Start the new TeraBox converter from the signed-in user account before resuming. Mixed posts are split by URL and published together after every link converts. Each provider uses only its configured bot.

## Upgrading from v4

Stop the old process. Keep .env and data/ private and in place. Copy the new project files including account.py. Run `python -m pip install -r requirements.txt` in the existing virtual environment. Confirm OWNER_ID matches the Telegram user session before restarting. A different saved account is blocked at startup.
