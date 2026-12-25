import os
import sqlite3
import time
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from app import command
from backlog import reconcile, rotate
from core import choose, database
from test_relay import OUT, msg
from worker import pool, scan, tick


class Source:
    def __init__(self, n):
        self.posts = {
            i: msg(i, f"https://diskwala.com/app/source-{i}") for i in range(1, n + 1)
        }
        self.send_message = AsyncMock()

    async def get_messages(self, src, ids=None, limit=None):
        if limit:
            return list(self.posts.values())[-limit:]
        if isinstance(ids, int):
            return self.posts.get(ids)
        return [self.posts.get(i) for i in ids]

    async def iter_messages(self, src, min_id, max_id, reverse, limit):
        selected = [
            p
            for i, p in self.posts.items()
            if min_id < i and (not max_id or i < max_id)
        ]
        for p in selected[:limit]:
            yield p


class Backlog(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.publisher = AsyncMock()
        self.publisher.prepare.side_effect = lambda user, media: media
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = self.temp.name + "/db"
        self.db = database(self.path)
        self.addCleanup(lambda: self.db.close())
        with self.db:
            self.db.execute("INSERT INTO routes(src,dst,cursor) VALUES(-1,-2,0)")
        self.client = Source(5)

    def route(self):
        return self.db.execute("SELECT * FROM routes").fetchone()

    async def step(self):
        await scan(self.client, self.db, self.route())

    async def cmd(self, text):
        return await command(self.client, self.db, text)

    async def test_large_restart_and_live_priority(self):
        self.client = Source(2505)
        await self.step()
        self.client.posts[2506] = msg(2506, "https://diskwala.com/f/2506")
        self.db.close()
        self.db = database(self.path)
        for _ in range(26):
            await self.step()
        self.assertEqual(choose(self.db, time.time())["ids"], "2506")
        self.assertEqual(self.route()["scanned"], 2505)
        self.assertIn("scan 100%", await self.cmd("/progress 1"))
        await self.cmd("/history 1 1 100")
        await self.step()
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 2506
        )

    async def test_range_pause_and_stop(self):
        with self.db:
            self.db.execute("UPDATE routes SET initialized=1,cursor=5")
        await self.cmd("/history 1 2 4")
        await self.step()
        self.assertEqual(
            [r[0] for r in self.db.execute("SELECT ids FROM jobs ORDER BY id")],
            ["2", "3", "4"],
        )
        await self.cmd("/hpause 1")
        self.assertIsNone(choose(self.db, 100))
        self.client.posts[6] = msg(6)
        await self.step()
        self.assertEqual(choose(self.db, 100)["ids"], "6")
        await self.cmd("/hresume 1")
        self.db.execute("UPDATE settings SET value=4 WHERE key='burst'")
        self.assertEqual(choose(self.db, 100)["ids"], "2")
        await self.cmd("/hstop 1 confirm")
        await self.cmd("/history 1 3 3")
        await self.step()
        self.assertEqual(choose(self.db, 100)["ids"], "3")

    async def test_deleted_source(self):
        await self.step()
        self.db.execute("UPDATE jobs SET state='done' WHERE id=1")
        del self.client.posts[1], self.client.posts[2]
        await reconcile(self.client, self.db, self.route())
        self.assertEqual(
            [
                tuple(x)
                for x in self.db.execute(
                    "SELECT id,state FROM jobs WHERE missing ORDER BY id"
                )
            ],
            [(1, "done"), (2, "deleted")],
        )
        self.assertEqual(choose(self.db, 100)["ids"], "3")

    async def test_retry_limits(self):
        self.client = Source(1)
        await self.step()
        with patch("worker.convert", side_effect=TimeoutError()) as mock:
            for attempt in range(4):
                await tick(self.client, self.db, self.publisher)
                row = self.db.execute("SELECT * FROM jobs").fetchone()
                self.assertEqual(row["attempts"], attempt + 1)
                self.assertIsNone(choose(self.db, time.time()))
                if attempt < 3:
                    self.assertAlmostEqual(
                        row["retry_at"] - time.time(), 60 * 2**attempt, delta=2
                    )
                    self.db.execute("UPDATE jobs SET retry_at=1")
            await tick(self.client, self.db, self.publisher)
            self.assertEqual(mock.await_count, 4)
        await self.cmd("/retryfailed 1")
        self.assertEqual(choose(self.db, time.time())["attempts"], 0)

    async def test_delivery_uncertainty(self):
        self.client = Source(1)
        await self.step()
        self.publisher.send_message.side_effect = TimeoutError()
        with patch("worker.convert", return_value=(OUT, msg(2, OUT))):
            await tick(self.client, self.db, self.publisher)
        await self.cmd("/retryfailed 1")
        self.assertEqual(
            tuple(self.db.execute("SELECT state,retry_at FROM jobs").fetchone()),
            ("review", 0),
        )

    def test_persistent_pools(self):
        with patch.dict(os.environ, DW_BOTS="@FirstBot,SecondBot", TB_BOTS="ThirdBot"):
            self.assertEqual(rotate(self.db, "dw", pool("dw")), "FirstBot")
            self.db.close()
            self.db = database(self.path)
            self.assertEqual(rotate(self.db, "tb", pool("tb")), "ThirdBot")
            self.assertEqual(rotate(self.db, "dw", pool("dw")), "SecondBot")
            self.assertEqual(rotate(self.db, "dw", pool("dw")), "FirstBot")

    async def test_v5_migration(self):
        self.db.close()
        os.unlink(self.path)
        old = sqlite3.connect(self.path)
        old.executescript("""
        CREATE TABLE routes(id INTEGER PRIMARY KEY, src INTEGER, dst INTEGER,cursor INTEGER,
        enabled INTEGER DEFAULT 1,schedule TEXT DEFAULT '30',due REAL DEFAULT 0,
        header TEXT DEFAULT '',footer TEXT DEFAULT '',error TEXT DEFAULT '',UNIQUE(src,dst));
        CREATE TABLE jobs(id INTEGER PRIMARY KEY,route INTEGER,tag TEXT,ids TEXT,state TEXT DEFAULT 'ready',error TEXT DEFAULT '',UNIQUE(route,tag));
        INSERT INTO routes(src,dst,cursor) VALUES(-1,-2,3);
        INSERT INTO jobs(route,tag,ids,state) VALUES(1,'m1','1','done'),(1,'m2','2','sending'),(1,'m3','3','ready');
        """)
        old.close()
        self.db = database(self.path)
        await self.step()
        self.assertEqual(
            [r[0] for r in self.db.execute("SELECT state FROM jobs ORDER BY id")],
            ["done", "review", "ready", "ready", "ready"],
        )
        self.assertEqual(self.route()["cursor"], 5)

    async def test_duplicate_url_skipped(self):
        self.client = Source(2)
        self.client.posts[3] = msg(3, "https://diskwala.com/app/source-1")
        await self.step()
        rows = list(self.db.execute("SELECT ids FROM jobs ORDER BY id"))
        self.assertEqual([r[0] for r in rows], ["1", "2"])


def unique_reply(client, provider, url, *args, **kwargs):
    output = OUT + "-" + url.rsplit("/", 1)[-1]
    return output, msg(2, output)
