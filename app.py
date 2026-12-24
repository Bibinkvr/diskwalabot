import asyncio
import os
import sys
import time
from getpass import getpass
from pathlib import Path

from dotenv import load_dotenv
from telethon import Button, TelegramClient, events, types, utils
from telethon.errors import MessageNotModifiedError
from telethon.sessions import MemorySession

load_dotenv()
from account import check_owner, connect_qr
from core import URL, database, kind, next_time
from worker import ZONE, run

os.umask(0o077)
Path("data").mkdir(exist_ok=True, mode=0o700)
API = (int(os.environ["API_ID"]), os.environ["API_HASH"])
OWNER = int(os.environ["OWNER_ID"])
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
    if not isinstance(entity, types.Channel) or entity.noforwards:
        raise ValueError()
    if (
        destination
        and entity.broadcast
        and not (entity.creator or getattr(entity.admin_rights, "post_messages", False))
    ):
        raise ValueError()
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
        if mode == "new":
            latest = await client.get_messages(s, limit=1)
            cursor = latest[0].id if latest else 0
        elif mode == "all":
            cursor = 0
        else:
            raise ValueError()
        with db:
            db.execute(
                "INSERT INTO routes(src,dst,cursor) VALUES(?,?,?)", (s, d, cursor)
            )
        return "Route enabled."
    if action in ("/retry", "/skip"):
        _, number = args
        with db:
            changed = db.execute(
                """UPDATE jobs SET state=?,error='' WHERE id=?
                              AND state IN ('review','failed')""",
                ("ready" if action == "/retry" else "skipped", int(number)),
            ).rowcount
        return "Updated." if changed else "No matching held job."
    rid = int(args[1])
    if not db.execute("SELECT id FROM routes WHERE id=?", (rid,)).fetchone():
        return "Unknown route."
    with db:
        if action in ("/pause", "/resume"):
            db.execute(
                "UPDATE routes SET enabled=? WHERE id=?", (action == "/resume", rid)
            )
        elif action == "/history":
            db.execute("UPDATE routes SET cursor=0 WHERE id=?", (rid,))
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


def panel(db, online, page=0):
    rows = db.execute(
        "SELECT * FROM routes ORDER BY id LIMIT 6 OFFSET ?", (page * 5,)
    ).fetchall()
    lines = ["Relay • " + ("connected" if online else "disconnected") + " • " + ZONE]
    buttons = []
    for r in rows[:5]:
        counts = " ".join(
            f"{s} {n}"
            for s, n in db.execute(
                "SELECT state,count(*) FROM jobs WHERE route=? GROUP BY state",
                (r["id"],),
            )
        )
        lines.append(
            f"#{r['id']}  {r['src']} → {r['dst']}\n{r['schedule']} • {counts or 'empty'} {r['error']}"
        )
        verb = "pause" if r["enabled"] else "resume"
        buttons.append(
            [
                Button.inline(f"{verb.title()} #{r['id']}", f"/{verb} {r['id']}"),
                Button.inline("Scan history", f"/history {r['id']}"),
            ]
        )
    nav = [Button.inline("Refresh", f"p{page}")]
    if page:
        nav.insert(0, Button.inline("‹", f"p{page - 1}"))
    if len(rows) > 5:
        nav.append(Button.inline("›", f"p{page + 1}"))
    buttons.extend(
        [
            nav,
            [
                Button.inline("Add / configure", "help"),
                Button.inline("Held jobs", "held"),
            ],
            [Button.inline("Account connected", "login")] if online else [
                Button.inline("Connect account • QR", "qr"),
                Button.inline("Local OTP", "login"),
            ],
        ]
    )
    return "\n\n".join(lines), buttons


HELP = """Use your private admin chat
/add @source -1001234567890 new
/add -1001234567890 @destination all
/schedule 1 09:00,18:30
/schedule 1 120
/header 1 Your title
/footer 1 Your footer
Use - to clear a template. Numbers above are route IDs.
After checking delivery use /retry JOB or /skip JOB.
/start opens the dashboard. Never send passwords or codes here."""


async def main():
    user = TelegramClient(
        "data/account", *API, flood_sleep_threshold=0, request_retries=0
    )
    await user.connect()
    if "--login" in sys.argv:
        try:
            await login(user)
            await check_owner(user, OWNER)
        finally:
            await user.disconnect()
        return
    db = database("data/routes.db")
    admin = TelegramClient(MemorySession(), *API)
    await admin.start(bot_token=os.environ["BOT_TOKEN"])
    worker = None
    lock = asyncio.Lock()

    async def activate():
        nonlocal worker
        if worker is None or worker.done():
            await check_owner(user, OWNER)
            await user.get_dialogs()
            worker = asyncio.create_task(run(user, db))

    if await user.is_user_authorized():
        await activate()

    @admin.on(events.NewMessage(incoming=True))
    @admin.on(events.CallbackQuery())
    async def handle(e):
        if e.sender_id != OWNER or e.chat_id != OWNER:
            return
        callback = isinstance(e, events.CallbackQuery.Event)
        if callback:
            await e.answer()
        cmd = e.data.decode() if callback else (e.raw_text or "").strip()
        online = worker is not None and not worker.done()
        page = 0
        note = ""
        try:
            if cmd in ("login", "qr") and callback:
                if online:
                    note = "Session active."
                elif lock.locked():
                    note = "Login already in progress."
                else:
                    async with lock:
                        ready = await user.is_user_authorized()
                        if not ready and cmd == "qr":
                            async def local_password():
                                return await asyncio.to_thread(prompt, "Two-step password")

                            ready = await connect_qr(
                                user, admin, OWNER,
                                local_password if GUI or sys.stdin.isatty() else None,
                            )
                            if not ready:
                                note = "Two-step verification required. Stop the service, run python app.py --login in a private terminal and restart."
                        elif not ready:
                            await admin.send_message(
                                OWNER, "Complete login on the host. Never enter codes in this chat."
                            )
                            await login(user)
                            ready = True
                        if ready:
                            await activate()
                            online = True
                            note = "Account connected. Relay is running."
            elif cmd == "help":
                note = HELP
            elif cmd == "held":
                note = (
                    "\n".join(
                        f"Job {i} • route {r} • {s} • {err}"
                        for i, r, s, err in db.execute(
                            "SELECT id,route,state,error FROM jobs WHERE state IN ('failed','review') ORDER BY id LIMIT 15"
                        )
                    )
                    or "No held jobs."
                )
            elif cmd.startswith("p") and cmd[1:].isdigit():
                page = int(cmd[1:])
            elif cmd.startswith("/") and cmd != "/start":
                note = await command(user, db, cmd) if online else "Sign in first."
            elif cmd != "/start":
                return
        except TimeoutError:
            note = "Login expired. Tap Connect account for a new QR."
        except PermissionError:
            note = "Account mismatch. Check OWNER_ID and restart Relay."
        except Exception as exc:  # noqa: BLE001 - isolate each job and expose only the error type
            note = (
                f"Action failed ({type(exc).__name__}). Check setup or command syntax."
            )
        text, buttons = panel(db, online, page)
        try:
            await (e.edit if callback else e.respond)(
                (note + "\n\n" + text).strip(), buttons=buttons, parse_mode=None
            )
        except MessageNotModifiedError:
            pass

    try:
        await admin.run_until_disconnected()
    finally:
        if worker:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await user.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
