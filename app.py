import asyncio
from contextlib import suppress
import os
import sys
import time
from getpass import getpass
from pathlib import Path

from dotenv import load_dotenv
from telethon import Button, TelegramClient, events, types, utils
from telethon.errors import MessageNotModifiedError, PasswordHashInvalidError, RPCError
from telethon.sessions import MemorySession

from backlog import initialize, latest, progress, start

load_dotenv(Path.cwd() / ".env")
from account import check_owner, connect_qr
from clones import Clones
from controls import get, put
from core import URL, database, kind, next_time
from dashboard import Dashboard
from runtime import SessionStore, acquire
from worker import ZONE, run

GUI = os.getenv("LOGIN_UI", "terminal") == "desktop"


def prompt(label, secret=True):
    if GUI:
        from tkinter import Tk, simpledialog

        root = Tk()
        root.withdraw()
        try:
            value = simpledialog.askstring(
                "Relay • local Telegram login",
                label,
                show="*" if secret else "",
                parent=root,
            )
            if not value:
                raise RuntimeError("Cancelled")
            return value
        finally:
            root.destroy()
    return (getpass if secret else input)(label + " ")


async def login(client):
    if not GUI and not sys.stdin.isatty():
        raise RuntimeError("Use interactive terminal")
    await client.start(
        phone=lambda: asyncio.to_thread(prompt, "Phone with country code", False),
        code_callback=lambda: asyncio.to_thread(prompt, "Telegram login code"),
        password=lambda: asyncio.to_thread(prompt, "Two-step password"),
        max_attempts=3,
    )


async def channel(client, name, destination=False):
    target = int(name) if name.lstrip("-").isdigit() else name
    try:
        entity = await client.get_entity(target)
    except ValueError:
        await client.get_dialogs()
        entity = await client.get_entity(target)
    if not isinstance(entity, types.Channel):
        raise PermissionError("Target must be a Telegram channel or supergroup.")
    if entity.noforwards:
        label = "Destination" if destination else "Source"
        raise PermissionError(
            f"{label} channel has Telegram content protection (no-forwards) enabled."
        )
    if destination:
        if entity.broadcast and not (
            entity.creator or getattr(entity.admin_rights, "post_messages", False)
        ):
            raise PermissionError(
                "Admin permission required in the destination channel. "
                "Make your Telegram account an admin with 'Post Messages' permission and try again."
            )
        if not entity.broadcast and not (entity.creator or entity.admin_rights):
            banned = getattr(entity, "banned_rights", None) or getattr(
                entity, "default_banned_rights", None
            )
            if banned and getattr(banned, "send_messages", False):
                raise PermissionError(
                    "Permission required in the destination group. "
                    "Allow your Telegram account to send messages and try again."
                )
    return utils.get_peer_id(entity)


