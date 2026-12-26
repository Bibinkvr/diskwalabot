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
from delivery import (
    BotAccessRequired,
    ProtectedSource,
    Publisher,
    refresh_peers,
    resolve,
)
from groups import prepared

ZONE = os.getenv("TIMEZONE", "Asia/Kolkata")
BOTS = {
    "dw": os.getenv("DW_BOT", "DW2DW_LinkConverterBot"),
    "tb": os.getenv("TB_BOT", "TB2DW_2_LinkConverterBot"),
}


class StorageFull(Exception):
    pass


class NoVerifiedReply(Exception):
    pass


class ConversionFailed(Exception):
    pass


def is_conversion_failed(batch, sent_id):
    return any(
        not m.out
        and m.reply_to_msg_id == sent_id
        and any(
            x in (m.raw_text or "").lower()
            for x in (
                "conversion failed",
                "could not convert",
                "unable to convert",
                "link is invalid",
                "file is unavailable",
            )
        )
        and not links([m])
        for m in batch
    )


class SourceChanged(Exception):
    pass


def rebuild_multi_caption(messages, urls, outputs):
    source_text = "\n".join(m.raw_text or "" for m in messages if m.raw_text).strip()
    residual = source_text
    for old in urls:
        residual = residual.replace(old, "")
    if not residual.strip():
        return outputs
    rebuilt = source_text
    for old, new in zip(urls, outputs):
        rebuilt = rebuilt.replace(old, new)
    return [rebuilt]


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
            if sum(c.isalnum() for c in line) >= 6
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


def select_reply_multi(batch, sent_id, provider, urls, original):
    key = media_key(original)
    first = title(original)
    old_set = set(urls)
    for msg in batch:
        if msg.out or msg.id <= sent_id:
            continue
        is_reply = msg.reply_to_msg_id == sent_id
        is_media_match = (
            not is_reply
            and msg.reply_to_msg_id is None
            and provider == "dw"
            and key[1]
            and sum(c.isalnum() for c in first) >= 6
            and media_key(msg) == key
            and title(msg) == first
        )
        if not is_reply and not is_media_match:
            continue
        found = links([msg])
        converted = [u for u, p in found.items() if p == "dw" and u not in old_set]
        if converted:
            return converted, msg
    return None


def _timeout_for(provider):
    if provider == "tb":
        return int(os.getenv("TB_TIMEOUT", "600"))
    return int(os.getenv("TIMEOUT", "300"))


async def convert_post(
    client, provider, urls, original, *, name=None, request_id=0, on_sent=None
):
    bot = await client.get_entity(name or BOTS[provider])
    if not getattr(bot, "bot", False):
        raise ValueError("Invalid converter")
    if request_id:
        existing = await client.get_messages(bot, min_id=request_id, limit=25)
        if any(
            not m.out
            and m.reply_to_msg_id == request_id
            and any(
                x in (m.raw_text or "").lower()
                for x in ("storage full", "storage is full", "storage limit reached")
            )
            and not links([m])
            for m in existing
        ):
            raise StorageFull()
        if is_conversion_failed(existing, request_id):
            raise ConversionFailed()
        match = select_reply_multi(existing, request_id, provider, urls, original)
        if match:
            return match
        sent_id = request_id
    else:
        sent = await client.forward_messages(bot, original)
        sent_id = sent.id
        if on_sent is not None:
            on_sent(sent_id)
    deadline = time.monotonic() + _timeout_for(provider)
    while time.monotonic() < deadline:
        await asyncio.sleep(4)
        batch = await client.get_messages(bot, min_id=sent_id, limit=25)
        if any(
            not m.out
            and m.reply_to_msg_id == sent_id
            and any(
                x in (m.raw_text or "").lower()
                for x in ("storage full", "storage is full", "storage limit reached")
            )
            and not links([m])
            for m in batch
        ):
            raise StorageFull()
        if is_conversion_failed(batch, sent_id):
            raise ConversionFailed()
        match = select_reply_multi(batch, sent_id, provider, urls, original)
        if match:
            return match
    raise NoVerifiedReply()


