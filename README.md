# DiskWala Relay

Convert DiskWala and TeraBox links into DiskWala links and publish posts to their mapped Telegram channels.

```mermaid
flowchart TD
    A[Source channel] --> B{Link type}
    B -->|DiskWala| C["@DW2DW_LinkConverterBot"]
    B -->|TeraBox| D["@TB2DW_2_LinkConverterBot"]
    C --> E{All links verified?}
    D --> E
    E -->|Yes| F[Publish to mapped channel]
    E -->|No| G[Retry or hold for review]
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
3. Open your dashboard bot. Tap **Connect account**, then **Manage routes → Add route**.

**Privacy** — Single-link posts go to external converters in full by default. Set `FORWARD_POST=0` to send only URLs. Keep login codes and passwords out of chat.

[Full setup and dashboard guide](GUIDE.md)