async def command(client, db, cmd):
    args = cmd.split()
    action = args[0]
    if action == "/add":
        _, src, dst, mode = args
        s = await channel(client, src)
        d = await channel(client, dst, True)
        if (
            s == d
            or db.execute(
                "SELECT 1 FROM routes WHERE src=? OR dst=?", (d, s)
            ).fetchone()
        ):
            return "Channel loop blocked. Keep source and destination sets separate."
        if mode not in ("all", "new"):
            raise ValueError()
        cursor = await latest(client, s)
        with db:
            rid = db.execute(
                "INSERT INTO routes(src,dst,cursor,initialized) VALUES(?,?,?,1)",
                (s, d, cursor),
            ).lastrowid
            if mode == "all":
                start(db, rid, 1, cursor)
        return "Route enabled."
    if action in ("/retry", "/skip"):
        _, number = args
        with db:
            changed = db.execute(
                """UPDATE jobs SET state=?,error='',retry_at=0,attempts=0 WHERE id=? AND missing=0
                              AND state IN ('review','failed')""",
                ("ready" if action == "/retry" else "skipped", int(number)),
            ).rowcount
        return "Updated." if changed else "No matching held job."
    rid = int(args[1])
    route = db.execute("SELECT * FROM routes WHERE id=?", (rid,)).fetchone()
    if not route:
        return "Unknown route."
    if action == "/progress":
        return progress(db, route)
    if action == "/history":
        if not route["initialized"]:
            route = await initialize(client, db, route)
        if len(args) == 4:
            lo, hi = map(int, args[2:])
            if not 1 <= lo <= hi <= route["cursor"]:
                return f"Use inclusive IDs between 1 and {route['cursor']}."
        elif len(args) == 2:
            lo, hi = 1, route["cursor"]
        else:
            return "Choose ID range and enter the first and last IDs."
        with db:
            start(db, rid, lo, hi)
        return f"Scanning IDs {lo}–{hi}. Existing queued posts remain."
    with db:
        if action in ("/pause", "/resume"):
            db.execute(
                "UPDATE routes SET enabled=? WHERE id=?", (action == "/resume", rid)
            )
        elif action in ("/hpause", "/hresume"):
            db.execute(
                "UPDATE routes SET paused=? WHERE id=?", (action == "/hpause", rid)
            )
        elif action == "/hstop" and args[2:] == ["confirm"]:
            db.execute(
                "UPDATE routes SET paused=1,pos=hi,generation=generation+1 WHERE id=?",
                (rid,),
            )
            db.execute(
                "UPDATE jobs SET state='stopped',retry_at=0 WHERE route=? AND history AND state IN ('ready','failed')",
                (rid,),
            )
        elif action == "/retryfailed":
            db.execute(
                "UPDATE jobs SET state='ready',retry_at=0,attempts=0,error='' WHERE route=? AND missing=0 AND state='failed'",
                (rid,),
            )
        elif action == "/schedule":
            spec = args[2]
            due = next_time(spec, time.time(), ZONE)
            db.execute(
                "UPDATE routes SET schedule=?,due=? WHERE id=?", (spec, due, rid)
            )
        elif action in ("/header", "/footer"):
            value = cmd.split(maxsplit=2)[2].replace("\\n", "\n")
            if len(value) > 500 or any(kind(u) for u in URL.findall(value)):
                raise ValueError()
            db.execute(
                "UPDATE routes SET " + action[1:] + "=? WHERE id=?",
                ("" if value == "-" else value, rid),
            )
        else:
            raise ValueError()
    return "Route updated."


def keypad_view(value, note=""):
    lines = ["Two-step verification", f"Code: {value if value else '(empty)'}"]
    if note:
        lines.append(note)
    lines.append("Tap digits below, then tap Verify ✓ (or type letters/symbols).")
    buttons = [
        [Button.inline("1", "2fa_d 1"), Button.inline("2", "2fa_d 2"), Button.inline("3", "2fa_d 3")],
        [Button.inline("4", "2fa_d 4"), Button.inline("5", "2fa_d 5"), Button.inline("6", "2fa_d 6")],
        [Button.inline("7", "2fa_d 7"), Button.inline("8", "2fa_d 8"), Button.inline("9", "2fa_d 9")],
        [Button.inline("⌫", "2fa_del"), Button.inline("0", "2fa_d 0"), Button.inline("Clear", "2fa_clr")],
        [Button.inline("Verify ✓", "2fa_ok"), Button.inline("Cancel", "2fa_cancel")],
    ]
    return "\n".join(lines), buttons


