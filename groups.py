"""Logical routes share a schedule and budgets while each source keeps its cursor."""

import time
from datetime import timedelta

from controls import inside, local


def install_groups(db):
    with db:
        for table, fields in {
            "routes": {
                "parent": 0,
                "label": "",
                "pilot": 0,
                "capacity": 40,
                "turn": 0,
                "as_user": 0,
            },
            "jobs": {"sequence": 0, "responses": ""},
        }.items():
            existing = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            for name, default in fields.items():
                if name not in existing:
                    spec = (
                        "TEXT DEFAULT ''"
                        if default == ""
                        else f"INTEGER DEFAULT {default}"
                    )
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {spec}")
        db.execute("""CREATE TABLE IF NOT EXISTS peers(
            role TEXT,peer INTEGER,title TEXT,username TEXT,entity INTEGER,access_hash INTEGER,
            account INTEGER,kind TEXT,PRIMARY KEY(role,peer))""")
        db.execute("CREATE INDEX IF NOT EXISTS membership ON routes(parent,dst)")
        db.execute(
            "CREATE INDEX IF NOT EXISTS prepared ON jobs(route,state) WHERE payload!=''"
        )
        db.execute("""CREATE TRIGGER IF NOT EXISTS detach BEFORE DELETE ON routes
            BEGIN UPDATE routes SET parent=0,enabled=0 WHERE parent=OLD.id; END""")
        for role, col in (("source", "src"), ("destination", "dst")):
            db.execute(
                f"""INSERT OR IGNORE INTO peers(role,peer,title)
                SELECT ?,{col},{col}_title FROM routes""",
                (role,),
            )
        db.execute("""CREATE TRIGGER IF NOT EXISTS register_channels AFTER INSERT ON routes
            BEGIN
            INSERT OR IGNORE INTO peers(role,peer,title) VALUES('source',NEW.src,NEW.src_title);
            INSERT OR IGNORE INTO peers(role,peer,title) VALUES('destination',NEW.dst,NEW.dst_title);
            END""")
        db.execute("""CREATE TABLE IF NOT EXISTS detached_usage(
            root INTEGER,src INTEGER,converted INTEGER,published INTEGER,
            PRIMARY KEY(root,src))""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS clear_detached AFTER DELETE ON routes
            BEGIN DELETE FROM detached_usage WHERE root=OLD.id; END""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS reset_detached AFTER UPDATE OF day ON routes
            WHEN NEW.day!=OLD.day BEGIN DELETE FROM detached_usage WHERE root=NEW.id; END""")
        # Explicitly select the settings inherited from the group's primary route.
        shared = {
            "climit",
            "flimit",
            "schedule",
            "hours",
            "due",
            "instant_c",
            "instant_f",
            "pilot",
            "capacity",
            "turn",
            "as_user",
            "header",
            "footer",
            "label",
        }
        columns = []
        for _, name, *_ in db.execute("PRAGMA table_info(routes)"):
            if name in ("converted", "published"):
                columns.append(f"totals.{name}")
            elif name == "enabled":
                columns.append("(r.enabled AND p.enabled) AS enabled")
            else:
                columns.append(("p." if name in shared else "r.") + name)
        db.execute(f"""CREATE TEMP VIEW effective AS WITH totals AS
          (SELECT root,sum(converted) converted,sum(published) published FROM (
             SELECT coalesce(nullif(parent,0),id) root,converted,published FROM routes
             UNION ALL SELECT root,converted,published FROM detached_usage
           ) GROUP BY root)
          SELECT {",".join(columns)},p.id AS root FROM routes r
          JOIN routes p ON p.id=coalesce(nullif(r.parent,0),r.id) AND p.dst=r.dst AND p.parent=0
          JOIN totals ON totals.root=p.id""")
        db.execute("""CREATE TEMP VIEW occupancy AS SELECT e.root,count(*) filled FROM jobs j
          JOIN effective e ON j.route=e.id WHERE j.payload!='' AND j.missing=0
          AND j.state IN ('ready','sending','failed','review') GROUP BY e.root""")


