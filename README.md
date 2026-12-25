# DiskWala Relay

Convert DiskWala and TeraBox links into DiskWala links and publish posts to their mapped Telegram channels.

| Channel | Required access |
|---|---|
| Source | Your signed-in account can read posts as a member. The bot does not need to join. |
| Destination | Give the dashboard bot **Post Messages** by default. Optional user publishing requires posting rights for your account. |

## Source to destination flow

| Source | Old and new posts | Converted posts go only to | Default per day |
|---|---|---|---:|
| Source A | TeraBox or DiskWala | Destination A | 40 |
| Source B | TeraBox or DiskWala | Destination B | 40 |
| Source C | TeraBox or DiskWala | Destination C | 40 |

```mermaid
flowchart TD
    A["Old or new source post"] --> B["Save route ID and queue post"]
    B --> C{"Link type"}
    C -->|TeraBox| D["@TB2DW_2_LinkConverterBot"]
    C -->|DiskWala| E["@DW2DW_LinkConverterBot"]
    D --> F{"All links verified?"}
    E --> F
    F -->|No| G["Retry or hold"]
    F -->|Yes| H["Bot publishes using saved route ID"]
    H -->|Route A| I["Destination A"]
    H -->|Route B| J["Destination B"]
    H -->|Route C| K["Destination C"]
```

## Features

- Named routes with reusable channels, round-robin sources and parallel scheduled publishing
- Auto-Pilot refills up to 40 prepared posts per route within daily limits
- Fetch by Telegram post link, preview the next slot and inspect queued media sources
- Live posts, historical imports, albums and caption filters
- Scheduled publishing, daily limits and restart recovery
- Per-destination link checks across sources and albums. Open **All queues → Duplicates** to review skips.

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

**Grouped routes** — Pause the relay, open **Manage routes → Sources** to register channels, then select a route and open **Route settings & sources → Edit sources**. Turn on **Auto-Pilot** for advance conversion and resume the relay.

**Daily limit** — Each route defaults to **40 conversions per day**. The three routes above can convert up to 120 posts in total. Use **Manage routes → Select route → Limits → Separate custom limits**. Counters reset at midnight in `Asia/Kolkata` by default. Protected posts are skipped.

**Privacy** — Single-link posts go to external converters in full by default. Set `FORWARD_POST=0` to send only URLs. Keep login codes and passwords out of chat.

[Full setup and dashboard guide](GUIDE.md)
