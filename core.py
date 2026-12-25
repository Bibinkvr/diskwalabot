import re
import sqlite3
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from backlog import migrate
from controls import get, inside, local
from dedup import install
from groups import install_groups

URL = re.compile(r"""https?://[^\s<>"'\u200b]+""", re.IGNORECASE)
DOMAINS = {
    "dw": {"diskwala.com"},
    "tb": {
        "terabox.com",
        "1024terabox.com",
        "teraboxapp.com",
        "teraboxlink.com",
        "teraboxshare.com",
        "terasharelink.com",
        "terasharefile.com",
        "4funbox.com",
        "mirrobox.com",
        "nephobox.com",
        "freeterabox.com",
        "1024tera.com",
        "terabox.app",
        "tera-box.com",
    },
}


def kind(url):
    try:
        u = urlsplit(url)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.port:
            return
        if not u.path.strip("/") or u.path.strip("/").lower() in (
            "botinfo",
            "login",
            "register",
        ):
            return
        for provider, domains in DOMAINS.items():
            if any(u.hostname == d or u.hostname.endswith("." + d) for d in domains):
                return provider
    except ValueError:
        return


def links(messages):
    found = {}
    for m in messages:
        values = [m.raw_text or ""]
        values.extend(getattr(e, "url", "") for e in m.entities or [])
        for row in m.buttons or []:
            values.extend(b.url or "" for b in row)
        for value in values:
            for url in URL.findall(value or ""):
                url = url.rstrip(".,!?:;)]}।")
                if kind(url):
                    found[url] = kind(url)
    return found


def url_key(url):
    u = urlsplit(url)
    host = (u.hostname or "").lower().removeprefix("www.")
    return f"{host}{u.path.rstrip('/')}"


def same_disk_file(a, b):
    if kind(a) != "dw" or kind(b) != "dw":
        return False
    return urlsplit(a).path.rstrip("/") == urlsplit(b).path.rstrip("/")


def accepted(message, request, original, *, matched_media=False):
    if message.out or (
        message.reply_to_msg_id != request
        and not (
            matched_media and message.reply_to_msg_id is None and kind(original) == "dw"
        )
    ):
        return
    results = links([message])
    if len(results) == 1:
        result, provider = next(iter(results.items()))
        if provider == "dw" and not same_disk_file(result, original):
            return result


def render(route, outputs):
    text = "\n\n".join(
        filter(None, [route["header"], "\n".join(outputs), route["footer"]])
    )
    if any(kind(x) for x in URL.findall(route["header"] + " " + route["footer"])):
        raise ValueError("Template contains source link")
    return text


def next_time(schedule, now, zone):
    if schedule.isdigit():
        return now + max(5, int(schedule))
    local = datetime.fromtimestamp(now, ZoneInfo(zone))
    slots = []
    for part in schedule.split(","):
        if not re.fullmatch(r"\d\d:\d\d", part):
            raise ValueError()
        h, m = map(int, part.split(":"))
        slot = local.replace(hour=h, minute=m, second=0, microsecond=0)
        slots.append((slot + timedelta(days=slot.timestamp() <= now)).timestamp())
    return min(slots)


