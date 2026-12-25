"""Persistent limits, sending windows, caption rules and converter settings."""

import json
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo


def get(db, key, default=0):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, value))


def local(now):
    return datetime.fromtimestamp(now, ZoneInfo(os.getenv("TIMEZONE", "Asia/Kolkata")))


def window(spec):
    if spec == "-":
        return ""
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d", spec):
        raise ValueError("Invalid time window")
    return spec


def inside(spec, clock):
    if not spec:
        return True
    a, b = spec.split("-")
    return a <= clock <= b if a <= b else clock >= a or clock <= b


DEFAULT_ROUTE_LIMIT = 40


def reset_day(db, now):
    day = local(now).date().isoformat()
    db.execute(
        "UPDATE routes SET day=?,converted=0,published=0 WHERE day!=?", (day, day)
    )


def can_send(r, now):
    return (
        r["enabled"]
        and (not r["flimit"] or r["published"] < r["flimit"])
        and (
            r["instant_f"]
            or (r["due"] <= now and inside(r["hours"], local(now).strftime("%H:%M")))
        )
    )


def can_convert(r):
    return not r["climit"] or r["converted"] < r["climit"]


def options(db, scope):
    return json.loads(get(db, f"format:{scope}", "{}"))


def clean(db, r, outputs):
    global_rules = options(db, 0)
    rules = global_rules.get("remove", []) + options(db, r["id"]).get("remove", [])
    body = "\n".join(outputs)
    parts = re.split(r"(https?://\S+)", body, flags=re.IGNORECASE)
    for i in range(0, len(parts), 2):
        for term in rules:
            parts[i] = re.sub(re.escape(term), "", parts[i], flags=re.IGNORECASE)
    return [
        "\n\n".join(
            line
            for line in [
                global_rules.get("header"),
                "".join(parts).strip(),
                global_rules.get("footer"),
            ]
            if line
        )
    ]


def names(db, provider, defaults):
    return json.loads(get(db, "bots:" + provider, "[]")) or defaults


def set_limits(db, rid, c, f):
    if not 0 <= c <= 1000 or not 0 <= f <= 1000:
        raise ValueError()
    db.execute(
        "UPDATE routes SET climit=?,flimit=? WHERE ?=0 OR id=?", (c, f, rid, rid)
    )


def batch_pending(db, mode, rid=0):
    """Account for the selected mode, paused lanes, limits and cached jobs."""
    return (
        db.execute(
            """
        SELECT 1 FROM effective r LEFT JOIN settings s ON s.key='source:'||r.src
        WHERE r.enabled AND (?=0 OR r.root=?)
        AND (?=1 OR r.climit>0 OR coalesce(s.value,0)>0)
        AND (r.climit=0 OR r.converted<r.climit)
        AND (coalesce(s.value,0)=0 OR (SELECT sum(converted) FROM routes WHERE src=r.src)<s.value)
        AND ((r.paused=0 AND r.pos<r.hi) OR EXISTS (
            SELECT 1 FROM jobs j WHERE j.route=r.id AND j.missing=0 AND j.payload=''
            AND (j.history=0 OR r.paused=0)
            AND (j.state='ready' OR (j.state='failed' AND j.retry_at>0))
        )) LIMIT 1""",
            (rid, rid, mode),
        ).fetchone()
        is not None
    )
