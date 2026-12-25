"""Keep the member session and the destination bot separate."""

import re
from pathlib import Path
from tempfile import TemporaryDirectory

from telethon import errors, types, utils


class ProtectedSource(PermissionError):
    pass


class BotAccessRequired(PermissionError):
    pass


async def resolve(client, name, destination=False):
    name = str(name)
    target = int(name) if name.lstrip("-").isdigit() else name
    try:
        entity = await client.get_entity(target)
    except (ValueError, errors.ChannelPrivateError, errors.ChannelInvalidError) as exc:
        if destination:
            raise BotAccessRequired(
                "Add the dashboard bot as a destination admin with Post Messages. Check the channel ID."
            ) from exc
        await client.get_dialogs()
        entity = await client.get_entity(target)
    if not isinstance(entity, types.Channel):
        raise PermissionError("Choose a Telegram channel or supergroup.")
    if destination:
        rights = entity.admin_rights
        if not entity.creator and (
            not rights or entity.left or (entity.broadcast and not rights.post_messages)
        ):
            raise BotAccessRequired(
                "Give the dashboard bot admin access with Post Messages in the destination."
            )
    elif entity.noforwards:
        raise ProtectedSource(
            "Source has content protection enabled. Ask its owner to authorize forwarding."
        )
    return entity


async def channel(client, name, destination=False):
    return utils.get_peer_id(await resolve(client, name, destination))


class Publisher:
    def __init__(self, bot):
        self.bot = bot

    async def check(self, user, src, dst):
        await resolve(user, src)
        await resolve(self.bot, dst, True)

    async def prepare(self, user, media):
        # Telegram file references belong to the originating session.
        uploads = []
        for index, item in enumerate(media):
            if not isinstance(
                item, (types.MessageMediaPhoto, types.MessageMediaDocument)
            ):
                raise TypeError("Unsupported media")
            ext = utils.get_extension(item) or ".bin"
            if not re.fullmatch(r"\.[a-zA-Z0-9]{1,10}", ext):
                ext = ".bin"
            with TemporaryDirectory(prefix="relay-") as folder:
                path = Path(folder) / f"media-{index}{ext}"
                with path.open("wb") as out:
                    await user.download_media(item, file=out)
                if not path.stat().st_size:
                    raise OSError("Media download failed")
                uploads.append(await self.bot.upload_file(str(path)))
        return uploads

    async def send_message(self, *args, **kwargs):
        return await self.bot.send_message(*args, **kwargs)

    async def send_file(self, *args, **kwargs):
        return await self.bot.send_file(*args, **kwargs)


async def remember(db, client, role, entity, account=None):
    if account is None:
        account = (await client.get_me()).id
    peer = utils.get_peer_id(entity)
    with db:
        db.execute(
            """INSERT OR REPLACE INTO peers(role,peer,title,username,entity,access_hash,account,kind)
          VALUES(?,?,?,?,?,?,?,?)""",
            (
                role,
                peer,
                entity.title,
                entity.username,
                entity.id,
                entity.access_hash,
                account,
                "channel" if entity.broadcast else "supergroup",
            ),
        )
        col = "src" if role == "source" else "dst"
        db.execute(
            f"UPDATE routes SET {col}_title=? WHERE {col}=?", (entity.title, peer)
        )
    return peer


async def refresh_peers(db, user, bot):
    accounts = {}
    for row in db.execute("SELECT * FROM peers").fetchall():
        destination = row["role"] != "source"
        client = bot if row["role"] == "destination" else user
        try:
            if client not in accounts:
                accounts[client] = (await client.get_me()).id
            if row["access_hash"] and row["account"] == accounts[client]:
                # Restore this account's own cached peer, including encrypted sessions.
                client.session.process_entities(
                    [types.InputPeerChannel(row["entity"], row["access_hash"])]
                )
            entity = await resolve(client, row["peer"], destination)
            if utils.get_peer_id(entity) == row["peer"]:
                await remember(db, client, row["role"], entity, accounts[client])
        except errors.FloodWaitError:
            raise
        except (ValueError, PermissionError, errors.RPCError):
            continue