async def main():
    os.umask(0o077)
    Path("data").mkdir(exist_ok=True, mode=0o700)
    guard = acquire("data/relay.lock")
    sessions = SessionStore("data", os.getenv("SESSION_KEY"))
    API = (int(os.environ["API_ID"]), os.environ["API_HASH"])
    OWNER = int(os.environ["OWNER_ID"])

    def client():
        return TelegramClient(
            sessions.open(), *API, flood_sleep_threshold=0, request_retries=0
        )

    user = client()
    await user.connect()
    if "--login" in sys.argv:
        try:
            await login(user)
            await check_owner(user, OWNER)
            sessions.save(user)
        finally:
            await user.disconnect()
        return
    db = database("data/routes.db")
    admin = TelegramClient(MemorySession(), *API)
    await admin.start(bot_token=os.environ["BOT_TOKEN"])
    worker = None
    lock = asyncio.Lock()
    clones = None if os.getenv("RELAY_CHILD") else Clones()
    if clones:
        await clones.restore()
    ui = Dashboard(db, user, command, channel, clones)
    with db:
        put(db, "busy", 0)

    async def activate():
        nonlocal worker
        if worker is None or worker.done():
            await check_owner(user, OWNER)
            sessions.save(user)
            await user.get_dialogs()
            worker = asyncio.create_task(run(user, db))

    if await user.is_user_authorized():
        await activate()

    refresh_task = None
    awaiting_2fa = 0.0
    twofa_buf = ""

    async def refresh(event, cmd):
        for _ in range(20):
            await asyncio.sleep(30)
            if lock.locked() or ui.pending or ui.confirm:
                return
            try:
                async with lock:
                    text, buttons = await ui.handle(
                        cmd, True, worker is not None and not worker.done()
                    )
                    await event.edit(
                        text, buttons=buttons, parse_mode=None, link_preview=False
                    )
            except MessageNotModifiedError:
                continue
            except Exception:
                return

    @admin.on(events.NewMessage(incoming=True))
    @admin.on(events.CallbackQuery())
    async def handle(e):
        nonlocal user, worker, refresh_task, awaiting_2fa, twofa_buf
        if e.sender_id != OWNER or e.chat_id != OWNER:
            return
        callback = isinstance(e, events.CallbackQuery.Event)
        if callback:
            await e.answer()
        cmd = e.data.decode() if callback else (e.raw_text or "").strip()
        online = worker is not None and not worker.done()
        if refresh_task:
            refresh_task.cancel()
            refresh_task = None
        if lock.locked():
            await e.respond("Another action is running. Please wait.")
            return
        async with lock:
            try:
                cmd = cmd or "/start"
                if callback and cmd.startswith("2fa_"):
                    if not awaiting_2fa or time.monotonic() > awaiting_2fa:
                        awaiting_2fa = 0.0
                        twofa_buf = ""
                        text, buttons = ui.page(
                            "Two-step verification expired. Tap Connect account → QR again.",
                            [],
                        )
                    elif cmd.startswith("2fa_d "):
                        digit = cmd.split(" ", 1)[1]
                        if len(digit) == 1 and digit.isdigit() and len(twofa_buf) < 64:
                            twofa_buf += digit
                        awaiting_2fa = time.monotonic() + 180
                        text, buttons = keypad_view(twofa_buf)
                    elif cmd == "2fa_del":
                        twofa_buf = twofa_buf[:-1]
                        awaiting_2fa = time.monotonic() + 180
                        text, buttons = keypad_view(twofa_buf)
                    elif cmd == "2fa_clr":
                        twofa_buf = ""
                        awaiting_2fa = time.monotonic() + 180
                        text, buttons = keypad_view(twofa_buf)
                    elif cmd == "2fa_cancel":
                        awaiting_2fa = 0.0
                        twofa_buf = ""
                        text, buttons = ui.page("Two-step verification cancelled.", [])
                    elif cmd == "2fa_ok":
                        if not twofa_buf:
                            awaiting_2fa = time.monotonic() + 180
                            text, buttons = keypad_view(
                                twofa_buf, "Enter your password first."
                            )
                        else:
                            password = twofa_buf
                            twofa_buf = ""
                            try:
                                await user.sign_in(password=password)
                                await check_owner(user, OWNER, fresh=True)
                                awaiting_2fa = 0.0
                                await activate()
                                text, buttons = await ui.handle("home", True, True)
                            except PasswordHashInvalidError:
                                awaiting_2fa = time.monotonic() + 180
                                text, buttons = keypad_view(
                                    "", "Incorrect password. Try again."
                                )
                            except Exception:
                                awaiting_2fa = 0.0
                                raise
                    else:
                        text, buttons = keypad_view(twofa_buf)
                    try:
                        await e.edit(
                            text,
                            buttons=buttons,
                            parse_mode=None,
                            link_preview=False,
                        )
                    except MessageNotModifiedError:
                        pass
                    return
                if awaiting_2fa:
                    if time.monotonic() > awaiting_2fa:
                        awaiting_2fa = 0.0
                        twofa_buf = ""
                        if not callback:
                            await e.respond(
                                "Two-step verification expired. Tap Connect account → QR again.",
                                parse_mode=None,
                            )
                            return
                    elif callback:
                        awaiting_2fa = 0.0
                        twofa_buf = ""
                    else:
                        with suppress(RPCError, OSError):
                            await e.delete()
                        if cmd.lower() in ("/cancel", "cancel"):
                            awaiting_2fa = 0.0
                            twofa_buf = ""
                            text, buttons = ui.page(
                                "Two-step verification cancelled.", []
                            )
                        else:
                            try:
                                await user.sign_in(password=e.raw_text or "")
                                await check_owner(user, OWNER, fresh=True)
                                awaiting_2fa = 0.0
                                twofa_buf = ""
                                await activate()
                                text, buttons = await ui.handle("home", False, True)
                            except PasswordHashInvalidError:
                                awaiting_2fa = time.monotonic() + 180
                                text, buttons = keypad_view(
                                    "", "Incorrect two-step password. Try again or /cancel."
                                )
                            except Exception:
                                awaiting_2fa = 0.0
                                twofa_buf = ""
                                raise
                        await e.respond(
                            text,
                            buttons=buttons,
                            parse_mode=None,
                            link_preview=False,
                        )
                        return
                if callback and cmd == "close":
                    ui.pending = ui.confirm = None
                    await e.edit(
                        "DiskWala Relay",
                        buttons=[[Button.inline("Open dashboard", "home")]],
                    )
                    return
                if callback and cmd == "logout":
                    ui.pending = None
                    result = ui.verify(
                        "signout",
                        "Disconnect this Telegram user session? Queues will stay on disk.",
                        "account",
                    )
                elif (
                    callback
                    and cmd.startswith("yes ")
                    and ui.confirm
                    and ui.confirm[1] == "signout"
                ):
                    token, _, expiry = ui.confirm
                    ui.confirm = None
                    if (
                        token != cmd.split()[1]
                        or expiry < time.monotonic()
                        or get(db, "busy")
                    ):
                        result = ui.page(
                            "Wait for the worker to finish, then confirm logout again.",
                            [],
                        )
                    else:
                        if worker:
                            worker.cancel()
                            await asyncio.gather(worker, return_exceptions=True)
                        if not await user.log_out():
                            raise RuntimeError()
                        sessions.clear()
                        user = client()
                        ui.user = user
                        await user.connect()
                        result = await ui.handle("account", True, False)
                elif callback and cmd in ("login", "qr", "reconnect"):
                    ui.pending = ui.confirm = None
                    if cmd == "reconnect" and not get(db, "busy"):
                        if worker:
                            worker.cancel()
                            await asyncio.gather(worker, return_exceptions=True)
                        await user.disconnect()
                        await user.connect()
                    ready = await user.is_user_authorized()
                    if not ready and cmd == "qr":

                        async def local_password():
                            return await asyncio.to_thread(prompt, "Two-step password")

                        ready = await connect_qr(
                            user,
                            admin,
                            OWNER,
                            local_password if GUI or sys.stdin.isatty() else None,
                        )
                    elif not ready and cmd == "login":
                        await admin.send_message(
                            OWNER,
                            "Complete login on the host. Never send passwords here.",
                        )
                        await login(user)
                        ready = True
                    if ready:
                        await activate()
                        result = await ui.handle("home", True, True)
                    else:
                        awaiting_2fa = time.monotonic() + 180
                        twofa_buf = ""
                        result = keypad_view(twofa_buf)
                else:
                    result = await ui.handle(cmd, callback, online)
                if result is None:
                    return
                text, buttons = result
                if callback and cmd.split()[0] in (
                    "stats",
                    "monitor",
                    "progress",
                    "queue",
                    "home",
                ):
                    refresh_task = asyncio.create_task(refresh(e, cmd))
            except PermissionError as exc:
                text, buttons = ui.page(str(exc), [])
            except TimeoutError:
                text, buttons = ui.page("Request expired. Try again.", [])
            except Exception as exc:
                text, buttons = ui.page(
                    f"Action failed ({type(exc).__name__}). Check input, account and channel permissions.",
                    [],
                )
            try:
                await (e.edit if callback else e.respond)(
                    text, buttons=buttons, parse_mode=None, link_preview=False
                )
            except MessageNotModifiedError:
                pass

    try:
        await admin.run_until_disconnected()
    finally:
        if refresh_task:
            refresh_task.cancel()
        if clones:
            await clones.close()
        if worker:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await user.disconnect()
        guard.close()


if __name__ == "__main__":
    asyncio.run(main())