async def convert(
    client, provider, url, original=None, *, name=None, request_id=0, on_sent=None
):
    bot = await client.get_entity(name or BOTS[provider])
    if not getattr(bot, "bot", False):
        raise ValueError("Invalid converter")
    if request_id:
        existing = await client.get_messages(bot, min_id=request_id, limit=25)
        if any(
            not m.out
            and m.reply_to_msg_id == request_id
            and any(
                x in (m.raw_text or "").lower()
                for x in ("storage full", "storage is full", "storage limit reached")
            )
            and not links([m])
            for m in existing
        ):
            raise StorageFull()
        if is_conversion_failed(existing, request_id):
            raise ConversionFailed()
        match = select_reply(existing, request_id, provider, url, original)
        if match:
            return match
        sent_id = request_id
    else:
        if original is not None:
            sent = await client.forward_messages(bot, original)
        else:
            sent = await client.send_message(
                bot, url, parse_mode=None, link_preview=False
            )
        sent_id = sent.id
        if on_sent is not None:
            on_sent(sent_id)
    deadline = time.monotonic() + _timeout_for(provider)
    while time.monotonic() < deadline:
        await asyncio.sleep(4)
        # Fetch again to see edits to a progress message.
        batch = await client.get_messages(bot, min_id=sent_id, limit=25)
        if any(
            not m.out
            and m.reply_to_msg_id == sent_id
            and any(
                x in (m.raw_text or "").lower()
                for x in ("storage full", "storage is full", "storage limit reached")
            )
            and not links([m])
            for m in batch
        ):
            raise StorageFull()
        if is_conversion_failed(batch, sent_id):
            raise ConversionFailed()
        match = select_reply(batch, sent_id, provider, url, original)
        if match:
            result, primary = match
            # Accept only matched replies and their album siblings, never adjacent ads.
            group = getattr(primary, "grouped_id", None)
            if group:
                # Give the remaining album messages a chance to arrive.
                await asyncio.sleep(1)
                batch = await client.get_messages(bot, min_id=sent_id, limit=25)
                updated = select_reply(batch, sent_id, provider, url, original)
                if not updated or updated[0] != result or updated[1].id != primary.id:
                    raise NoVerifiedReply()
                primary = updated[1]
                match = updated
            bundle = []
            for m in sorted(batch, key=lambda x: x.id):
                if m.out or m.id <= sent_id:
                    continue
                same_album = (
                    group
                    and m.grouped_id == group
                    and m.reply_to_msg_id in (None, sent_id)
                )
                direct = m.reply_to_msg_id == sent_id
                if m.id != primary.id and not (same_album or direct):
                    continue
                if (
                    m.id != primary.id
                    and (m.raw_text or m.buttons or m.entities)
                    and accepted(m, sent_id, url) != result
                ):
                    continue
                if m.id == primary.id or isinstance(
                    m.media, (types.MessageMediaPhoto, types.MessageMediaDocument)
                ):
                    bundle.append(m)
            if group and len(bundle) < 2:
                raise NoVerifiedReply()
            primary.relay_bundle = bundle
            primary.relay_bot = getattr(bot, "id", None)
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
        # Drain up to 5 batches (500 messages) per pass for fast 2k+ history scans.
        max_batches = 5 if history else 1
        for pass_idx in range(max_batches):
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
            if not history or len(batch) < 100:
                break
            updated = db.execute(
                "SELECT pos FROM routes WHERE id=?", (route["id"],)
            ).fetchone()
            if not updated or updated["pos"] <= cursor or updated["pos"] >= end:
                break
            cursor = updated["pos"]
            if pass_idx + 1 < max_batches:
                await asyncio.sleep(0.3)
    with db:
        db.execute("UPDATE routes SET error='' WHERE id=?", (route["id"],))