def database(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS routes(
      id INTEGER PRIMARY KEY, src INTEGER, dst INTEGER, cursor INTEGER,
      enabled INTEGER DEFAULT 1, schedule TEXT DEFAULT '30', due REAL DEFAULT 0,
      header TEXT DEFAULT '', footer TEXT DEFAULT '', error TEXT DEFAULT '',
      UNIQUE(src,dst));
    CREATE TABLE IF NOT EXISTS jobs(
      id INTEGER PRIMARY KEY, route INTEGER, tag TEXT, ids TEXT,
      state TEXT DEFAULT 'ready', error TEXT DEFAULT '', UNIQUE(route,tag));
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value INTEGER);
    INSERT OR IGNORE INTO settings VALUES('last',0);
    UPDATE jobs SET state='review',error='Delivery uncertain' WHERE state='sending';
    """)
    migrate(db)
    install(db)
    install_groups(db)
    return db


def choose(db, now, root=0, lane="any"):
    if get(db, "paused") or get(db, "storage"):
        return None
    clock = local(now).strftime("%H:%M")
    db.create_function("inside", 2, inside)
    return db.execute(
        """WITH usage AS (SELECT src, sum(converted) used FROM routes GROUP BY src), candidates AS (
        SELECT j.id AS job,j.ids,j.history,j.attempts,j.payload,j.sequence,j.responses,j.request_id,j.request_bot,r.*,coalesce(o.filled,0) AS filled,usage.used,coalesce(s.value,0) AS shared,
          ((r.flimit=0 OR r.published<r.flimit) AND
           (r.instant_f OR (r.due<=? AND inside(r.hours,?)))) AS deliver
          FROM effective r LEFT JOIN occupancy o ON o.root=r.root JOIN jobs j ON j.route=r.id
          JOIN usage ON usage.src=r.src LEFT JOIN settings s ON s.key='source:'||r.src
          WHERE r.enabled=1 AND j.missing=0 AND (?=0 OR r.root=?)
          AND (?='any' OR (?='send')=(j.payload!=''))
          AND (j.state='ready' OR (j.state='failed' AND j.retry_at>0 AND j.retry_at<=?))
          AND (j.history=0 OR r.paused=0))
        SELECT * FROM candidates WHERE
        (payload!='' AND deliver) OR
        (payload='' AND filled<capacity AND (shared=0 OR used<shared) AND (climit=0 OR converted<climit) AND (deliver OR pilot OR instant_c OR ? OR (? AND (climit>0 OR shared>0))))
        ORDER BY payload='',CASE WHEN payload!='' THEN sequence END,
        CASE WHEN ?!=0 THEN id<=turn END,CASE WHEN ?!=0 THEN id END,
        history != ((SELECT value FROM settings WHERE key='burst')>=4),
        src >= (SELECT value FROM settings WHERE key='last'),src DESC, payload='' ,job LIMIT 1""",
        (
            now,
            clock,
            root,
            root,
            lane,
            lane,
            now,
            get(db, "batch") == 1,
            get(db, "batch") == 2,
            root,
            root,
        ),
    ).fetchone()


def ingest(
    db,
    route,
    messages,
    now,
    full=False,
    *,
    history=False,
    end=None,
    excluded=(),
    manual=False,
):
    column = "pos" if history else "cursor"
    complete = not full
    groups = {}
    for m in messages:
        tag = f"a{m.grouped_id}" if m.grouped_id else f"m{m.id}"
        groups.setdefault(tag, []).append(m)
    with db:
        for tag, group in groups.items():
            last = group[-1]
            if (
                full and last is messages[-1] and last.grouped_id
            ) or now - last.date.timestamp() < 12:
                complete = False
                break
            protected = any(getattr(m, "noforwards", False) for m in group)
            if protected:
                db.execute(
                    "INSERT OR IGNORE INTO jobs(route,tag,ids,history,state,error) VALUES(?,?,?,?, 'protected','Forwarding disabled')",
                    (route, tag, ",".join(str(m.id) for m in group), int(history)),
                )
            found = links(group)
            eligible = not protected and tag not in excluded and bool(found)
            if eligible:
                keys = sorted({url_key(u) for u in found})
                existing_tag = db.execute(
                    "SELECT id FROM jobs WHERE route=? AND tag=?", (route, tag)
                ).fetchone()
                if not existing_tag:
                    seen_count = db.execute(
                        "SELECT count(*) FROM seen_links WHERE route=? AND url_key IN ("
                        + ",".join("?" for _ in keys)
                        + ")",
                        (route, *keys),
                    ).fetchone()[0]
                    if seen_count == len(keys):
                        eligible = False
            if eligible:
                cur = db.execute(
                    "INSERT INTO jobs(route,tag,ids,history) VALUES(?,?,?,?) ON CONFLICT(route,tag) DO UPDATE SET state='ready',attempts=0 WHERE jobs.state='stopped' AND jobs.missing=0",
                    (route, tag, ",".join(str(m.id) for m in group), int(history)),
                )
                jid = cur.lastrowid or (
                    existing_tag["id"] if existing_tag else 0
                )
                if jid:
                    db.executemany(
                        "INSERT OR IGNORE INTO seen_links(route,url_key,job) VALUES(?,?,?)",
                        [(route, k, jid) for k in keys],
                    )
            if manual:
                continue
            db.execute(
                f"UPDATE routes SET {column}=?,error='',scanned=scanned+?,ignored=ignored+? WHERE id=?",
                (last.id, int(history), int(history and not eligible), route),
            )
        if history and complete and not manual:
            db.execute("UPDATE routes SET pos=? WHERE id=?", (end, route))


def converted_caption(source, reply, output):
    """Keep source-matched lines and the verified URL, dropping backup invites."""
    original = {line.strip() for line in source.splitlines()}
    lines = []
    inserted = False
    for raw in reply.splitlines():
        line = raw.strip()
        if (
            re.search(
                r"(?i)\b(?:backup|filenext|subscribe|join telegram|click here|watch now)\b",
                line,
            )
            and output not in line
        ):
            continue
        if re.fullmatch(r"[_─—-]+", line):
            continue
        if output in line and not inserted:
            prefix = line.partition(output)[0].strip()
            label = (
                prefix + " " if re.fullmatch(r"[A-Za-z0-9]{1,8}\s*:", prefix) else ""
            )
            if prefix in ("📥", "📩", "📨", "📤"):
                label = prefix
            lines.append(label + output)
            inserted = True
        elif (
            line
            and line in original
            and not re.search(
                r"(?i)https?://|www\.|t\.me/|telegram\.me/|@\w|(?:terasharefile|diskwala|terabox)\.com",
                line,
            )
        ):
            lines.append(line)
    if not inserted:
        lines.append(output)
    return "\n".join(lines)
