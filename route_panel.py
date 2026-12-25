"""Inline management for named routes and reusable Telegram channels."""

import re
import time

from telethon import Button

from backlog import latest, start
from controls import get
from core import ingest, links
from delivery import channel, remember, resolve
from groups import member, prepared, remove_primary

b = Button.inline


async def fetch_link(ui, root, value):
    match = re.fullmatch(
        r"https?://(?:t\.me|telegram\.me)/(?:s/)?(c/)?([A-Za-z0-9_]+)/(\d+)(?:\?\S*)?(?:\s+(\d+))?",
        value.strip(),
    )
    if not match:
        raise ValueError()
    private, peer, number, count = match.groups()
    count = int(count or 0)
    if not 0 < int(number) < 2**31 or count > 40 or (private and not peer.isdigit()):
        raise ValueError()
    src = await channel(ui.user, ("-100" if private else "@") + peer)
    db = ui.db
    r = db.execute(
        "SELECT * FROM effective WHERE root=? AND src=?", (root, src)
    ).fetchone()
    if not r:
        raise ValueError()
    if not count:
        end = await latest(ui.user, src)
        if end < int(number):
            raise ValueError()
        with db:
            start(db, r["id"], int(number), end)
        return f"progress {r['id']}"
    # Keep the ongoing history and live cursors unchanged for bounded imports.
    groups = {}
    progress = 0
    async for m in ui.user.iter_messages(
        src, min_id=int(number) - 1, reverse=True, limit=1000
    ):
        tag = f"a{m.grouped_id}" if m.grouped_id else f"m{m.id}"
        if tag not in groups and groups:
            # Stop only after a whole eligible final album.
            last = next(reversed(groups.values()))
            if links(last) and not any(x.noforwards for x in last):
                progress += 1
            if progress >= count:
                break
        groups.setdefault(tag, []).append(m)
    selected = []
    for tag, posts in groups.items():
        if len(selected) >= count:
            break
        if (
            not links(posts)
            or any(m.noforwards for m in posts)
            or time.time() - posts[-1].date.timestamp() < 12
        ):
            continue
        if posts[0].grouped_id:
            split = False
            for neighbor in (posts[0].id - 1, posts[-1].id + 1):
                if neighbor > 0:
                    other = await ui.user.get_messages(src, ids=neighbor)
                    if other and other.grouped_id == posts[0].grouped_id:
                        split = True
            if split:
                continue
        selected.append(posts)
    if not db.execute(
        "SELECT 1 FROM effective WHERE id=? AND root=? AND src=? AND dst=?",
        (r["id"], root, src, r["dst"]),
    ).fetchone():
        raise ValueError()
    ingest(
        db,
        r["id"],
        [m for g in selected for m in g],
        time.time(),
        history=True,
        manual=True,
    )
    return ui.page(
        f"Checked {len(selected)} eligible posts. Existing jobs keep their delivery status.",
        [],
        f"group {root}",
    )


