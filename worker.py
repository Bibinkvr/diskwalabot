import asyncio
import json
import os
import time

from telethon import errors, types

from backlog import failure, initialize, mark_missing, reconcile, rotate
from controls import (
    batch_pending,
    can_convert,
    can_send,
    clean,
    get,
    names,
    put,
    reset_day,
)
from core import (
    URL,
    accepted,
    choose,
    converted_caption,
    ingest,
    kind,
    links,
    next_time,
    render,
)
from dedup import available, fingerprint, reserve, skip_duplicate
from delivery import BotAccessRequired, ProtectedSource, resolve

ZONE = os.getenv("TIMEZONE", "Asia/Kolkata")
BOTS = {
    "dw": os.getenv("DW_BOT", "DW2DW_LinkConverterBot"),
    "tb": os.getenv("TB_BOT", "TB2DW_2_LinkConverterBot"),
}


class StorageFull(Exception):
    pass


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
        if any(
            not m.out
            and m.reply_to_msg_id == sent.id
            and any(
                x in (m.raw_text or "").lower()
                for x in ("storage full", "storage is full", "storage limit reached")
            )
            and not links([m])
            for m in batch
        ):
            raise StorageFull()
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


async def publish(client, db, job, publisher):
    await publisher.check(client, job["src"], job["dst"])
    ids = list(map(int, job["ids"].split(",")))
    messages = await client.get_messages(job["src"], ids=ids)
    if len(messages) == len(ids) and any(m is None for m in messages):
        with db:
            mark_missing(db, job["job"])
        return
    if any(m and m.noforwards for m in messages):
        with db:
            db.execute(
                "UPDATE jobs SET state='protected',error='Forwarding disabled',payload='',retry_at=0 WHERE id=?",
                (job["job"],),
            )
        return
    if len(messages) != len(ids) or any(
        not m or m.id != i or m.noforwards for m, i in zip(messages, ids)
    ):
        raise SourceChanged()
    urls = links(messages)
    if not urls:
        raise SourceChanged()
    outputs = []
    forward = os.getenv("FORWARD_POST", "1") == "1" and len(messages) == len(urls) == 1
    reply = None
    pairs = []
    if job["payload"]:
        data = json.loads(job["payload"])
        if data["urls"] != list(urls):
            raise SourceChanged()
        saved = data["body"]
        # Older cached jobs have one output per source link.
        sources = data.get("sources", data["urls"])
        if len(saved) != len(sources):
            raise SourceChanged()
        pairs = list(zip(sources, saved))
    else:
        seen = set()
        for url, provider in urls.items():
            key = fingerprint(url)
            if key in seen or not available(db, job, key):
                continue
            seen.add(key)
            if get(db, "paused"):
                return
            entries = names(db, provider, pool(provider))
            for attempt in range(len(entries)):
                try:
                    result, reply = await convert(
                        client,
                        provider,
                        url,
                        messages[0] if forward else None,
                        name=rotate(db, provider, entries),
                    )
                    break
                except (
                    ValueError,
                    errors.UserIsBlockedError,
                    errors.UsernameNotOccupiedError,
                    errors.UsernameInvalidError,
                ):
                    if attempt + 1 == len(entries):
                        raise
            if result in urls:
                raise NoVerifiedReply()
            pairs.append((url, result))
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
    if forward and reply is not None and pairs:
        pairs = [
            (
                pairs[0][0],
                converted_caption(
                    messages[0].raw_text or "", reply.raw_text or "", result
                ),
            )
        ]
        if isinstance(
            reply.media, (types.MessageMediaPhoto, types.MessageMediaDocument)
        ):
            if reply.noforwards:
                raise SourceChanged()
            media = [reply.media]
    with db:
        reset_day(db, time.time())
        current = db.execute("SELECT * FROM routes WHERE id=?", (job["id"],)).fetchone()
        if (
            not current
            or not current["enabled"]
            or get(db, "paused")
            or (
                job["history"]
                and (current["paused"] or current["generation"] != job["generation"])
            )
        ):
            return
        if not job["payload"]:
            cap = get(db, f"source:{current['src']}")
            if (
                cap
                and db.execute(
                    "SELECT sum(converted) FROM routes WHERE src=?", (current["src"],)
                ).fetchone()[0]
                >= cap
            ):
                return
            if not can_convert(current):
                return
        # Lock before rechecking so separate source routes cannot both claim a link.
        if not db.execute(
            "UPDATE jobs SET error='' WHERE id=? AND state IN ('ready','failed') AND payload=?",
            (job["job"], job["payload"]),
        ).rowcount:
            return
        sources = []
        claimed = set()
        for source, body in pairs:
            results = [url for url in URL.findall(body) if kind(url) == "dw"]
            if len(results) != 1:
                raise SourceChanged()
            keys = {fingerprint(source), fingerprint(results[0])}
            if keys & claimed or not reserve(db, job, keys):
                continue
            claimed.update(keys)
            sources.append(source)
            outputs.append(body)
        if not outputs:
            skip_duplicate(db, job)
            return
        if not job["payload"]:
            data = json.dumps({"urls": list(urls), "sources": sources, "body": outputs})
            if not db.execute(
                "UPDATE jobs SET payload=?,state='ready',error='',retry_at=0 WHERE id=? AND state IN ('ready','failed')",
                (data, job["job"]),
            ).rowcount:
                return
            db.execute(
                "UPDATE routes SET converted=converted+1 WHERE id=?", (job["id"],)
            )
        if not can_send(current, time.time()):
            return
        text = render(current, clean(db, current, outputs))
        if len(text.encode("utf-16-le")) // 2 > (1024 if media else 4096):
            raise ValueError("Post too long")
    if media:
        await publisher.check(client, job["src"], job["dst"])
        media = await publisher.prepare(client, media)
    with db:
        current = db.execute("SELECT * FROM routes WHERE id=?", (job["id"],)).fetchone()
        if (
            not current
            or not can_send(current, time.time())
            or get(db, "paused")
            or (job["history"] and current["paused"])
        ):
            return
        if not db.execute(
            "UPDATE jobs SET state='sending' WHERE id=? AND state IN ('ready','failed')",
            (job["job"],),
        ).rowcount:
            return
    if media:
        await publisher.send_file(
            job["dst"],
            media if len(media) > 1 else media[0],
            caption=text,
            parse_mode=None,
        )
    else:
        await publisher.send_message(
            job["dst"], text, parse_mode=None, link_preview=False
        )
    with db:
        db.execute(
            "UPDATE jobs SET state='done',error='',payload='',finished=? WHERE id=?",
            (time.time(), job["job"]),
        )
        db.execute(
            "UPDATE routes SET published=published+1,due=? WHERE id=?",
            (next_time(current["schedule"], time.time(), ZONE), job["id"]),
        )


