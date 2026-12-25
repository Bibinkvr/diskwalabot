"""Bounded historical scans, persistent queue management and reconciliation."""

import time

from controls import DEFAULT_ROUTE_LIMIT


def migrate(db):
    with db:
        for table, fields in {
            "routes": [
                f"climit INTEGER DEFAULT {DEFAULT_ROUTE_LIMIT}",
                "flimit INTEGER DEFAULT 0",
                "day TEXT DEFAULT ''",
                "hours TEXT DEFAULT ''",
                "converted INTEGER DEFAULT 0",
                "published INTEGER DEFAULT 0",
                "instant_c INTEGER DEFAULT 0",
                "instant_f INTEGER DEFAULT 0",
                "src_title TEXT DEFAULT ''",
                "dst_title TEXT DEFAULT ''",
                "initialized INTEGER DEFAULT 0",
                "lo INTEGER DEFAULT 1",
                "hi INTEGER DEFAULT 0",
                "pos INTEGER DEFAULT 0",
                "paused INTEGER DEFAULT 0",
                "scanned INTEGER DEFAULT 0",
                "ignored INTEGER DEFAULT 0",
                "audit INTEGER DEFAULT 0",
                "generation INTEGER DEFAULT 0",
            ],
            "jobs": [
                "payload TEXT DEFAULT ''",
                "finished REAL DEFAULT 0",
                "history INTEGER DEFAULT 1",
                "attempts INTEGER DEFAULT 0",
                "retry_at REAL DEFAULT 0",
                "missing INTEGER DEFAULT 0",
                "request_id INTEGER DEFAULT 0",
                "request_bot TEXT DEFAULT ''",
            ],
        }.items():
            existing = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            for spec in fields:
                if spec.split()[0] not in existing:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {spec}")
        db.execute(
            "CREATE INDEX IF NOT EXISTS queue ON jobs(route,history,state,retry_at,id)"
        )
        if db.execute("PRAGMA user_version").fetchone()[0] == 0:
            # Previously zero meant the route relied on the shared 40-post ceiling.
            db.execute(
                "UPDATE routes SET climit=? WHERE climit=0", (DEFAULT_ROUTE_LIMIT,)
            )
            db.execute("PRAGMA user_version=1")
        db.execute(
            """CREATE TABLE IF NOT EXISTS seen_links(
              route INTEGER, url_key TEXT, job INTEGER,
              PRIMARY KEY(route, url_key))"""
        )
        db.execute("INSERT OR IGNORE INTO settings VALUES('burst',0)")


async def latest(client, src):
    posts = await client.get_messages(src, limit=1)
    return posts[0].id if posts else 0


def start(db, rid, lo, hi):
    db.execute("DELETE FROM settings WHERE key=?", (f"history-stop:{rid}",))
    db.execute(
        """UPDATE routes SET lo=?,hi=?,pos=?,scanned=0,ignored=0,
               generation=generation+1,paused=0 WHERE id=?""",
        (lo, hi, lo - 1, rid),
    )


async def initialize(client, db, route):
    # v5's cursor is the last message scanned, including for /add new.
    end = max(route["cursor"] or 0, await latest(client, route["src"]))
    with db:
        changed = db.execute(
            "UPDATE routes SET initialized=1,cursor=? WHERE id=? AND initialized=0",
            (end, route["id"]),
        ).rowcount
        if changed:
            start(db, route["id"], (route["cursor"] or 0) + 1, end)
    return db.execute("SELECT * FROM routes WHERE id=?", (route["id"],)).fetchone()