async def publish(client, db, job, publisher, prepare_only=False):
    if job["as_user"]:
        publisher = Publisher(client)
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
    forward_enabled = os.getenv("FORWARD_POST", "1") == "1"
    providers = set(urls.values())
    forward = forward_enabled and len(messages) == len(urls) == 1
    forward_multi = (
        forward_enabled
        and len(messages) == 1
        and len(urls) > 1
        and len(providers) == 1
    )
    reply = None
    pairs = []
    refs = []
    response_media = []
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
        refs = data.get("refs", [])
        for ref in refs:
            if not ref["media"]:
                continue
            incoming = await client.get_messages(ref["bot"], ids=ref["media"])
            if [m.id if m else None for m in incoming] != ref["media"]:
                raise SourceChanged()
            for m in incoming:
                if (
                    m.out
                    or m.noforwards
                    or not isinstance(
                        m.media, (types.MessageMediaPhoto, types.MessageMediaDocument)
                    )
                    or list(media_key(m)) != ref["keys"][str(m.id)]
                ):
                    raise SourceChanged()
                response_media.append(m.media)
    elif forward_multi:
        if blocked(db):
            return
        provider = next(iter(providers))
        entries = names(db, provider, pool(provider))
        saved_req_id = job["request_id"] if "request_id" in job.keys() else 0
        saved_req_bot = job["request_bot"] if "request_bot" in job.keys() else ""
        for attempt in range(len(entries)):
            if attempt == 0 and saved_req_id and saved_req_bot in entries:
                bot_name = saved_req_bot
            else:
                bot_name = rotate(db, provider, entries)

            def _save_req_multi(sent_id, _bot=bot_name):
                with db:
                    db.execute(
                        "UPDATE jobs SET request_id=?,request_bot=? WHERE id=?",
                        (sent_id, _bot, job["job"]),
                    )

            try:
                converted_list, reply = await convert_post(
                    client,
                    provider,
                    list(urls),
                    messages[0],
                    name=bot_name,
                    request_id=saved_req_id if saved_req_bot == bot_name else 0,
                    on_sent=_save_req_multi,
                )
                url_list = list(urls)
                if len(converted_list) == len(url_list):
                    pairs = list(zip(url_list, converted_list))
                else:
                    pairs = list(zip(url_list[: len(converted_list)], converted_list))
                if (
                    reply is not None
                    and isinstance(
                        reply.media,
                        (types.MessageMediaPhoto, types.MessageMediaDocument),
                    )
                    and not reply.noforwards
                ):
                    response_media.append(reply.media)
                    bot_id = getattr(reply, "relay_bot", None)
                    if not isinstance(bot_id, int):
                        bot_ent = await client.get_entity(bot_name)
                        bot_id = bot_ent.id
                    refs.append(
                        {
                            "bot": bot_id,
                            "ids": [reply.id],
                            "media": [reply.id],
                            "keys": {str(reply.id): list(media_key(reply))},
                        }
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
    else:
        seen = set()
        for url, provider in urls.items():
            key = fingerprint(url)
            if key in seen or not available(db, job, key):
                continue
            seen.add(key)
            if blocked(db):
                return
            entries = names(db, provider, pool(provider))
            single_url = len(urls) == 1
            saved_req_id = job["request_id"] if single_url and "request_id" in job.keys() else 0
            saved_req_bot = job["request_bot"] if single_url and "request_bot" in job.keys() else ""
            for attempt in range(len(entries)):
                if attempt == 0 and saved_req_id and saved_req_bot in entries:
                    bot_name = saved_req_bot
                else:
                    bot_name = rotate(db, provider, entries)
                kwargs = {"name": bot_name}
                if single_url:
                    if saved_req_id and saved_req_bot == bot_name:
                        kwargs["request_id"] = saved_req_id

                    def _save_req(sent_id, _bot=bot_name):
                        with db:
                            db.execute(
                                "UPDATE jobs SET request_id=?,request_bot=? WHERE id=?",
                                (sent_id, _bot, job["job"]),
                            )

                    kwargs["on_sent"] = _save_req
                try:
                    result, reply = await convert(
                        client,
                        provider,
                        url,
                        messages[0] if forward else None,
                        **kwargs,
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
            bundle = getattr(reply, "relay_bundle", [reply])
            attached = (
                [
                    m
                    for m in bundle
                    if isinstance(
                        m.media, (types.MessageMediaPhoto, types.MessageMediaDocument)
                    )
                ]
                if forward
                else []
            )
            if any(m.noforwards for m in attached):
                raise SourceChanged()
            response_media.extend(m.media for m in attached)
            bot_id = getattr(reply, "relay_bot", None)
            if isinstance(bot_id, int):
                refs.append(
                    {
                        "bot": bot_id,
                        "ids": [m.id for m in bundle],
                        "media": [m.id for m in attached],
                        "keys": {str(m.id): media_key(m) for m in attached},
                    }
                )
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
    if response_media:
        if len(response_media) > 10:
            raise SourceChanged()
        media = response_media
    with db:
        reset_day(db, time.time())
        current = db.execute(
            "SELECT * FROM effective WHERE id=?", (job["id"],)
        ).fetchone()
        if (
            not current
            or current["root"] != job["root"]
            or current["as_user"] != job["as_user"]
            or not current["enabled"]
            or blocked(db)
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
            if (
                not can_convert(current)
                or prepared(db, job["root"]) >= current["capacity"]
            ):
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
            data = json.dumps(
                {"urls": list(urls), "sources": sources, "body": outputs, "refs": refs}
            )
            seq = get(db, "sequence") + 1
            put(db, "sequence", seq)
            if not db.execute(
                "UPDATE jobs SET sequence=?,responses=?,payload=?,state='ready',error='',retry_at=0,request_id=0,request_bot='' WHERE id=? AND state IN ('ready','failed')",
                (seq, json.dumps(refs), data, job["job"]),
            ).rowcount:
                return
            db.execute(
                "UPDATE routes SET converted=converted+1 WHERE id=?", (job["id"],)
            )
            db.execute("UPDATE routes SET turn=? WHERE id=?", (job["id"], job["root"]))
        if prepare_only or not can_send(current, time.time()):
            return
        text = render(current, clean(db, dict(current, id=current["root"]), outputs))
        if len(text.encode("utf-16-le")) // 2 > (1024 if media else 4096):
            raise ValueError("Post too long")
    if media:
        await publisher.check(client, job["src"], job["dst"])
        media = await publisher.prepare(client, media)
    with db:
        current = db.execute(
            "SELECT * FROM effective WHERE id=?", (job["id"],)
        ).fetchone()
        if (
            not current
            or current["root"] != job["root"]
            or current["as_user"] != job["as_user"]
            or not can_send(current, time.time())
            or blocked(db)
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
        db.execute("UPDATE routes SET published=published+1 WHERE id=?", (job["id"],))
        db.execute(
            "UPDATE routes SET due=? WHERE id=?",
            (next_time(current["schedule"], time.time(), ZONE), job["root"]),
        )


async def tick(client, db, publisher, root=0, lane="any"):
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
    job = choose(db, now, root, lane)
    if not job:
        return
    with db:
        db.execute("UPDATE settings SET value=? WHERE key='last'", (job["src"],))
        db.execute(
            "UPDATE settings SET value=CASE WHEN ? THEN 0 ELSE min(4,value+1) END WHERE key='burst'",
            (job["history"],),
        )
    try:
        await publish(client, db, job, publisher, lane == "fill")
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


def blocked(db):
    return (
        get(db, "paused") or get(db, "storage") or get(db, "wait_until") > time.time()
    )


async def run(client, db, publisher):
    # Single process guard in app.py. Serialize converter conversations across routes.
    converters = asyncio.Lock()
    workers = {}
    locks = {}
    refreshed = False

    async def cycle(root, lane):
        last_audit = 0
        while True:
            if not db.execute(
                "SELECT 1 FROM routes WHERE id=? AND parent=0 AND enabled", (root,)
            ).fetchone():
                return
            if blocked(db):
                await asyncio.sleep(2)
                continue
            with db:
                put(db, "busy", get(db, "busy") + 1)
            try:
                if lane == "scan":
                    audit = time.time() - last_audit >= 300
                    for route in db.execute(
                        "SELECT * FROM effective WHERE enabled AND root=? ORDER BY id",
                        (root,),
                    ).fetchall():
                        if blocked(db):
                            break
                        try:
                            await resolve(client, route["src"])
                            await scan(client, db, route)
                            if audit:
                                await reconcile(client, db, route)
                        except errors.FloodWaitError:
                            raise
                        except Exception as exc:  # noqa: BLE001 - keep other routes running
                            with db:
                                db.execute(
                                    "UPDATE routes SET error=?,enabled=CASE WHEN ? THEN 0 ELSE enabled END WHERE id=?",
                                    (
                                        type(exc).__name__,
                                        int(isinstance(exc, ProtectedSource)),
                                        route["id"],
                                    ),
                                )
                    if audit:
                        last_audit = time.time()
                else:
                    async with converters if lane == "fill" else locks[root]:
                        if not blocked(db):
                            await tick(client, db, publisher, root, lane)
            except errors.FloodWaitError as exc:
                with db:
                    put(
                        db,
                        "wait_until",
                        max(get(db, "wait_until"), int(time.time() + exc.seconds + 2)),
                    )
            except Exception as exc:  # noqa: BLE001 - keep other routes running
                with db:
                    db.execute(
                        "UPDATE routes SET error=? WHERE id=?",
                        (type(exc).__name__, root),
                    )
            finally:
                with db:
                    put(db, "busy", max(0, get(db, "busy") - 1))
            if lane == "scan":
                pending = db.execute(
                    "SELECT 1 FROM effective WHERE enabled AND root=? AND paused=0 AND pos<hi LIMIT 1",
                    (root,),
                ).fetchone()
                await asyncio.sleep(2 if pending else 30)
            else:
                await asyncio.sleep(5)

    try:
        while True:
            if not blocked(db):
                try:
                    if not client.is_connected():
                        await client.connect()
                    if not refreshed:
                        with db:
                            put(db, "busy", get(db, "busy") + 1)
                        try:
                            await refresh_peers(db, client, publisher.bot)
                            refreshed = True
                        finally:
                            with db:
                                put(db, "busy", max(0, get(db, "busy") - 1))
                except errors.FloodWaitError as exc:
                    with db:
                        put(db, "wait_until", int(time.time() + exc.seconds + 2))
                    continue
                except (OSError, errors.RPCError):
                    await asyncio.sleep(5)
                    continue
                for key, task in list(workers.items()):
                    if task.done():
                        del workers[key]
                        if not any(k[0] == key[0] for k in workers):
                            locks.pop(key[0], None)
                for row in db.execute(
                    "SELECT id FROM routes WHERE enabled AND parent=0"
                ).fetchall():
                    root = row[0]
                    locks.setdefault(root, asyncio.Lock())
                    for lane in ("scan", "fill", "send"):
                        key = (root, lane)
                        if key not in workers or workers[key].done():
                            workers[key] = asyncio.create_task(cycle(root, lane))
            await asyncio.sleep(2)
    finally:
        for task in workers.values():
            task.cancel()
        await asyncio.gather(*workers.values(), return_exceptions=True)
