import asyncio
import hmac
import os
import secrets
import sys
import time
from contextlib import suppress
from getpass import getpass
from pathlib import Path

from dotenv import load_dotenv
from telethon import Button, TelegramClient, events
from telethon.errors import MessageNotModifiedError, PasswordHashInvalidError, RPCError
from telethon.sessions import MemorySession

from backlog import initialize, latest, progress, start

load_dotenv(Path.cwd() / ".env")
from account import check_owner, connect_qr
from clones import Clones, TOKEN_RE, validate_bot_token
from controls import DEFAULT_ROUTE_LIMIT, get, put
from core import URL, database, kind, next_time
from dashboard import Dashboard
from delivery import Publisher, channel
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


async def command(client, db, cmd, *, bot=None):
    args = cmd.split()
    action = args[0]
    if action == "/add":
        _, src, dst, mode = args
        s = await channel(client, src)
        d = await channel(bot, dst, True)
        if (
            s == d
            or db.execute(
                "SELECT 1 FROM routes WHERE src=? OR dst=?", (d, s)
            ).fetchone()
        ):
            return "Channel loop blocked. Keep source and destination sets separate."
        if mode not in ("all", "new"):
            raise ValueError()
        if db.execute("SELECT 1 FROM routes WHERE src=? AND dst=?", (s, d)).fetchone():
            return (
                "This route already exists. Open Manage routes to change its settings."
            )
        cursor = await latest(client, s)
        with db:
            rid = db.execute(
                "INSERT INTO routes(src,dst,cursor,initialized,climit) VALUES(?,?,?,1,?)",
                (s, d, cursor, DEFAULT_ROUTE_LIMIT),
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
        max_id = max(route["cursor"] or 0, await latest(client, route["src"]))
        if len(args) == 4:
            lo, hi = map(int, args[2:])
            if not 1 <= lo <= hi <= max_id:
                return f"Use inclusive IDs between 1 and {max_id}."
        elif len(args) == 2:
            lo, hi = 1, max_id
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
            if action == "/hresume" and route["paused"]:
                db.execute(
                    "UPDATE jobs SET state='ready',attempts=0,retry_at=0,error='' WHERE state='stopped' AND route=? AND history=1 AND missing=0 AND CAST(ids AS INTEGER) BETWEEN ? AND ?",
                    (rid, route["lo"], route["hi"]),
                )
                if (
                    route["pos"] >= route["hi"]
                    and db.execute(
                        "SELECT 1 FROM settings WHERE key=?", (f"history-stop:{rid}",)
                    ).fetchone()
                ):
                    db.execute(
                        "UPDATE routes SET pos=?,generation=generation+1 WHERE id=?",
                        (get(db, f"history-stop:{rid}"), rid),
                    )
                db.execute("DELETE FROM settings WHERE key=?", (f"history-stop:{rid}",))
            db.execute(
                "UPDATE routes SET paused=? WHERE id=?", (action == "/hpause", rid)
            )
        elif action == "/hstop" and args[2:] == ["confirm"]:
            db.execute(
                "INSERT OR IGNORE INTO settings VALUES(?,?)",
                (f"history-stop:{rid}", route["pos"]),
            )
            db.execute(
                "UPDATE routes SET paused=1,pos=hi,generation=generation+1 WHERE id=?",
                (rid,),
            )
            db.execute(
                "UPDATE jobs SET state='stopped',retry_at=0 WHERE route=? AND history AND state IN ('ready','failed')",
                (rid,),
            )
        elif action == "/retryfailed":
            changed = db.execute(
                "UPDATE jobs SET state='ready',retry_at=0,attempts=0,error='' WHERE route=? AND missing=0 AND state='failed'",
                (rid,),
            ).rowcount
            return f"Queued {changed} failed jobs for retry."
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
    ui = Dashboard(db, user, command, channel, clones, bot=admin)
    with db:
        put(db, "busy", 0)

    async def activate():
        nonlocal worker
        if worker is None or worker.done():
            await check_owner(user, OWNER)
            sessions.save(user)
            await user.get_dialogs()
            worker = asyncio.create_task(run(user, db, Publisher(admin)))

    if await user.is_user_authorized():
        await activate()

    refresh_task = None
    ui.local_login = bool(GUI or sys.stdin.isatty())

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

    awaiting_bot = {}
    awaiting_pin = {}
    pin_fails = {}
    pending_clones = {}
    awaiting_2fa = 0.0
    twofa_buf = ""
    CLONE_PIN = os.getenv("CLONE_PIN", "").strip()

    @admin.on(events.NewMessage(incoming=True))
    @admin.on(events.CallbackQuery())
    async def handle(e):
        nonlocal user, worker, refresh_task, awaiting_2fa, twofa_buf
        callback = isinstance(e, events.CallbackQuery.Event)
        if e.sender_id != OWNER or e.chat_id != OWNER:
            if clones is None or not getattr(e, "is_private", False):
                return
            uid = e.sender_id
            if callback:
                with suppress(RPCError):
                    await e.answer()
                data = e.data.decode()
                if data == "selfbot_start":
                    if not CLONE_PIN:
                        await e.edit(
                            "Self-service bot cloning is currently disabled.",
                            parse_mode=None,
                        )
                        return
                    name = f"u_{uid}"
                    if name in clones.profiles():
                        bot_u = clones.get_bot_username(name)
                        label = f"@{bot_u}" if bot_u else name
                        await e.edit(
                            f"You already have a connected bot ({label}).\n"
                            "One account can connect only one clone bot. Disconnect it first.",
                            buttons=[[Button.inline(f"🔌 Disconnect {label}", "selfbot_disconnect")]],
                            parse_mode=None,
                        )
                        return
                    if len(clones.profiles()) >= clones.max_clones():
                        await e.edit(
                            "Sorry, the maximum number of bot clones is currently reached.",
                            parse_mode=None,
                        )
                        return
                    fails, locked_until = pin_fails.get(uid, (0, 0.0))
                    if locked_until > time.monotonic():
                        await e.edit(
                            "Too many wrong PIN attempts. Try again later.",
                            parse_mode=None,
                        )
                        return
                    awaiting_bot.pop(uid, None)
                    awaiting_pin[uid] = time.monotonic() + 300
                    await e.edit(
                        "Enter the security PIN to continue.\n"
                        "Your message will be deleted immediately.\n"
                        "Send /cancel to abort.",
                        buttons=[[Button.inline("Cancel", "selfbot_cancel")]],
                        parse_mode=None,
                    )
                elif data == "selfbot_disconnect":
                    name = f"u_{uid}"
                    if name not in clones.profiles():
                        await e.edit(
                            "No connected cloned bot found for your account.",
                            buttons=[[Button.inline("＋ Connect my bot", "selfbot_start")]],
                            parse_mode=None,
                        )
                        return
                    bot_u = clones.get_bot_username(name)
                    label = f"@{bot_u}" if bot_u else name
                    await e.edit(
                        f"Disconnect and stop {label}?\n"
                        "Your data folder stays saved on the server.",
                        buttons=[
                            [
                                Button.inline("✅ Confirm disconnect", "selfbot_disconnect_yes"),
                                Button.inline("Cancel", "selfbot_cancel"),
                            ]
                        ],
                        parse_mode=None,
                    )
                elif data == "selfbot_disconnect_yes":
                    name = f"u_{uid}"
                    awaiting_pin.pop(uid, None)
                    awaiting_bot.pop(uid, None)
                    if name not in clones.profiles():
                        await e.edit(
                            "No connected cloned bot found.",
                            buttons=[[Button.inline("＋ Connect my bot", "selfbot_start")]],
                            parse_mode=None,
                        )
                        return
                    await clones.archive(name)
                    await e.edit(
                        "Your cloned bot has been disconnected and stopped.",
                        buttons=[[Button.inline("＋ Connect my bot", "selfbot_start")]],
                        parse_mode=None,
                    )
                    with suppress(RPCError):
                        await admin.send_message(
                            OWNER,
                            f"User {uid} disconnected their cloned bot ({name}).",
                            parse_mode=None,
                        )
                elif data == "selfbot_cancel":
                    awaiting_pin.pop(uid, None)
                    awaiting_bot.pop(uid, None)
                    name = f"u_{uid}"
                    if name in clones.profiles():
                        bot_u = clones.get_bot_username(name)
                        label = f"@{bot_u}" if bot_u else name
                        btns = [
                            [Button.inline(f"🔌 Disconnect {label}", "selfbot_disconnect")],
                        ]
                        msg_text = f"Your cloned bot ({label}) is connected."
                    else:
                        btns = [[Button.inline("＋ Connect my bot", "selfbot_start")]]
                        msg_text = "Cancelled."
                    await e.edit(msg_text, buttons=btns, parse_mode=None)
                return
            text_in = (e.raw_text or "").strip()
            if uid in awaiting_pin:
                if time.monotonic() > awaiting_pin[uid]:
                    awaiting_pin.pop(uid, None)
                    await e.respond("PIN prompt expired. Send /connect to try again.", parse_mode=None)
                    return
                if text_in.lower() in ("/cancel", "cancel"):
                    awaiting_pin.pop(uid, None)
                    await e.respond(
                        "Cancelled.",
                        buttons=[[Button.inline("＋ Connect my bot", "selfbot_start")]],
                        parse_mode=None,
                    )
                    return
                with suppress(RPCError, OSError):
                    await e.delete()
                if not CLONE_PIN or not hmac.compare_digest(text_in, CLONE_PIN):
                    fails, _ = pin_fails.get(uid, (0, 0.0))
                    fails += 1
                    if fails >= 5:
                        awaiting_pin.pop(uid, None)
                        pin_fails[uid] = (0, time.monotonic() + 900)
                        await e.respond(
                            "Too many wrong PIN attempts. Locked for 15 minutes.",
                            parse_mode=None,
                        )
                    else:
                        pin_fails[uid] = (fails, 0.0)
                        await e.respond(
                            f"Incorrect security PIN ({5 - fails} tries left). Try again or send /cancel.",
                            parse_mode=None,
                        )
                    return
                awaiting_pin.pop(uid, None)
                pin_fails.pop(uid, None)
                awaiting_bot[uid] = time.monotonic() + 300
                await e.respond(
                    "PIN verified.\n"
                    "Create a bot with @BotFather, then send its BOT_TOKEN here.\n"
                    "Your message will be deleted immediately.\n"
                    "Send /cancel to abort.",
                    buttons=[[Button.inline("Cancel", "selfbot_cancel")]],
                    parse_mode=None,
                )
                return
            if uid in awaiting_bot:
                if time.monotonic() > awaiting_bot[uid]:
                    awaiting_bot.pop(uid, None)
                    await e.respond("Request expired. Send /connect to try again.", parse_mode=None)
                    return
                if text_in.lower() in ("/cancel", "cancel"):
                    awaiting_bot.pop(uid, None)
                    await e.respond(
                        "Cancelled.",
                        buttons=[[Button.inline("＋ Connect my bot", "selfbot_start")]],
                        parse_mode=None,
                    )
                    return
                with suppress(RPCError, OSError):
                    await e.delete()
                if not TOKEN_RE.fullmatch(text_in):
                    await e.respond(
                        "Invalid BOT_TOKEN format. Copy the full token from @BotFather (or send /cancel).",
                        parse_mode=None,
                    )
                    return
                if clones.token_in_use(text_in, ignore_name=f"u_{uid}"):
                    await e.respond(
                        "That bot token is already connected. Send a different token or /cancel.",
                        parse_mode=None,
                    )
                    return
                try:
                    bot_username = await validate_bot_token(text_in, API[0], API[1])
                except Exception:
                    await e.respond(
                        "Could not verify that BOT_TOKEN with Telegram. Double-check it and try again.",
                        parse_mode=None,
                    )
                    return
                awaiting_bot.pop(uid, None)
                req_id = secrets.token_hex(4)
                sender = await e.get_sender()
                label = (
                    getattr(sender, "username", None)
                    or getattr(sender, "first_name", None)
                    or str(uid)
                )
                pending_clones[req_id] = {
                    "owner_id": uid,
                    "label": str(label)[:40],
                    "bot_username": bot_username,
                    "token": text_in,
                    "expires": time.monotonic() + 3600,
                }
                await e.respond(
                    f"Request submitted for @{bot_username}.\nWaiting for owner approval.",
                    parse_mode=None,
                )
                await admin.send_message(
                    OWNER,
                    f"New bot clone request\n"
                    f"User: {label} ({uid})\n"
                    f"Bot: @{bot_username}\n"
                    f"Slots: {len(clones.profiles())}/{clones.max_clones()}",
                    buttons=[
                        [
                            Button.inline("✅ Approve", f"c_approve {req_id}"),
                            Button.inline("❌ Reject", f"c_reject {req_id}"),
                        ]
                    ],
                    parse_mode=None,
                )
                return
            if text_in.startswith(("/start", "/connect")):
                name = f"u_{uid}"
                if name in clones.profiles():
                    proc = clones.children.get(name)
                    state = "running" if proc and proc.returncode is None else "stopped"
                    bot_u = clones.get_bot_username(name)
                    label = f"@{bot_u}" if bot_u else name
                    await e.respond(
                        f"Your cloned bot ({label}) is connected • {state}.\n"
                        "One account can connect only one clone bot.",
                        buttons=[
                            [Button.inline(f"🔌 Disconnect {label}", "selfbot_disconnect")],
                        ],
                        parse_mode=None,
                    )
                else:
                    await e.respond(
                        "Welcome to DiskWala Relay.\n"
                        "Create your own bot with @BotFather and connect it here to log in privately.",
                        buttons=[[Button.inline("＋ Connect my bot", "selfbot_start")]],
                        parse_mode=None,
                    )
            return
        if callback:
            with suppress(RPCError):
                await e.answer()
        cmd = e.data.decode() if callback else (e.raw_text or "").strip()
        online = worker is not None and not worker.done()
        if refresh_task:
            refresh_task.cancel()
            refresh_task = None
        if callback and clones is not None and cmd.startswith(("c_approve ", "c_reject ")):
            action, req_id = cmd.split(" ", 1)
            req = pending_clones.pop(req_id, None)
            if not req or time.monotonic() > req["expires"]:
                await e.edit("This clone request has expired or was already handled.", parse_mode=None)
                return
            if action == "c_reject":
                await e.edit(
                    f"Rejected clone request for @{req['bot_username']} (user {req['owner_id']}).",
                    parse_mode=None,
                )
                with suppress(RPCError):
                    await admin.send_message(
                        req["owner_id"],
                        f"Your request to connect @{req['bot_username']} was declined.",
                        parse_mode=None,
                    )
                return
            try:
                old_name = f"u_{req['owner_id']}"
                if old_name in clones.children:
                    await clones.stop(old_name)
                name = clones.create_user_clone(
                    req["owner_id"],
                    req["token"],
                    API[0],
                    API[1],
                    bot_username=req["bot_username"],
                )
                await clones.launch(name)
            except Exception as exc:
                await e.edit(
                    f"Failed to launch @{req['bot_username']}: {type(exc).__name__}",
                    parse_mode=None,
                )
                return
            await e.edit(
                f"Approved & launched @{req['bot_username']} ({name}) for user {req['owner_id']}.",
                parse_mode=None,
            )
            with suppress(RPCError):
                await admin.send_message(
                    req["owner_id"],
                    f"Approved! Open @{req['bot_username']}, send /start, and tap Connect account • QR to log in privately.",
                    parse_mode=None,
                )
            return
        if lock.locked() and not (callback and cmd.startswith("field ")):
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
                            "Two-step verification expired. Tap Connect account • QR again.",
                            [[Button.inline("Account", "account")]],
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
                        text, buttons = ui.page(
                            "Two-step verification cancelled.",
                            [[Button.inline("Account", "account")]],
                        )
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
                                "Two-step verification expired. Tap Connect account • QR again.",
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
                                "Two-step verification cancelled.",
                                [[Button.inline("Account", "account")]],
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
                    if cmd == "reconnect" and get(db, "busy"):
                        await e.edit(
                            "Worker is busy. Wait for this cycle to finish before reconnecting.",
                            buttons=[
                                [
                                    Button.inline("Retry reconnect", "reconnect"),
                                    Button.inline("Dashboard", "home"),
                                ]
                            ],
                        )
                        return
                    if cmd == "reconnect":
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
                    elif not ready and cmd == "login" and ui.local_login:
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
            except RPCError:
                if not callback:
                    raise
                await e.respond(
                    text, buttons=buttons, parse_mode=None, link_preview=False
                )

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
