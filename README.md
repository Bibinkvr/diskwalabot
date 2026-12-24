# DiskWala Relay

Convert DiskWala and TeraBox links into DiskWala links and publish posts to their mapped Telegram channels.

| Channel | Required access |
|---|---|
| Source | Your signed-in account can read posts as a member. The bot does not need to join. |
| Destination | Add the dashboard bot as an admin with **Post Messages**. Your user account needs no posting rights. |

## Source to destination flow

```mermaid
flowchart TD
    A[Source A] -->|Route 1| Q[User account queues old and new posts]
    B[Source B] -->|Route 2| Q
    Q --> L{Link type}
    L -->|DiskWala| DW["@DW2DW_LinkConverterBot"]
    L -->|TeraBox| TB["@TB2DW_2_LinkConverterBot"]
    DW --> V{All links converted and verified?}
    TB --> V
    V -->|No| H[Retry or hold for review]
    V -->|Yes| S[Apply caption and posting schedule]
    S --> R{Bot publishes by route ID}
    R -->|Route 1| DA[Destination A]
    R -->|Route 2| DB[Destination B]
```

## Features

- Owner-only inline dashboard with independent channel routes
- Live posts, historical imports, albums and caption filters
- Scheduled publishing, daily limits, duplicate checks and restart recovery

## Quick start

From the repository folder on Linux with Python 3.12 installed, run

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
chmod 600 .env
```

1. Set `API_ID` and `API_HASH` from [Telegram](https://my.telegram.org/apps), `BOT_TOKEN` from [BotFather](https://t.me/BotFather) and `OWNER_ID` to your numeric Telegram ID.
2. Start both converter bots and run `python app.py`.
3. Tap **Connect account → Manage routes → Add route → All history + live**. For existing routes, tap **Manage routes → Scan all sources → Confirm**.

**Daily limit** — Each route defaults to **40 conversions per day**. Two routes can convert 80 posts in total. Use **Manage routes → Select route → Limits → Separate custom limits**. Counters reset at midnight in `Asia/Kolkata` by default. Protected posts are skipped.

**Privacy** — Single-link posts go to external converters in full by default. Set `FORWARD_POST=0` to send only URLs. Keep login codes and passwords out of chat.

[Full setup and dashboard guide](GUIDE.md)