def prepared(db, root):
    return db.execute(
        "SELECT coalesce((SELECT filled FROM occupancy WHERE root=?),0)", (root,)
    ).fetchone()[0]


def member(db, root, rid, attach):
    with db:
        if not db.execute(
            """UPDATE routes SET parent=?,enabled=? WHERE id=? AND id!=?
             AND parent=? AND dst=(SELECT dst FROM routes WHERE id=? AND parent=0)
             AND NOT EXISTS(SELECT 1 FROM routes WHERE parent=?)""",
            (
                root if attach else 0,
                int(attach),
                rid,
                root,
                0 if attach else root,
                root,
                rid,
            ),
        ).rowcount:
            raise ValueError("Invalid source or destination")
        if attach:
            db.execute(
                "DELETE FROM detached_usage WHERE root=? AND src=(SELECT src FROM routes WHERE id=?)",
                (root, rid),
            )
        else:
            db.execute(
                "INSERT OR REPLACE INTO detached_usage SELECT ?,src,converted,published FROM routes WHERE id=?",
                (root, rid),
            )
        if (
            attach
            and prepared(db, root)
            > db.execute("SELECT capacity FROM routes WHERE id=?", (root,)).fetchone()[
                0
            ]
        ):
            raise ValueError("Queue would exceed capacity")


def upcoming(db):
    now = time.time()
    estimates = []
    for r in db.execute("SELECT * FROM effective WHERE enabled AND parent=0"):
        if r["flimit"] and r["published"] >= r["flimit"]:
            continue
        when = local(now if r["instant_f"] else max(now, r["due"]))
        if not r["instant_f"]:
            if ":" in r["schedule"]:
                slots = []
                for slot in r["schedule"].split(","):
                    if inside(r["hours"], slot):
                        h, m = map(int, slot.split(":"))
                        at = when.replace(hour=h, minute=m, second=0, microsecond=0)
                        slots.append(
                            at
                            + timedelta(days=at < when.replace(second=0, microsecond=0))
                        )
                if not slots:
                    continue
                when = min(slots)
            elif not inside(r["hours"], when.strftime("%H:%M")):
                h, m = map(int, r["hours"][:5].split(":"))
                at = when.replace(hour=h, minute=m, second=0, microsecond=0)
                when = at + timedelta(days=at < when)
        estimates.append((when, r["label"] or f"#{r['id']}"))
    if not estimates:
        return "Next slot • —"
    when, name = min(estimates)
    return f"Next slot • {name} · {when:%d %b %H:%M}"


def remove_primary(db, root):
    # Move the source and all its jobs together. Keep the named group's settings.
    with db:
        first = db.execute(
            "SELECT * FROM routes WHERE id=? AND parent=0", (root,)
        ).fetchone()
        other = db.execute(
            "SELECT * FROM routes WHERE parent=? AND enabled ORDER BY id LIMIT 1",
            (root,),
        ).fetchone()
        if not first or not other:
            raise ValueError("Enable another source before removing the primary")
        child = other["id"]
        fields = [
            "src",
            "src_title",
            "cursor",
            "initialized",
            "lo",
            "hi",
            "pos",
            "scanned",
            "ignored",
            "paused",
            "audit",
            "generation",
            "converted",
            "published",
            "error",
        ]
        db.execute("UPDATE routes SET src=NULL WHERE id=?", (root,))
        for target, source in ((child, first), (root, other)):
            db.execute(
                "UPDATE routes SET "
                + ",".join(f"{k}=?" for k in fields)
                + " WHERE id=?",
                [source[k] for k in fields] + [target],
            )
        for before, after in ((root, -root), (child, root), (-root, child)):
            db.execute("UPDATE jobs SET route=? WHERE route=?", (after, before))
            db.execute(
                "UPDATE settings SET key=? WHERE key=?",
                (f"history-stop:{after}", f"history-stop:{before}"),
            )
        db.execute("UPDATE routes SET turn=0 WHERE id=?", (root,))
        member(db, root, child, False)
