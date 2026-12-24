import asyncio
import os
import time

from telethon import errors, types

from core import accepted, choose, converted_caption, ingest, links, next_time, render

ZONE = os.getenv("TIMEZONE", "Asia/Kolkata")
BOTS = {
    "dw": os.getenv("DW_BOT", "DW2DW_LinkConverterBot"),
    "tb": os.getenv("TB_BOT", "TB2DW_2_LinkConverterBot"),
}


class NoVerifiedReply(Exception):
    pass


class SourceChanged(Exception):
    pass


def media_key(message):
    media = message.media
    if isinstance(media, types.MessageMediaPhoto):
        return ("photo", getattr(media.photo, "id", None))
    if isinstance(media, types.MessageMediaDocument):
        return ("document", getattr(media.document, "id", None))
    return ("none", None)


def title(message):
    return next((" ".join(line.split()) for line in (message.raw_text or "").splitlines() if line.strip()), "")


def select_reply(batch, sent_id, provider, url, original):
    for msg in batch:
        result = accepted(msg, sent_id, url)
        if result:
            return result, msg
    if provider != "dw" or original is None or len(batch) >= 25 or any(m.out for m in batch):
        return
    key = media_key(original)
    first = title(original)
    if not key[1] or sum(c.isalnum() for c in first) < 6:
        return
    candidates = []
    for msg in batch:
        if msg.id <= sent_id or msg.reply_to_msg_id is not None:
            continue
        if media_key(msg) != key or title(msg) != first:
            continue
        result = accepted(msg, sent_id, url, matched_media=True)
        if result:
            candidates.append((result, msg))
    if len(candidates) > 1:
        raise NoVerifiedReply()
    return candidates[0] if candidates else None


async def convert(client, provider, url, original=None):
    bot = await client.get_entity(BOTS[provider])
    if not getattr(bot, "bot", False):
        raise ValueError("Invalid converter")
    if original is not None:
        sent = await client.forward_messages(bot, original)
    else:
        sent = await client.send_message(bot, url, parse_mode=None, link_preview=False)
    deadline = time.monotonic() + int(os.getenv("TIMEOUT", "120"))
    while time.monotonic() < deadline:
        await asyncio.sleep(4)
        # Fetch again to see edits to a progress message.
        batch = await client.get_messages(bot, min_id=sent.id, limit=25)
        match = select_reply(batch, sent.id, provider, url, original)
        if match:
            return match
    raise NoVerifiedReply()


async def scan(client, db, route):
    batch = [
        m
        async for m in client.iter_messages(
            route["src"], min_id=route["cursor"], reverse=True, limit=100
        )
    ]
    ingest(db, route["id"], batch, time.time(), len(batch) == 100)


async def publish(client, db, job):
    ids = list(map(int, job["ids"].split(",")))
    messages = await client.get_messages(job["src"], ids=ids)
    if len(messages) != len(ids) or any(
        not m or m.id != i or m.noforwards for m, i in zip(messages, ids)
    ):
        raise SourceChanged()
    urls = links(messages)
    if not urls:
        raise SourceChanged()
    outputs = []
    for url, provider in urls.items():
        forward = (
            os.getenv("FORWARD_POST", "1") == "1" and len(messages) == len(urls) == 1
        )
        result, reply = await convert(client, provider, url, messages[0] if forward else None)
        if result in urls or result in outputs:
            raise NoVerifiedReply()
        outputs.append(result)
    media = [
        m.media
        for m in messages
        if isinstance(m.media, (types.MessageMediaPhoto, types.MessageMediaDocument))
    ]
    if any(
        m.media
        and not isinstance(
            m.media,
            (
                types.MessageMediaPhoto,
                types.MessageMediaDocument,
                types.MessageMediaWebPage,
            ),
        )
        for m in messages
    ):
        raise SourceChanged()
    if forward:
        outputs = [converted_caption(messages[0].raw_text or "", reply.raw_text or "", result)]
        if isinstance(reply.media, (types.MessageMediaPhoto, types.MessageMediaDocument)):
            if reply.noforwards:
                raise SourceChanged()
            media = [reply.media]
    text = render(job, outputs)
    if len(text.encode("utf-16-le")) // 2 > (1024 if media else 4096):
        raise ValueError("Post too long")
    current = db.execute("SELECT * FROM routes WHERE id=?", (job["id"],)).fetchone()
    if not current["enabled"] or any(
        current[k] != job[k] for k in ("schedule", "header", "footer", "due")
    ):
        return
    with db:
        db.execute("UPDATE jobs SET state='sending' WHERE id=?", (job["job"],))
    if media:
        await client.send_file(
            job["dst"],
            media if len(media) > 1 else media[0],
            caption=text,
            parse_mode=None,
        )
    else:
        await client.send_message(job["dst"], text, parse_mode=None, link_preview=False)
    with db:
        db.execute("UPDATE jobs SET state='done',error='' WHERE id=?", (job["job"],))
        db.execute(
            "UPDATE routes SET due=? WHERE id=?",
            (next_time(job["schedule"], time.time(), ZONE), job["id"]),
        )


async def tick(client, db):
    now = time.time()
    with db:
        for r in db.execute(
            "SELECT * FROM routes WHERE enabled AND due<=?", (now,)
        ).fetchall():
            if ":" in r["schedule"] and now - r["due"] >= 60:
                db.execute(
                    "UPDATE routes SET due=? WHERE id=?",
                    (next_time(r["schedule"], now, ZONE), r["id"]),
                )
    job = choose(db, now)
    if not job:
        return
    with db:
        db.execute("UPDATE settings SET value=? WHERE key='last'", (job["src"],))
    try:
        await publish(client, db, job)
    except errors.FloodWaitError:
        with db:
            db.execute("UPDATE jobs SET state='ready' WHERE id=?", (job["job"],))
        raise
    except Exception as exc:  # noqa: BLE001 - isolate each job and expose only the error type
        with db:
            db.execute(
                """UPDATE jobs SET error=?,state=CASE WHEN state='sending'
                       THEN 'review' ELSE 'failed' END WHERE id=?""",
                (type(exc).__name__, job["job"]),
            )


async def run(client, db):
    last_scan = 0
    while True:
        try:
            if time.time() - last_scan >= 30:
                for route in db.execute(
                    "SELECT * FROM routes WHERE enabled"
                ).fetchall():
                    try:
                        await scan(client, db, route)
                    except errors.FloodWaitError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - isolate each job and expose only the error type
                        with db:
                            db.execute(
                                "UPDATE routes SET error=? WHERE id=?",
                                (type(exc).__name__, route["id"]),
                            )
                last_scan = time.time()
            await tick(client, db)
            await asyncio.sleep(5)
        except errors.FloodWaitError as e:
            await asyncio.sleep(e.seconds + 2)