def format_eta(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"~{seconds}s"
    mins, secs = divmod(seconds, 60)
    if mins < 60:
        return f"~{mins}m {secs}s" if secs else f"~{mins}m"
    hours, mins = divmod(mins, 60)
    return f"~{hours}h {mins}m" if mins else f"~{hours}h"


def progress(db, r):
    span = r["hi"] - r["lo"] + 1
    covered = r["pos"] - r["lo"] + 1
    pct = 100 if span <= 0 else min(100, 100 * covered // span)
    rows = db.execute(
        """SELECT state,count(*) FROM jobs WHERE route=? AND history=1
      AND CAST(ids AS INTEGER) BETWEEN ? AND ? GROUP BY state""",
        (r["id"], r["lo"], r["hi"]),
    )
    counts = dict(rows)
    total = sum(counts.values())
    done = counts.get("done", 0)
    queued = counts.get("ready", 0) + counts.get("failed", 0)
    deleted = db.execute(
        "SELECT count(*) FROM jobs WHERE route=? AND missing=1", (r["id"],)
    ).fetchone()[0]
    status = "paused" if r["paused"] else "active" if pct < 100 else "scanned"
    ratio = f"{100 * done // total}%" if total else "—"
    lines = [
        f"History #{r['id']} • {status} • scan {pct}% by ID",
        f"IDs {r['lo']}–{r['hi']} • scanned {r['scanned']} • ignored {r['ignored']}",
        f"Published {done}/{total} discovered ({ratio}) • missing across route {deleted}",
    ]
    if not r["paused"] and pct < 100:
        remaining = max(0, r["hi"] - r["pos"])
        # Fast scan processes up to ~500 IDs per pass (~3s per pass including pacing).
        scan_secs = max(3, ((remaining + 499) // 500) * 3)
        lines.append(f"Scan ETA: {format_eta(scan_secs)} ({remaining} IDs left)")
    schedule = str(r["schedule"] or "")
    if queued and schedule.isdigit():
        step = max(5, int(schedule))
        lines.append(f"Queue ETA: {format_eta(queued * step)} ({queued} queued)")
    lines.append(" ".join(f"{k} {v}" for k, v in counts.items()))
    return "\n".join(lines)


def mark_missing(db, job):
    db.execute(
        """UPDATE jobs SET missing=1,retry_at=0,
        state=CASE WHEN state IN ('ready','failed') THEN 'deleted' ELSE state END
        WHERE id=?""",
        (job,),
    )


async def reconcile(client, db, route):
    # Bound Telegram reads even for ten-item albums. Keep delivery records.
    rows = db.execute(
        """SELECT id,ids FROM jobs WHERE route=? AND id>? AND missing=0
        AND state!='sending' ORDER BY id LIMIT 100""",
        (route["id"], route["audit"]),
    ).fetchall()
    batch = {}
    ids = []
    for row in rows:
        parts = list(map(int, row["ids"].split(",")))
        if len(ids) + len(parts) > 100:
            break
        batch[row["id"]] = parts
        ids.extend(parts)
    if not ids:
        with db:
            db.execute("UPDATE routes SET audit=0 WHERE id=?", (route["id"],))
        return
    posts = await client.get_messages(route["src"], ids=ids)
    if len(posts) != len(ids) or any(m and m.id != i for i, m in zip(ids, posts)):
        return
    missing = {i for i, m in zip(ids, posts) if m is None}
    with db:
        for jid, parts in batch.items():
            if missing.intersection(parts):
                mark_missing(db, jid)
        db.execute("UPDATE routes SET audit=? WHERE id=?", (max(batch), route["id"]))


def rotate(db, provider, names):
    key = "pool_" + provider
    with db:
        db.execute("INSERT OR IGNORE INTO settings VALUES(?,0)", (key,))
        n = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()[0]
        db.execute(
            "UPDATE settings SET value=? WHERE key=?", ((n + 1) % len(names), key)
        )
    return names[n % len(names)]


def failure(db, job, exc, transient):
    attempts = job["attempts"] + 1
    retry = time.time() + 60 * 2 ** (attempts - 1) if transient and attempts <= 3 else 0
    with db:
        db.execute(
            """UPDATE jobs SET error=?, attempts=?,
            retry_at=CASE WHEN state='sending' THEN 0 ELSE ? END,
            state=CASE WHEN state='sending' THEN 'review' ELSE 'failed' END
            WHERE id=? AND missing=0 AND state IN ('ready','failed','sending')""",
            (type(exc).__name__, attempts, retry, job["job"]),
        )