class RoutePanel:
    async def route_input(self, op, args, value):
        db = self.db
        if op == "register":
            role = args[0]
            target = self.user if role in ("source", "user") else self.bot
            entity = await resolve(target, value, role != "source")
            await remember(db, target, role, entity)
            return f"book {role}"
        rid = int(args[0])
        r = self.route(rid)
        if r["parent"]:
            raise ValueError()
        if op == "fetchlink":
            return await fetch_link(self, rid, value)
        if op == "rename":
            if not 1 <= len(value.strip()) <= 42 or not value.isprintable():
                raise ValueError()
            with db:
                db.execute("UPDATE routes SET label=? WHERE id=?", (value.strip(), rid))
        elif op == "capacity":
            if not max(1, prepared(db, rid)) <= int(value) <= 40:
                raise ValueError()
            with db:
                db.execute("UPDATE routes SET capacity=? WHERE id=?", (int(value), rid))
        return f"group {rid}"

    async def panel(self, op, args, online, nav):
        db = self.db
        if op in ("book", "register", "forget", "pickdst", "pair"):
            role = args[0]
            if role not in ("source", "destination", "user"):
                raise ValueError()
            if op == "register":
                return self.ask(
                    f"register {role}",
                    "Send a channel ID or @username. Posting permission is checked for destinations.",
                    f"book {role}",
                )
            if op == "forget":
                peer = int(args[1])
                col = "src" if role == "source" else "dst"
                if db.execute(
                    f"SELECT 1 FROM routes WHERE {col}=?", (peer,)
                ).fetchone():
                    return self.page(
                        "Disconnect linked routes before removing this channel.",
                        [],
                        f"book {role}",
                    )
                with db:
                    db.execute(
                        "DELETE FROM peers WHERE role=? AND peer=?", (role, peer)
                    )
                return await self.panel("book", [role], online, nav)
            if op == "pair":
                src, dst = map(int, args[1:3])
                if (
                    role == "source"
                    or src == dst
                    or db.execute(
                        "SELECT 1 FROM routes WHERE src=? OR dst=? OR (src=? AND dst=?)",
                        (dst, src, src, dst),
                    ).fetchone()
                ):
                    raise ValueError()
                await resolve(self.user, src)
                await resolve(self.user if role == "user" else self.bot, dst, True)
                end = await latest(self.user, src)
                with db:
                    rid = db.execute(
                        "INSERT INTO routes(src,dst,cursor,initialized,as_user,enabled) VALUES(?,?,?,1,?,0)",
                        (src, dst, end, int(role == "user")),
                    ).lastrowid
                    if end:
                        start(db, rid, 1, end)
                return self.page(
                    "Created paused with all history. Review settings before enabling.",
                    [[b("Open route", f"route {rid}")]],
                    "routes",
                )
            picking = op == "pickdst"
            page = (
                int(args[2] if len(args) > 2 else 0)
                if picking
                else int(args[1] if len(args) > 1 else 0)
            )
            rows = [[b("＋ Register channel", f"register {role}")]]
            entries = db.execute(
                "SELECT * FROM peers WHERE role=? ORDER BY title,peer", (role,)
            ).fetchall()
            for p in entries[page * 6 : page * 6 + 6]:
                pid = p["peer"]
                name = str(p["title"] or pid)[:25]
                if picking:
                    rows.append([b(name, f"pair {role} {args[1]} {pid}")])
                else:
                    actions = [b("Remove", f"forget {role} {pid}")]
                    if role == "source":
                        actions = [
                            b("Bot →", f"pickdst destination {pid}"),
                            b("User →", f"pickdst user {pid}"),
                        ] + actions
                    rows.append([b(name, f"info {role} {pid}"), *actions])
            prefix = f"pickdst {role} {args[1]}" if picking else f"book {role}"
            rows.append(nav(page, len(entries), prefix))
            return self.page(
                "Choose a destination to create a paused route"
                if picking
                else f"Saved channels • {role}",
                rows,
                "routes",
            )
        if op == "info":
            p = db.execute(
                "SELECT * FROM peers WHERE role=? AND peer=?", (args[0], int(args[1]))
            ).fetchone()
            return self.page(
                f"{p['title'] or 'Channel'} • {p['peer']}\n{p['kind'] or ''} {p['username'] or ''}",
                [],
                f"book {args[0]}",
            )
        rid = int(args[0])
        r = self.route(rid)
        if r["parent"]:
            return await self.panel("group", [str(r["parent"])], online, nav)
        back = f"group {rid}"
        if op in ("rename", "capacity", "fetchlink"):
            return self.ask(
                f"{op} {rid}",
                {
                    "rename": "Send the route name (1–42 characters).",
                    "capacity": "Prepared queue size, 1–40. Allow the queue to drain before lowering the limit.",
                    "fetchlink": "Send a Telegram post link and optional count (1–40). Omit count for all history from that post.",
                }[op],
                back,
            )
        if op == "mode":
            return self.verify(
                f"switchsender {rid} {1 - r['as_user']}",
                "Switch publishing identity for this entire route, including prepared posts? The selected account needs posting rights.",
                back,
            )
        if op == "switchsender":
            flag = int(args[1])
            await resolve(self.user if flag else self.bot, r["dst"], True)
            with db:
                db.execute("UPDATE routes SET as_user=? WHERE id=?", (flag, rid))
        if op == "pilot":
            with db:
                db.execute("UPDATE routes SET pilot=1-pilot WHERE id=?", (rid,))
        if op in ("join", "leave", "bind", "unpin"):
            if get(db, "busy") or not get(db, "paused"):
                return self.page(
                    "Pause relay on the dashboard and wait for active work to finish before regrouping.",
                    [],
                    back,
                )
            if op == "unpin":
                if int(args[1]) != r["src"]:
                    raise ValueError()
                remove_primary(db, rid)
            elif op == "bind":
                src = int(args[1])
                if (
                    not db.execute(
                        "SELECT 1 FROM peers WHERE role='source' AND peer=?", (src,)
                    ).fetchone()
                    or src == r["dst"]
                    or db.execute("SELECT 1 FROM routes WHERE dst=?", (src,)).fetchone()
                ):
                    raise ValueError()
                await resolve(self.user, src)
                end = await latest(self.user, src)
                with db:
                    child = db.execute(
                        "INSERT INTO routes(src,dst,parent,cursor,initialized) VALUES(?,?,?,?,1)",
                        (src, r["dst"], rid, end),
                    ).lastrowid
                    if end:
                        start(db, child, 1, end)
            else:
                member(db, rid, int(args[1]), op == "join")
        page = (
            int(args[1])
            if op in ("group", "members", "preview") and len(args) > 1
            else 0
        )
        if op == "preview":
            query = """ FROM jobs j JOIN effective r ON j.route=r.id WHERE r.root=? AND j.payload!='' AND j.state IN ('ready','sending','failed','review') AND j.missing=0"""
            total = db.execute("SELECT count(*)" + query, (rid,)).fetchone()[0]
            items = db.execute(
                "SELECT coalesce(nullif(r.src_title,''),(SELECT title FROM peers WHERE role='source' AND peer=r.src)),r.src,j.ids,j.state"
                + query
                + " ORDER BY j.sequence,j.id LIMIT 6 OFFSET ?",
                (rid, page * 6),
            )
            lines = [f"{x[0] or x[1]} • #{x[2]} • {x[3]}" for x in items]
            return self.page(
                "\n".join([f"Prepared {total}/{r['capacity']}", *lines]),
                [nav(page, total, f"preview {rid}")],
                back,
            )
        if op == "members":
            sources = db.execute(
                """SELECT p.peer,p.title,r.id,r.parent FROM peers p LEFT JOIN routes r ON r.src=p.peer AND r.dst=?
                WHERE p.role='source' AND p.peer!=? AND (r.id IS NULL OR r.parent=? OR (r.parent=0 AND r.id!=? AND NOT EXISTS(SELECT 1 FROM routes c WHERE c.parent=r.id))) ORDER BY p.peer""",
                (r["dst"], r["src"], rid, rid),
            ).fetchall()
            rows = []
            if db.execute(
                "SELECT 1 FROM routes WHERE parent=? AND enabled", (rid,)
            ).fetchone():
                rows.append(
                    [b(f"Remove primary {r['src']}", f"confirm unpin {rid} {r['src']}")]
                )
            for item in sources[page * 6 : page * 6 + 6]:
                action = (
                    "bind" if not item["id"] else "leave" if item["parent"] else "join"
                )
                rows.append(
                    [
                        b(
                            ("Remove " if action == "leave" else "Add ")
                            + str(item["title"] or item["peer"])[:24],
                            f"{action} {rid} {item['id'] or item['peer']}",
                        )
                    ]
                )
            return self.page(
                "Additional sources • pause relay before editing. Added sources inherit this schedule and sender. Removed sources become paused standalone routes.",
                rows
                + [
                    nav(page, len(sources), f"members {rid}"),
                    [b("Register source", "register source")],
                ],
                back,
            )
        sources = db.execute(
            "SELECT * FROM effective WHERE root=? ORDER BY id", (rid,)
        ).fetchall()
        lines = [
            f"{r['label'] or 'Route'} #{rid} → {r['dst']}",
            f"Prepared {prepared(db, rid)}/{r['capacity']} • {len(sources)} sources",
            f"Today {sources[0]['converted']} converted • {sources[0]['published']} published",
        ]
        rows = [
            [b("Rename", f"rename {rid}"), b("Edit sources", f"members {rid}")],
            [
                b("Auto-Pilot " + ("ON" if r["pilot"] else "OFF"), f"pilot {rid}"),
                b("Capacity", f"capacity {rid}"),
            ],
            [
                b("Prepared queue", f"preview {rid}"),
                b("Fetch by link", f"fetchlink {rid}"),
            ],
            [b("Publisher • " + ("User" if r["as_user"] else "Bot"), f"mode {rid}")],
        ]
        for s in sources[page * 6 : page * 6 + 6]:
            lines.append(f"#{s['id']} • {s['src_title'] or s['src']}")
            rows.append(
                [
                    b(f"Source #{s['id']} history", f"progress {s['id']}"),
                    b("Jobs", f"queue 0 {s['id']}"),
                ]
            )
        rows.append(nav(page, len(sources), back))
        return self.page("\n".join(lines), rows, f"route {rid}")
