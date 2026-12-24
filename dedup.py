"""Destination-scoped identities. Never persist URL secrets in the index."""

import hashlib
import json
from urllib.parse import parse_qsl, urlsplit


def fingerprint(url):
    parts = urlsplit(url)
    host = parts.hostname.removeprefix("www.")
    # Preserve case-sensitive share IDs, passwords, fragments and unknown parameters.
    query = [
        (k, v)
        for k, v in parse_qsl(
            parts.query, keep_blank_values=True, errors="surrogateescape"
        )
        if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid")
    ]
    identity = [host, parts.path.rstrip("/"), query, parts.fragment]
    return hashlib.sha256(json.dumps(identity).encode()).digest()


def install(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS link_index(
      destination INTEGER NOT NULL, fingerprint BLOB NOT NULL, owner INTEGER,
      PRIMARY KEY(destination,fingerprint)) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS link_owner ON link_index(owner);
    CREATE TRIGGER IF NOT EXISTS release_links AFTER UPDATE OF state ON jobs
    WHEN NEW.state IN ('deleted','protected','skipped','stopped','duplicate')
    BEGIN
      DELETE FROM link_index WHERE owner=NEW.id;
    END;
    CREATE TRIGGER IF NOT EXISTS unlink_job BEFORE DELETE ON jobs
    BEGIN
      UPDATE link_index SET owner=NULL WHERE owner=OLD.id AND OLD.state IN ('done','review','sending');
      DELETE FROM link_index WHERE owner=OLD.id;
    END;
    """)


def available(db, job, key):
    row = db.execute(
        "SELECT owner FROM link_index WHERE destination=? AND fingerprint=?",
        (job["dst"], key),
    ).fetchone()
    return row is None or row[0] == job["job"]


def skip_duplicate(db, job):
    db.execute(
        """UPDATE jobs SET state='duplicate',error='Already queued or sent',
                  payload='',retry_at=0 WHERE id=? AND state IN ('ready','failed')""",
        (job["job"],),
    )


def reserve(db, job, keys):
    # Called inside the same write transaction as the payload and quota updates.
    if not all(available(db, job, key) for key in keys):
        return False
    db.executemany(
        "INSERT OR IGNORE INTO link_index VALUES(?,?,?)",
        ((job["dst"], key, job["job"]) for key in keys),
    )
    return True