async def tick(client, db, publisher):
    now = time.time()
    with db:
        reset_day(db, now)
        for row in db.execute("SELECT id FROM routes WHERE instant_c=2").fetchall():
            if not batch_pending(db, 1, row["id"]):
                db.execute("UPDATE routes SET instant_c=0 WHERE id=?", (row["id"],))
        mode = get(db, "batch")
        if mode and not batch_pending(db, mode):
            put(db, "batch", 0)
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
        await publish(client, db, job, publisher)
    except (ProtectedSource, BotAccessRequired) as exc:
        with db:
            db.execute(
                "UPDATE routes SET enabled=0,error=? WHERE id=?",
                (type(exc).__name__, job["id"]),
            )
    except StorageFull:
        with db:
            put(db, "storage", 1)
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


async def run(client, db, publisher):
    last_scan = last_audit = 0
    while True:
        wait = get(db, "wait_until") - time.time()
        if get(db, "paused") or get(db, "storage") or wait > 0:
            await asyncio.sleep(3)
            continue
        with db:
            put(db, "busy", 1)
        try:
            if not client.is_connected():
                await client.connect()
            if time.time() - last_scan >= 30:
                for route in db.execute(
                    "SELECT * FROM routes WHERE enabled"
                ).fetchall():
                    if get(db, "paused"):
                        break
                    try:
                        await resolve(client, route["src"])
                        await scan(client, db, route)
                        if time.time() - last_audit >= 300:
                            await reconcile(client, db, route)
                    except ProtectedSource:
                        with db:
                            db.execute(
                                "UPDATE routes SET enabled=0,error='ProtectedSource' WHERE id=?",
                                (route["id"],),
                            )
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
            await tick(client, db, publisher)
        except errors.FloodWaitError as e:
            with db:
                put(db, "wait_until", int(time.time() + e.seconds + 2))
        finally:
            with db:
                put(db, "busy", 0)
        await asyncio.sleep(5)
