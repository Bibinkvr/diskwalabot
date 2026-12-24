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


DAILY_CAP = 40


def daily_used(db, now=None):
    if now is None:
        import time

        now = time.time()
    day = local(now).date().isoformat()
    row = db.execute("SELECT used FROM daily_budget WHERE day=?", (day,)).fetchone()
    return (
        row[0]
        if row
        else db.execute(
            "SELECT coalesce(sum(converted),0) FROM routes WHERE day=?", (day,)
        ).fetchone()[0]
    )


def reset_day(db, now):
    day = local(now).date().isoformat()
    db.execute(
        "INSERT OR IGNORE INTO daily_budget(day,used) SELECT ?,coalesce(sum(converted),0) FROM routes WHERE day=?",
        (day, day),
    )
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
    parts = re.split(r"(https?://\S+)", body, flags=re.I)
    for i in range(0, len(parts), 2):
        for term in rules:
            parts[i] = re.sub(re.escape(term), "", parts[i], flags=re.I)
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
