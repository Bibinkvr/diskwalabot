"""Private Telegram navigation. Callback data contains IDs and actions only."""

import json
import re
import secrets
import time

from telethon import Button

from backlog import latest, progress, start
from controls import (
    DEFAULT_ROUTE_LIMIT,
    batch_pending,
    get,
    names,
    options,
    put,
    reset_day,
    set_limits,
    window,
)
from core import URL, kind, next_time
from groups import prepared, upcoming
from route_panel import RoutePanel
from worker import ZONE, pool


def b(label, action):
    return Button.inline(label, action)


def nav(page, total, action, size=6):
    row = []
    if page:
        row.append(b("‹ Previous", f"{action} {page - 1}"))
    row.append(
        b(f"{page + 1}/{max(1, (total + size - 1) // size)} ↻", f"{action} {page}")
    )
    if (page + 1) * size < total:
        row.append(b("Next ›", f"{action} {page + 1}"))
    return row


def route_name(r):
    if r["label"]:
        return f"#{r['id']}  {r['label']}"
    if r["parent"]:
        return f"#{r['id']} • Source {r['src']} in #{r['parent']}"
    return f"#{r['id']}  {str(r['src_title'] or r['src'])[:18]} → {str(r['dst_title'] or r['dst'])[:18]}"


def channel_link(peer_id, entity=None):
    username = getattr(entity, "username", None) if entity is not None else None
    if isinstance(username, str) and username:
        return f"https://t.me/{username}"
    text = str(peer_id)
    if text.startswith("-100") and text[4:].isdigit():
        return f"https://t.me/c/{text[4:]}/1"
    return text


def counts(db, rid=0):
    return (
        " · ".join(
            f"{s} {n}"
            for s, n in db.execute(
                """SELECT CASE WHEN state='ready' AND payload!='' THEN 'converted'
        WHEN state='failed' AND retry_at>0 THEN 'retrying' ELSE state END label,count(*) FROM jobs
        WHERE ?=0 OR route=? GROUP BY label ORDER BY label""",
                (rid, rid),
            )
        )
        or "No jobs"
    )


