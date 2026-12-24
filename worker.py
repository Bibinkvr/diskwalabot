import asyncio
import os
import time

from telethon import errors, types

from backlog import failure, initialize, mark_missing, reconcile, rotate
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
    return next(
        (
            " ".join(line.split())
            for line in (message.raw_text or "").splitlines()
            if line.strip()
        ),
        "",
    )


def select_reply(batch, sent_id, provider, url, original):
    for msg in batch:
        result = accepted(msg, sent_id, url)
        if result:
            return result, msg
    if (
        provider != "dw"
        or original is None
        or len(batch) >= 25
        or any(m.out for m in batch)
    ):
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


def pool(provider):
    names = [
        n.strip().lstrip("@")
        for n in os.getenv(provider.upper() + "_BOTS", BOTS[provider]).split(",")
        if n.strip()
    ]
    if not names:
        raise ValueError("Empty converter pool")
    return names


async def convert(client, provider, url, original=None, *, name=None):
    bot = await client.get_entity(name or BOTS[provider])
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
    if not route["initialized"]:
        route = await initialize(client, db, route)
    for history in (False, True):
        if history and (route["paused"] or route["pos"] >= route["hi"]):
            continue
        cursor = route["pos"] if history else route["cursor"]
        end = route["hi"] if history else None
        batch = [
            m
            async for m in client.iter_messages(
                route["src"],
                min_id=cursor,
                max_id=end + 1 if history else 0,
                reverse=True,
                limit=100,
            )
        ]
        excluded = set()
        # Never send a partial album at a user-selected range boundary.
        if batch and history:
            for edge, neighbor in ((batch[0], route["lo"] - 1), (batch[-1], end + 1)):
                if edge.grouped_id and neighbor > 0 and abs(edge.id - neighbor) == 1:
                    other = await client.get_messages(route["src"], ids=neighbor)
                    if other and other.grouped_id == edge.grouped_id:
                        excluded.add(f"a{edge.grouped_id}")
        current = db.execute(
            "SELECT * FROM routes WHERE id=?", (route["id"],)
        ).fetchone()
        if not current["enabled"] or (
            history
            and (current["paused"] or current["generation"] != route["generation"])
        ):
            return
        ingest(
            db,
            route["id"],
            batch,
            time.time(),
            len(batch) == 100,
            history=history,
            end=end,
            excluded=excluded,
        )
    with db:
        db.execute("UPDATE routes SET error='' WHERE id=?", (route["id"],))


async def publish(client, db, job):
    ids = list(map(int, job["ids"].split(",")))
    messages = await client.get_messages(job["src"], ids=ids)
    if len(messages) == len(ids) and any(m is None for m in messages):
        with db:
            mark_missing(db, job["job"])
        return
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
        result, reply = await convert(
            client,
            provider,
            url,
            messages[0] if forward else None,
            name=rotate(db, provider, pool(provider)),
        )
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
        outputs = [
            converted_caption(messages[0].raw_text or "", reply.raw_text or "", result)
        ]
        if isinstance(
            reply.media, (types.MessageMediaPhoto, types.MessageMediaDocument)
        ):
            if reply.noforwards:
                raise SourceChanged()
            media = [reply.media]
    text = render(job, outputs)
    if len(text.encode("utf-16-le")) // 2 > (1024 if media else 4096):
        raise ValueError("Post too long")
    current = db.execute("SELECT * FROM routes WHERE id=?", (job["id"],)).fetchone()
    if (
        not current["enabled"]
        or (
            job["history"]
            and (current["paused"] or current["generation"] != job["generation"])
        )
        or any(current[k] != job[k] for k in ("schedule", "header", "footer", "due"))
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
        db.execute(
            "UPDATE settings SET value=CASE WHEN ? THEN 0 ELSE min(4,value+1) END WHERE key='burst'",
            (job["history"],),
        )
    try:
        await publish(client, db, job)
    except errors.FloodWaitError:
        with db:
            db.execute(
                "UPDATE jobs SET state='ready',retry_at=0 WHERE id=? AND state!='stopped'",
                (job["job"],),
            )
        raise
    except Exception as exc:  # noqa: BLE001 - isolate each job and expose only the error type
        failure(
            db,
            job,
            exc,
            isinstance(
                exc,
                (NoVerifiedReply, OSError, errors.ServerError, errors.TimedOutError),
            ),
        )


async def run(client, db):
    last_scan = last_audit = 0
    while True:
        try:
            if time.time() - last_scan >= 30:
                for route in db.execute(
                    "SELECT * FROM routes WHERE enabled"
                ).fetchall():
                    try:
                        await scan(client, db, route)
                        if time.time() - last_audit >= 300:
                            await reconcile(client, db, route)
                    except errors.FloodWaitError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - isolate each job and expose only the error type
                        with db:
                            db.execute(
                                "UPDATE routes SET error=? WHERE id=?",
                                (type(exc).__name__, route["id"]),
                            )
                last_scan = time.time()
                if last_scan - last_audit >= 300:
                    last_audit = last_scan
            await tick(client, db)
            await asyncio.sleep(5)
        except errors.FloodWaitError as e:
            await asyncio.sleep(e.seconds + 2)