class Dashboard(RoutePanel):
    def __init__(self, db, user, command, channel, clones=None, *, bot):
        self.bot = bot
        self.db, self.user, self.command, self.channel, self.clones = (
            db,
            user,
            command,
            channel,
            clones,
        )
        self.pending = None
        self.confirm = None
        self.local_login = False

    def route(self, rid):
        r = self.db.execute("SELECT * FROM routes WHERE id=?", (rid,)).fetchone()
        if not r:
            raise ValueError("Route missing")
        return r

    def ask(self, action, prompt, back):
        self.pending = (time.monotonic() + 300, action)
        self.form_token = secrets.token_hex(5)
        self.value = ""
        self.prompt = prompt
        self.back = back
        return self.form()

    def form(self, error=""):
        action = self.pending[1].split()[0]
        rows = []

        def key(label, code):
            return b(label, f"field {self.form_token} {code}")

        if action in ("source", "destination", "register"):
            rows.append([key("Choose from my channels", "pick0")])
        if action in (
            "first",
            "range",
            "limits",
            "speed",
            "window",
            "shared",
            "capacity",
        ):
            rows.extend(
                [[key(n, n) for n in digits] for digits in ("123", "456", "789")]
            )
            rows.append([key("⌫", "erase"), key("0", "0"), key("Clear", "reset")])
            if action in ("range", "limits"):
                rows.append([key("Next number", "space")])
            if action in ("window", "speed"):
                symbol = "-" if action == "window" else ","
                rows.append([key(":", ":"), key(symbol, symbol)])
            rows.append([key("✓ Apply", "apply")])
        rows.append([b("Cancel", self.back)])
        return self.prompt + "\n" + (
            self.value + " ▏" if self.value else ""
        ) + "\n" + error + "\nExpires in five minutes.", rows

    async def field(self, cmd):
        _, token, key = cmd.split()
        if (
            not self.pending
            or token != self.form_token
            or time.monotonic() > self.pending[0]
        ):
            return self.page("This input expired. Open the setting again.", [])
        action = self.pending[1]
        if key.startswith("pick"):
            page = int(key[4:])
            destination = action.startswith("destination")
            registry_dest = action in ("register destination", "register user")
            dialogs = [
                d
                for d in await self.user.get_dialogs()
                if d.is_channel
                and (
                    d.id != int(action.split()[1])
                    if destination
                    else registry_dest or not getattr(d.entity, "noforwards", False)
                )
            ]
            prefix = "field " + token + " "
            rows = [
                [b(f"{d.name[:26]} · {d.id}", prefix + "id" + str(d.id))]
                for d in dialogs[page * 7 : page * 7 + 7]
            ]
            navrow = []
            if page:
                navrow.append(b("‹ Previous", prefix + f"pick{page - 1}"))
            if (page + 1) * 7 < len(dialogs):
                navrow.append(b("Next ›", prefix + f"pick{page + 1}"))
            if navrow:
                rows.append(navrow)
            rows.append([b("Cancel", self.back)])
            return (
                "Select a channel or send its ID. Posting rights are checked for the selected sender."
                if dialogs
                else "No eligible channels found. Send the channel ID or username."
            ), rows
        if key.startswith("id"):
            value = str(int(key[2:]))
        elif key == "apply":
            value = self.value.strip()
        else:
            if key == "erase":
                self.value = self.value[:-1]
            elif key == "reset":
                self.value = ""
            elif key == "space":
                self.value = self.value.rstrip() + " "
            elif len(key) == 1 and key in "0123456789:-," and len(self.value) < 100:
                self.value += key
            return self.form()
        if not value:
            return self.form("Enter a value first.")
        try:
            result = await self.input(action, value)
        except ValueError:
            return self.form("Check the value and try again.")
        if self.pending and self.pending[1] == action:
            self.pending = None
        if isinstance(result, tuple):
            return result
        return await self.handle(result, True, True)

    def verify(self, action, text, back):
        token = secrets.token_hex(6)
        self.confirm = (token, action, time.monotonic() + 60)
        return text, [[b("Confirm", f"yes {token}"), b("Cancel", back)]]

    def page(self, text, rows, back="home"):
        footer = [b("🏠 Dashboard", "home")]
        if back != "home":
            footer.insert(0, b("‹ Back", back))
        return text[:3800], rows + [footer]

    async def bulk(self, raw):
        db = self.db
        staged = []
        for line in raw.splitlines():
            if not line.strip() or line.strip().startswith(("#", "//", "/*")):
                continue
            parts = re.sub(r"->|=>|,|[|]", " ", line).split()
            if len(parts) not in (2, 3) or len(staged) >= 30:
                raise ValueError()
            src = await self.channel(self.user, parts[0])
            dst = await self.channel(self.bot, parts[1], True)
            end = await latest(self.user, src)
            lo = int(parts[2]) if len(parts) == 3 else (1 if end else None)
            if lo is not None and not 1 <= lo <= end:
                raise ValueError()
            staged.append((src, dst, lo, end))
        if not staged:
            raise ValueError()
        with db:
            for src, dst, lo, end in staged:
                if (
                    src == dst
                    or db.execute(
                        "SELECT 1 FROM routes WHERE src=? OR dst=?", (dst, src)
                    ).fetchone()
                ):
                    raise ValueError()
                db.execute(
                    "INSERT OR IGNORE INTO routes(src,dst,cursor,initialized,climit) VALUES(?,?,?,1,?)",
                    (src, dst, end, DEFAULT_ROUTE_LIMIT),
                )
                rid = db.execute(
                    "SELECT id FROM routes WHERE src=? AND dst=?", (src, dst)
                ).fetchone()[0]
                if lo:
                    start(db, rid, lo, end)
        return len(staged)

    async def input(self, action, value):
        db = self.db
        op, *args = action.split()
        rid = int(args[0]) if args and args[0].isdigit() else 0
        if op in ("register", "capacity", "rename", "fetchlink"):
            return await self.route_input(op, args, value)
        if op == "newprofile" and self.clones:
            self.clones.create(value)
            return self.page(
                f"Created data/clones/{value}/.env. Fill in the credentials privately on the server, then choose Start.",
                [],
                "clones",
            )
        if op == "shared":
            limit = int(value)
            if not 0 <= limit <= 1000:
                raise ValueError()
            with db:
                put(db, f"source:{self.route(rid)['src']}", limit)
            return f"limits {rid}"
        if op == "source":
            src = await self.channel(self.user, value)
            return self.ask(
                f"destination {src}",
                "Select the destination or send its @name or ID. The dashboard bot needs admin rights with Post Messages.",
                "routes",
            )
        if op == "destination":
            dst = await self.channel(self.bot, value, True)
            key = f"{args[0]} {dst}"
            return self.page(
                f"{args[0]} → {dst}\nChoose the first post.",
                [
                    [
                        b("All history + live", f"create {key} all"),
                        b("Live only", f"create {key} new"),
                    ],
                    [b("Start at ID", f"begin {key}")],
                ],
                "routes",
            )
        if op == "first":
            await self.bulk(f"{args[0]} {args[1]} {int(value)}")
            return "routes"
        if op == "bulk":
            n = await self.bulk(value)
            return self.page(
                f"Saved {n} route entries.", [[b("Open routes", "routes")]]
            )
        if op == "range":
            return self.page(
                await self.command(self.user, db, f"/history {rid} {value}"),
                [[b("Progress", f"progress {rid}")]],
                f"route {rid}",
            )
        if op in ("editpool", "append"):
            provider = args[0]
            entries = [x.strip().lstrip("@") for x in value.split(",")]
            if op == "append":
                entries = names(db, provider, pool(provider)) + entries
            if len(entries) > 12:
                raise ValueError()
            verified = []
            for entry in entries:
                if not re.fullmatch(r"[A-Za-z0-9_]{4,32}", entry):
                    raise ValueError()
                obj = await self.user.get_entity("@" + entry)
                if not getattr(obj, "bot", False):
                    raise ValueError()
                if obj.username not in verified:
                    verified.append(obj.username)
            return self.verify(
                "poolset " + provider + " " + ",".join(verified),
                "These bots will receive posts and links. Confirm the trusted "
                + provider.upper()
                + " pool\n"
                + ", ".join(verified),
                f"pool {provider}",
            )
        if rid:
            self.route(rid)
        with db:
            if op == "limits":
                c, f = map(int, value.split())
                set_limits(db, rid, c, f)
            elif op == "window":
                db.execute(
                    "UPDATE routes SET hours=? WHERE ?=0 OR id=?",
                    (window(value), rid, rid),
                )
            elif op == "speed":
                if value.isdigit() and int(value) > 86400:
                    raise ValueError()
                due = next_time(value, time.time(), ZONE)
                db.execute(
                    "UPDATE routes SET schedule=?,due=?,instant_f=0 WHERE ?=0 OR id=?",
                    (value, due, rid, rid),
                )
            elif op in ("remove", "header", "footer"):
                if len(value) > 500:
                    raise ValueError()
                rules = options(db, rid)
                if op == "remove":
                    rules.setdefault("remove", []).append(value)
                    if len(rules["remove"]) > 20:
                        raise ValueError()
                elif any(kind(url) for url in URL.findall(value)):
                    raise ValueError()
                elif rid:
                    db.execute(
                        f"UPDATE routes SET {op}=? WHERE id=?",
                        ("" if value == "-" else value, rid),
                    )
                else:
                    rules[op] = "" if value == "-" else value
                put(db, f"format:{rid}", json.dumps(rules))
                return f"filters {rid}"
            else:
                raise ValueError()
        return f"route {rid}" if rid else "config"

    async def handle(self, cmd, callback, online):
        db = self.db
        if callback and cmd.startswith("field "):
            return await self.field(cmd)
        if not callback:
            if self.pending and not cmd.startswith("/"):
                expiry, action = self.pending
                if time.monotonic() > expiry or not cmd:
                    self.pending = None
                    return self.page("Input expired.", [])
                try:
                    result = await self.input(action, cmd)
                except ValueError:
                    return self.form("Check the value and try again.")
                if isinstance(result, tuple):
                    if self.pending and self.pending[1] == action:
                        self.pending = None
                    return result
                cmd = result
            else:
                cmd = "home"
        self.pending = None
        if cmd.startswith("/"):
            cmd = "home"
        op, *args = cmd.split()
        if op in {
            "scanall",
            "archiveconfirmed",
            "unpin",
            "switchsender",
            "wipe",
            "resetroute",
            "delete",
            "routesclear",
            "statsreset",
            "clear",
            "filtersclear",
            "poolset",
            "history",
            "stop",
            "retry",
            "skip",
        }:
            raise PermissionError()
        if op == "yes":
            confirmation = self.confirm
            self.confirm = None
            if (
                not confirmation
                or confirmation[0] != args[0]
                or time.monotonic() > confirmation[2]
            ):
                return self.page("Confirmation expired.", [])
            op, *args = confirmation[1].split()
        else:
            self.confirm = None
        rid = int(args[0]) if args and args[0].isdigit() else 0
        back = f"route {rid}" if rid else "config"
        with db:
            reset_day(db, time.time())
        if not online and op in (
            "source",
            "bulk",
            "chats",
            "probe",
            "append",
            "editpool",
            "create",
            "begin",
            "history",
            "range",
            "scanall",
            "boost",
        ):
            return self.page(
                "Connect your Telegram account to continue.",
                [[b("Connect account", "account")]],
            )
        if op in (
            "book",
            "register",
            "forget",
            "pickdst",
            "pair",
            "info",
            "group",
            "members",
            "unpin",
            "preview",
            "bind",
            "join",
            "leave",
            "mode",
            "switchsender",
            "pilot",
            "capacity",
            "rename",
            "fetchlink",
        ):
            if not online and op in (
                "register",
                "pair",
                "bind",
                "switchsender",
                "fetchlink",
            ):
                return self.page("Connect your account first.", [], "account")
            return await self.panel(op, args, online, nav)
        if op == "home":
            total, active, c, f = db.execute(
                "SELECT count(*),sum(enabled),(SELECT sum(converted) FROM routes),(SELECT sum(published) FROM routes) FROM routes WHERE parent=0"
            ).fetchone()
            wait = max(0, int(get(db, "wait_until") - time.time()))
            text = f"DiskWala Relay  •  {ZONE}\n\nRoutes  {active or 0}/{total} active\nToday  {c or 0} converted   ·   {f or 0} sent\n{counts(db)}"
            text += "\n" + upcoming(db)
            full = db.execute(
                "SELECT count(*) FROM effective WHERE parent=0 AND enabled AND climit>0 AND converted>=climit"
            ).fetchone()[0]
            if full:
                text += f"\nRoutes at conversion limit: {full}. Scanning continues until reset at midnight."
            if get(db, "busy"):
                text += "\nWorker active"
            if wait:
                text += f"\nTelegram cooldown  {wait}s"
            if get(db, "batch"):
                text += "\nPreparing posts • " + (
                    "all eligible routes"
                    if get(db, "batch") == 1
                    else "routes with daily limits"
                )
            rows = [
                [
                    b(
                        "🟢 Account connected" if online else "🔑 Connect account",
                        "account",
                    ),
                    b(
                        "▶ Resume relay" if get(db, "paused") else "⏸ Pause relay",
                        "toggle",
                    ),
                ],
                [b("📂 Manage routes", "routes"), b("🌐 Connections", "monitor")],
                [b("📊 Statistics", "stats"), b("📋 All queues", "queue")],
                [b("📏 Bulk limits", "limits 0"), b("⏱ Posting time", "time 0")],
                [b("⚙ Global config", "config"), b("🤖 Converter bots", "pools")],
                [b("Owner tools", "owner"), b("Help", "help")],
                [b("↻ Refresh", "home"), b("Close", "close")],
            ]
            if online and active and not get(db, "paused") and not get(db, "storage"):
                modes = [
                    b(label, f"batch {value}")
                    for label, value in (
                        ("⚡ Convert all now", 1),
                        ("Convert to limits", 2),
                    )
                    if get(db, "batch") != value
                ]
                rows.insert(3, modes)
            if get(db, "storage"):
                rows.insert(0, [b("Storage full • reset", "storage")])
            if get(db, "batch"):
                rows.insert(1, [b("Stop preconversion", "batch 0")])
            return text, rows
        if op == "account":
            if online:
                return self.page(
                    "User session • connected",
                    [[b("Reconnect", "reconnect"), b("Log out", "logout")]],
                )
            choices = [b("Connect account • QR", "qr")]
            if self.local_login:
                choices.append(b("Local OTP", "login"))
            return self.page(
                "User session • offline. Use QR approval or run python app.py --login on the host with the service stopped.",
                [choices],
            )
        if op in ("routes", "monitor", "stats", "export"):
            page = rid
            total = db.execute("SELECT count(*) FROM routes").fetchone()[0]
            rows = []
            lines = [
                {
                    "routes": "Manage routes",
                    "monitor": "Connection monitor",
                    "stats": "Daily statistics",
                    "export": "Route sets • source destination",
                }[op]
            ]
            if op == "stats":
                sent = db.execute(
                    "SELECT count(*) FROM jobs WHERE state='done' AND finished>=?",
                    (get(db, "since"),),
                ).fetchone()[0]
                lines.append(f"Published since reset • {sent}")
            if op == "routes":
                rows = [
                    [b("＋ Add route", "source"), b("Bulk add", "bulk")],
                    [b("Channel IDs", "chats"), b("Route sets", "export")],
                    [
                        b("Sources", "book source"),
                        b("Destinations", "book destination"),
                    ],
                    [b("User destinations", "book user")],
                    [b("Scan all sources", "confirm scanall 0")],
                ]
            page_routes = list(
                db.execute(
                    "SELECT * FROM routes ORDER BY id LIMIT 6 OFFSET ?", (page * 6,)
                )
            )
            if online and op in ("routes", "stats", "monitor"):
                for idx, r in enumerate(page_routes):
                    if r["src_title"] and r["dst_title"]:
                        continue
                    src_t, dst_t = r["src_title"], r["dst_title"]
                    if not src_t:
                        try:
                            ent = await self.user.get_entity(r["src"])
                            t = getattr(ent, "title", None)
                            if isinstance(t, str) and t:
                                src_t = t
                        except Exception:
                            pass
                    if not dst_t:
                        try:
                            ent = await self.user.get_entity(r["dst"])
                            t = getattr(ent, "title", None)
                            if isinstance(t, str) and t:
                                dst_t = t
                        except Exception:
                            pass
                    if src_t != r["src_title"] or dst_t != r["dst_title"]:
                        with db:
                            db.execute(
                                "UPDATE routes SET src_title=?,dst_title=? WHERE id=?",
                                (src_t, dst_t, r["id"]),
                            )
                        page_routes[idx] = self.route(r["id"])
            for r in page_routes:
                if op == "routes" and not r["parent"]:
                    lines.append(
                        f"{route_name(r)} • {prepared(db, r['id'])}/{r['capacity']} prepared"
                    )
                if op == "export":
                    lines.append(f"{r['src']} {r['dst']}")
                    continue
                if op == "stats":
                    lines.append(
                        f"#{r['id']} • C {r['converted']}/{r['climit'] or '∞'}  F {r['published']}/{r['flimit'] or '∞'}\n{counts(db, r['id'])}"
                    )
                if op == "monitor":
                    lines.append(
                        f"#{r['id']}  {r['error'] or ('Monitoring' if r['enabled'] else 'Paused')} • last ID {r['cursor']}"
                    )
                rows.append(
                    [
                        b(
                            ("⏸ " if not r["enabled"] else "● ") + route_name(r),
                            f"route {r['id']}",
                        )
                    ]
                )
            rows.append(nav(page, total, op))
            return self.page("\n".join(lines), rows)
        if op == "chats":
            if not online:
                return self.page("Connect first.", [])
            dialogs = [d for d in await self.user.get_dialogs() if d.is_channel]
            return self.page(
                "Channel IDs\n"
                + "\n".join(
                    f"{d.id}  {d.name}" for d in dialogs[rid * 10 : rid * 10 + 10]
                ),
                [nav(rid, len(dialogs), "chats", 10)],
                "routes",
            )
        if op in ("route", "progress"):
            r = self.route(rid)
            if not r["parent"]:
                r = db.execute("SELECT * FROM effective WHERE id=?", (rid,)).fetchone()
            src_entity = dst_entity = None
            if op == "route" and online:
                try:
                    src_entity = await self.user.get_entity(r["src"])
                except Exception:
                    pass
                try:
                    dst_entity = await self.user.get_entity(r["dst"])
                except Exception:
                    pass
                new_src = getattr(src_entity, "title", None)
                new_dst = getattr(dst_entity, "title", None)
                if (isinstance(new_src, str) and new_src) or (
                    isinstance(new_dst, str) and new_dst
                ):
                    src_t = (
                        new_src
                        if isinstance(new_src, str) and new_src
                        else r["src_title"]
                    )
                    dst_t = (
                        new_dst
                        if isinstance(new_dst, str) and new_dst
                        else r["dst_title"]
                    )
                    with db:
                        db.execute(
                            "UPDATE routes SET src_title=?,dst_title=? WHERE id=?",
                            (src_t, dst_t, rid),
                        )
                    r = self.route(rid)
                    if not r["parent"]:
                        r = db.execute(
                            "SELECT * FROM effective WHERE id=?", (rid,)
                        ).fetchone()
            src_label = r["src_title"] or str(r["src"])
            dst_label = r["dst_title"] or str(r["dst"])
            text = (
                f"{route_name(r)}\n"
                f"Source: {src_label}\n"
                f"  {channel_link(r['src'], src_entity)}\n"
                f"Destination: {dst_label}\n"
                f"  {channel_link(r['dst'], dst_entity)}\n"
                f"{counts(db, rid)}\n"
                f"Today  C {r['converted']}/{r['climit'] or '∞'}  •  F {r['published']}/{r['flimit'] or '∞'}\n"
                f"Schedule  {r['schedule']}  •  {r['hours'] or 'all day'}\n{r['error']}"
            )
            if op == "route" and r["parent"]:
                return self.page(
                    text + f"\nUses settings from route #{r['parent']}",
                    [
                        [
                            b("Group settings", f"group {r['parent']}"),
                            b("Old posts", f"progress {rid}"),
                        ],
                        [
                            b(
                                "Pause source" if r["enabled"] else "Enable source",
                                f"{'pause' if r['enabled'] else 'resume'} {rid}",
                            ),
                            b("Jobs", f"queue 0 {rid}"),
                        ],
                    ],
                    "routes",
                )
            if op == "route":
                text += f"\nPrepared {prepared(db, rid)}/{r['capacity']} • Publisher {'User' if r['as_user'] else 'Bot'}"
            if r["instant_c"] == 2:
                text += "\nOne-time conversion is active."
            if op == "progress":
                return self.page(
                    progress(db, r),
                    [
                        [b("↻ Refresh", cmd), b("Retry failed", f"retryfailed {rid}")],
                        [
                            b(
                                "Resume history" if r["paused"] else "Pause history",
                                f"{'hresume' if r['paused'] else 'hpause'} {rid}",
                            ),
                            b("Stop", f"confirm stop {rid}"),
                        ],
                        [
                            b("Scan all", f"confirm history {rid}"),
                            b("Choose ID range", f"range {rid}"),
                        ],
                    ],
                    back,
                )
            return self.page(
                text,
                [
                    [
                        b(
                            "Pause route" if r["enabled"] else "Enable route",
                            f"{'pause' if r['enabled'] else 'resume'} {rid}",
                        ),
                        b("Check connection", f"probe {rid}"),
                    ],
                    [
                        b(
                            "Instant convert " + ("ON" if r["instant_c"] else "OFF"),
                            f"flipc {rid}",
                        ),
                        b(
                            "Instant send " + ("ON" if r["instant_f"] else "OFF"),
                            f"flipf {rid}",
                        ),
                    ],
                    [
                        *(
                            [b("Convert queue now", f"boost {rid}")]
                            if r["enabled"] and not r["instant_c"]
                            else []
                        ),
                        b("Old posts", f"progress {rid}"),
                    ],
                    [b("Time & interval", f"time {rid}"), b("Limits", f"limits {rid}")],
                    [
                        b("Filters & caption", f"filters {rid}"),
                        b("Jobs", f"queue 0 {rid}"),
                    ],
                    [
                        b("Route settings & sources", f"group {rid}"),
                        b("Fetch by link", f"fetchlink {rid}"),
                    ],
                    [
                        b("Reset route", f"confirm resetroute {rid}"),
                        b("Disconnect", f"confirm delete {rid}"),
                    ],
                ],
                "routes",
            )
        if op == "recheck":
            with db:
                changed = db.execute(
                    """UPDATE jobs SET state='ready',error='',attempts=0,retry_at=0
                       WHERE id=? AND state='duplicate' AND missing=0""",
                    (rid,),
                ).rowcount
            return self.page(
                "Queued for another duplicate check. Existing deliveries stay blocked."
                if changed
                else "This job is no longer available for rechecking.",
                [],
                "queue",
            )
        if op == "queue":
            scope = int(args[1]) if len(args) > 1 else 0
            status = args[2] if len(args) > 2 else "pending"
            clause = {
                "pending": "state NOT IN ('done','deleted','skipped','stopped','protected','duplicate')",
                "duplicates": "state='duplicate'",
                "skipped": "state='skipped'",
                "deleted": "missing=1",
                "held": "state IN ('review','failed','protected')",
                "sent": "state='done'",
                "cached": "payload!='' AND state='ready'",
            }[status]
            where = f" FROM jobs WHERE (?=0 OR route=?) AND {clause}"
            total = db.execute("SELECT count(*)" + where, (scope, scope)).fetchone()[0]
            last = max(0, (total - 1) // 6)
            rid = min(rid, last)
            lines = [
                counts(db, scope),
                f"{status.title()} • {total} • page {rid + 1}/{last + 1}",
            ]
            rows = [
                [
                    b(k.title(), f"queue 0 {scope} {k}")
                    for k in ("pending", "held", "cached", "sent")
                ],
                [
                    b(k.title(), f"queue 0 {scope} {k}")
                    for k in ("duplicates", "skipped", "deleted")
                ],
            ]
            for j in db.execute(
                "SELECT *"
                + where
                + " ORDER BY id "
                + ("DESC" if status == "sent" else "ASC")
                + " LIMIT 6 OFFSET ?",
                (scope, scope, rid * 6),
            ):
                state = (
                    "converted"
                    if j["payload"] and j["state"] == "ready"
                    else j["state"]
                )
                lines.append(
                    f"Job {j['id']} • #{j['route']} • {j['tag']} • {state} {j['error']}"
                )
                if state == "duplicate" and not j["missing"]:
                    rows.append([b(f"Recheck {j['id']}", f"recheck {j['id']}")])
                if state in ("failed", "review") and not j["missing"]:
                    rows.append(
                        [
                            b(f"Retry {j['id']}", f"confirm retry {j['id']}"),
                            b(f"Skip {j['id']}", f"confirm skip {j['id']}"),
                        ]
                    )
            pages = [b("Refresh", f"queue {rid} {scope} {status}")]
            if rid:
                pages.insert(0, b("‹ Previous", f"queue {rid - 1} {scope} {status}"))
            if rid < last:
                pages.append(b("Next ›", f"queue {rid + 1} {scope} {status}"))
            rows.append(pages)
            return self.page(
                "\n".join(lines), rows, f"route {scope}" if scope else "home"
            )
        if op in (
            "source",
            "bulk",
            "begin",
            "range",
            "editpool",
            "append",
            "remove",
            "header",
            "footer",
            "speed",
            "window",
            "custom",
        ):
            prompts = {
                "source": "Choose the source below or send its @name or -100 ID.",
                "bulk": "One pair per line, up to 30. Send source destination [first ID]. Without a start ID the full history is scanned.",
                "begin": "Send first message ID.",
                "range": "Enter the start ID, tap Next number, then enter the end ID. Both are included.",
                "editpool": "Send trusted bot usernames separated by commas.",
                "append": "Send a trusted bot username.",
                "remove": "Send literal text to remove from captions.",
                "header": "Send a header or - to clear.",
                "footer": "Send a footer or - to clear.",
                "speed": "Send seconds or daily slots such as 09:00,18:30.",
                "window": "Send HH:MM-HH:MM, including overnight windows, or - for all day.",
                "custom": "Enter the conversion limit, tap Next number, then enter the forwarding limit. Use 0 for unlimited. Maximum 1000 each.",
            }
            parent = {
                "source": "routes",
                "bulk": "routes",
                "begin": "routes",
                "range": f"progress {rid}",
                "editpool": cmd.replace("editpool ", "pool "),
                "append": cmd.replace("append ", "pool "),
                "speed": f"time {rid}",
                "window": f"time {rid}",
                "custom": f"limits {rid}",
            }.get(op, f"filters {rid}")
            return self.ask(
                cmd.replace("custom ", "limits ").replace("begin ", "first "),
                prompts[op],
                parent,
            )
        if op == "create":
            note = await self.command(
                self.user, db, "/add " + " ".join(args), bot=self.bot
            )
            return self.page(note, [[b("Manage routes", "routes")]])
        if op == "time":
            rows = [
                [b(label, f"interval {rid} {n}") for label, n in group]
                for group in [
                    [("Instant", 5), ("1 min", 60), ("5 min", 300)],
                    [("10 min", 600), ("15 min", 900), ("30 min", 1800)],
                    [("1 hour", 3600), ("2 hours", 7200)],
                ]
            ]
            rows.extend(
                [
                    [b("Custom interval / slots", f"speed {rid}")],
                    [
                        b("All day", f"hours {rid} -"),
                        b("19:00–23:59", f"hours {rid} 19:00-23:59"),
                        b("Window", f"window {rid}"),
                    ],
                ]
            )
            return self.page(
                ("All existing routes" if not rid else f"Route #{rid}")
                + f" • {ZONE}\nInstant uses a five-second minimum.",
                rows,
                back,
            )
        if op == "shared":
            return self.ask(
                cmd,
                "Send the daily conversion cap shared across this source’s routes. Use 0 to disable or 1–1000.",
                back,
            )
        if op == "limits":
            route = self.route(rid) if rid else None
            shared = get(db, f"source:{route['src']}") if route else 0
            usage = (
                f"\nConverted {route['converted']}/{route['climit'] or '∞'} • Sent {route['published']}/{route['flimit'] or '∞'}"
                if route
                else "\nSettings apply separately to every existing route."
            )
            return self.page(
                ("All existing routes" if not rid else f"Route #{rid}")
                + " • daily limits"
                + usage
                + "\nPresets set both limits. Use custom limits to set them separately.",
                [
                    [b(str(x) if x else "Unlimited", f"cap {rid} {x}") for x in group]
                    for group in [(5, 10, 15), (20, 40, 0)]
                ]
                + [[b("Separate custom limits", f"custom {rid}")]]
                + (
                    [[b(f"Shared source cap • {shared or 'off'}", f"shared {rid}")]]
                    if rid
                    else []
                ),
                back,
            )
        if op in ("clearheader", "clearfooter"):
            await self.input(f"{op[5:]} {rid}", "-")
            op = "filters"
        if op == "filters":
            rules = options(db, rid)
            source = (
                self.route(rid)
                if rid
                else {"header": rules.get("header"), "footer": rules.get("footer")}
            )
            rows = [
                [b("Edit header", f"header {rid}"), b("Edit footer", f"footer {rid}")]
            ]
            clear = [
                b("Clear " + name, f"clear{name} {rid}")
                for name in ("header", "footer")
                if source[name]
            ]
            if clear:
                rows.append(clear)
            edits = []
            if len(rules.get("remove", [])) < 20:
                edits.append(b("＋ Removal text", f"remove {rid}"))
            if rules.get("remove"):
                edits.append(b("Clear filters", f"confirm filtersclear {rid}"))
            if edits:
                rows.append(edits)
            for i, term in enumerate(rules.get("remove", [])):
                rows.append([b("Delete • " + term[:35], f"drop {rid} {i}")])
            return self.page(
                f"Header • {source['header'] or '—'}\nFooter • {source['footer'] or '—'}",
                rows,
                back,
            )
        if op == "pools":
            return self.page(
                "Converter pools • independent rotation",
                [
                    [b("DiskWala → DiskWala", "pool dw")],
                    [b("TeraBox → DiskWala", "pool tb")],
                ],
            )
        if op == "pool":
            key = args[0]
            entries = names(db, key, pool(key))
            rows = []
            for i, name in enumerate(entries):
                row = []
                if i:
                    row.append(b("↑ " + name, f"primary {key} {i}"))
                if len(entries) > 1:
                    row.append(
                        b(f"Remove {name}" if not i else "Remove", f"dropbot {key} {i}")
                    )
                if row:
                    rows.append(row)
            actions = [b("Replace", f"editpool {key}")]
            if len(entries) < 12:
                actions.insert(0, b("＋ Add", f"append {key}"))
            if get(db, "bots:" + key) and get(db, "bots:" + key) != "[]":
                actions.append(b("Defaults", f"default {key}"))
            return self.page(
                f"First in rotation • @{entries[0]}\nUse ↑ to promote a different bot.",
                rows + [actions],
                "pools",
            )
        if op == "config":
            return self.page(
                "Global configuration • bulk edits affect existing routes",
                [
                    [
                        b("Caption & filters", "filters 0"),
                        b("Converter pools", "pools"),
                    ],
                    [b("Limits", "limits 0"), b("Posting time", "time 0")],
                    [b("Maintenance", "maintenance"), b("Account", "account")],
                ],
            )
        if op == "owner":
            return self.page(
                "Owner dashboard",
                [
                    ([b("Manage clones", "clones")] if self.clones else [])
                    + [b("Maintenance", "maintenance")],
                    [
                        b("Connection monitor", "monitor"),
                        b("Global settings", "config"),
                    ],
                ],
            )
        if op == "profile" and self.clones:
            return self.ask(
                "newprofile",
                "Send a short profile name using only letters, numbers, - or _. Never send credentials.",
                "clones",
            )
        if op == "archive" and self.clones:
            return self.verify(
                "archiveconfirmed " + args[0],
                f"Stop and remove {args[0]}? Its private files will be kept.",
                "clones",
            )
        if op == "archiveconfirmed" and self.clones:
            await self.clones.archive(args[0])
            op = "clones"
        if op in ("launch", "halt") and self.clones:
            if op == "launch":
                await self.clones.launch(args[0])
            else:
                await self.clones.stop(args[0])
            op = "clones"
        if op == "clones":
            if self.clones is None:
                return self.page("Only the primary instance manages clones.", [])
            return self.page(
                "Clone instances • choose a locally provisioned profile. Never send tokens in chat.",
                self.clones.buttons(),
                "owner",
            )
        if op == "maintenance":
            return self.page(
                "Maintenance • pause the relay and back up data before clearing records.",
                [
                    [b("Reset reporting statistics", "confirm statsreset 0")],
                    [b("Clear pending queues", "confirm clear 0")],
                    [b("Delete all routes", "confirm routesclear 0")],
                    [b("Reset relay database", "confirm wipe 0")],
                ],
                "owner",
            )
        if op == "help":
            return self.page(
                "Connect account → Manage routes → Add route. Choose All history + live to queue every eligible post. The dashboard bot posts to destinations. Each route defaults to 40 conversions per day.\n\nOld posts controls the history scan. Instant convert prepares posts ahead of the schedule. Instant send bypasses hours and delay but respects quotas.\n\nBulk import accepts one source and destination per line. Check delivery before retrying a review job. Never send Telegram secrets here.",
                [[b("Channel IDs", "chats"), b("Start setup", "source")]],
            )
        if op == "confirm":
            label = args[0]
            return self.verify(
                " ".join(args),
                (
                    "Scan all sources?\n"
                    if label == "scanall"
                    else f"Confirm {label} • {args[1]}?\n"
                )
                + {
                    "scanall": "Queue eligible old posts for all active routes. Existing deliveries stay recorded. Paused routes are unchanged.",
                    "unpin": "The next enabled source becomes primary. The old source and its jobs become a paused route.",
                    "retry": "Check the destination first to avoid duplicate delivery.",
                    "resetroute": "Reset all jobs on this route to ready and reset today's counters so they re-convert and send again.",
                    "delete": "Remove this route and all its job records.",
                    "statsreset": "Only reporting totals reset. Daily quotas remain.",
                    "clear": "Pending jobs will be skipped. Delivery records remain.",
                    "routesclear": "Remove all routes and jobs.",
                    "wipe": "Remove all routes, jobs, filters and preferences. Login stays connected.",
                    "stop": "Live processing continues.",
                }.get(label, "This affects the selected records."),
                "home",
            )
        if op == "scanall":
            with db:
                active = db.execute(
                    "SELECT * FROM routes WHERE enabled AND NOT paused"
                ).fetchall()
                for route in active:
                    start(db, route["id"], 1, route["cursor"] or 0)
            return self.page(
                f"Full scan requested for {len(active)} active routes. Live monitoring continues. Paused routes are unchanged.",
                [],
                "routes",
            )
        if op == "probe":
            r = self.route(rid)
            await self.channel(self.user, str(r["src"]))
            await self.channel(
                self.user if r["as_user"] else self.bot, str(r["dst"]), True
            )
            src, dst = (
                await self.user.get_entity(r["src"]),
                await (self.user if r["as_user"] else self.bot).get_entity(r["dst"]),
            )
            with db:
                db.execute(
                    "UPDATE routes SET src_title=?,dst_title=?,error='' WHERE id=?",
                    (src.title, dst.title, rid),
                )
            return self.page(
                f"Connected • {src.title} → {dst.title}\n"
                f"Source: {channel_link(r['src'], src)}\n"
                f"Destination: {channel_link(r['dst'], dst)}",
                [],
                back,
            )
        if op in (
            "history",
            "stop",
            "pause",
            "resume",
            "hpause",
            "hresume",
            "retryfailed",
            "retry",
            "skip",
        ):
            note = await self.command(
                self.user,
                db,
                f"/hstop {rid} confirm" if op == "stop" else f"/{op} {rid}",
            )
            return self.page(
                note,
                [[b("Refresh", f"progress {rid}")]]
                if op in ("history", "stop", "hpause", "hresume")
                else [],
                "queue" if op in ("retry", "skip") else back,
            )
        target = "home"
        with db:
            if op == "toggle":
                put(db, "paused", int(not get(db, "paused")))
            elif op == "storage":
                put(db, "storage", 0)
            elif op == "batch":
                if rid and not online:
                    return self.page(
                        "Connect your account first.", [[b("Account", "account")]]
                    )
                if rid and (get(db, "paused") or get(db, "storage")):
                    return self.page(
                        "Resume the relay or resolve storage before starting a batch.",
                        [],
                    )
                if rid and not batch_pending(db, rid):
                    return self.page(
                        "No eligible posts or unscanned history for this batch.",
                        [[b("View queues", "queue")]],
                    )
                put(db, "batch", rid)
            elif op in ("flipc", "flipf", "boost"):
                if op == "boost" and (
                    get(db, "paused")
                    or get(db, "storage")
                    or not batch_pending(db, 1, rid)
                ):
                    return self.page(
                        "No eligible work. Check the route, paused history and queue.",
                        [],
                        back,
                    )
                col = "instant_f" if op == "flipf" else "instant_c"
                db.execute(
                    f"UPDATE routes SET {col}="
                    + ("2" if op == "boost" else f"NOT {col}")
                    + " WHERE id=?",
                    (rid,),
                )
                target = back
            elif op in ("interval", "cap", "hours"):
                if (
                    not rid
                    and not db.execute("SELECT 1 FROM routes LIMIT 1").fetchone()
                ):
                    return self.page(
                        "Add a route before applying bulk settings.",
                        [[b("Add route", "source")]],
                    )
                target = await self.input(
                    {"interval": "speed", "cap": "limits", "hours": "window"}[op]
                    + f" {rid}",
                    args[1] if op != "cap" else f"{args[1]} {args[1]}",
                )
            elif op in ("primary", "dropbot", "default", "poolset"):
                key = args[0]
                entries = names(db, key, pool(key))
                if op == "default":
                    entries = []
                elif op == "poolset":
                    entries = args[1].split(",")
                elif op == "primary":
                    entries.insert(0, entries.pop(int(args[1])))
                elif len(entries) > 1:
                    entries.pop(int(args[1]))
                else:
                    return self.page("Keep at least one converter.", [], f"pool {key}")
                put(db, "bots:" + key, json.dumps(entries))
                put(db, "pool_" + key, 0)
                target = f"pool {key}"
            elif op in ("filtersclear", "drop"):
                rules = options(db, rid)
                if op == "drop":
                    rules["remove"].pop(int(args[1]))
                else:
                    rules["remove"] = []
                put(db, f"format:{rid}", json.dumps(rules))
                target = f"filters {rid}"
            elif op == "resetroute":
                db.execute("DELETE FROM seen_links WHERE route=?", (rid,))
                db.execute(
                    "UPDATE jobs SET state='ready',payload='',error='',retry_at=0,attempts=0,request_id=0,request_bot='',finished=0 WHERE route=?",
                    (rid,),
                )
                db.execute(
                    "UPDATE routes SET converted=0,published=0,error='' WHERE id=?",
                    (rid,),
                )
                target = f"route {rid}"
            elif op in ("delete", "routesclear", "wipe", "clear", "statsreset"):
                if op != "delete" and (not get(db, "paused") or get(db, "busy")):
                    return self.page(
                        "Pause relay and wait for the current worker cycle to finish first.",
                        [],
                    )
                if (
                    op == "delete"
                    and db.execute(
                        "SELECT 1 FROM routes WHERE parent=?", (rid,)
                    ).fetchone()
                ):
                    return self.page(
                        "Remove additional sources before disconnecting the primary route.",
                        [],
                        f"group {rid}",
                    )
                if op == "delete":
                    target = "routes"
                if op == "statsreset":
                    put(db, "since", time.time())
                elif op == "clear":
                    db.execute(
                        "UPDATE jobs SET state='skipped',payload='',retry_at=0 WHERE state IN ('ready','failed')"
                    )
                else:
                    db.execute("DELETE FROM seen_links WHERE ?=0 OR route=?", (rid, rid))
                    db.execute("DELETE FROM jobs WHERE ?=0 OR route=?", (rid, rid))
                    db.execute("DELETE FROM routes WHERE ?=0 OR id=?", (rid, rid))
                    if rid:
                        db.execute(
                            "DELETE FROM settings WHERE key IN (?,?)",
                            (f"format:{rid}", f"history-stop:{rid}"),
                        )
                    else:
                        db.execute(
                            "DELETE FROM settings WHERE (key LIKE 'format:%' AND key!='format:0') OR key LIKE 'history-stop:%' OR key LIKE 'source:%'"
                        )
                    if op == "wipe":
                        db.execute("DELETE FROM peers")
                        db.execute("DELETE FROM link_index")
                        db.execute("DELETE FROM settings")
                        for key, val in (("last", 0), ("burst", 0), ("paused", 1)):
                            put(db, key, val)
            else:
                raise ValueError()
        text, rows = await self.handle(target, True, online)
        if op in ("interval", "cap", "hours"):
            text = (
                f"Saved for {'route #' + str(rid) if rid else 'all existing routes'} • {args[1]}\n"
                + text
            )
        return text, rows
