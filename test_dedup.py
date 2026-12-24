import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from core import database, ingest
from dedup import fingerprint
from test_backlog import Source
from test_relay import DW, OUT, TB, msg
from worker import tick


class Dedup(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = temp.name + "/relay.db"
        self.db = database(self.path)
        self.addCleanup(lambda: self.db.close())
        self.db.executemany(
            "INSERT INTO routes(src,dst,instant_f) VALUES(?,?,1)",
            [(-1, -10), (-2, -10), (-1, -20)],
        )
        self.client = Source(0)
        self.pub = AsyncMock()
        mock = patch("worker.convert", return_value=(OUT, msg(8, OUT)))
        self.convert = mock.start()
        self.addCleanup(mock.stop)

    async def post(self, route, text, *, history=False):
        i = len(self.client.posts) + 1
        post = msg(i, text)
        self.client.posts[i] = post
        ingest(self.db, route, [post], 100, history=history, end=i)
        await tick(self.client, self.db, self.pub)
        return self.db.execute(
            "SELECT state FROM jobs ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]

    async def test_history_live_restart_and_destination_isolation(self):
        self.assertEqual(await self.post(1, DW, history=True), "done")
        self.db.close()
        self.db = database(self.path)
        self.assertEqual(
            await self.post(2, "Changed http://www.diskwala.com/f/123/?utm_source=tg"),
            "duplicate",
        )
        self.assertEqual(await self.post(2, OUT), "duplicate")
        self.assertEqual(await self.post(3, DW), "done")
        self.assertEqual(self.convert.await_count, 2)
        self.assertEqual(
            [c.args[0] for c in self.pub.send_message.await_args_list], [-10, -20]
        )
        self.assertEqual(
            tuple(
                self.db.execute(
                    "SELECT converted,published FROM routes WHERE id=2"
                ).fetchone()
            ),
            (0, 0),
        )

    async def test_output_collision(self):
        await self.post(1, DW)
        self.assertEqual(await self.post(2, TB), "duplicate")
        self.assertEqual(self.convert.await_count, 2)
        self.pub.send_message.assert_awaited_once()
        self.assertEqual(
            self.db.execute("SELECT sum(converted) FROM routes").fetchone()[0], 1
        )

    async def test_mixed_post(self):
        await self.post(1, DW)
        other = OUT + "x"
        self.convert.return_value = (other, msg(9, other))
        self.assertEqual(await self.post(2, f"{DW} {TB} {TB}/"), "done")
        self.assertEqual(self.convert.await_count, 2)
        self.assertEqual(self.pub.send_message.await_args.args[1], other)

    async def test_cached_before_send(self):
        self.db.execute(
            "UPDATE routes SET instant_c=1,instant_f=0,due=9999999999 WHERE id=1"
        )
        self.assertEqual(await self.post(1, DW), "ready")
        self.assertEqual(await self.post(2, DW), "duplicate")
        self.db.execute("UPDATE routes SET instant_f=1 WHERE id=1")
        await tick(self.client, self.db, self.pub)
        self.pub.send_message.assert_awaited_once()
        self.convert.assert_awaited_once()

    async def test_hold_uncertain_and_disconnect(self):
        self.pub.send_message.side_effect = TimeoutError()
        self.assertEqual(await self.post(1, DW), "review")
        self.assertEqual(await self.post(2, DW), "duplicate")
        with self.db:
            self.db.execute("DELETE FROM jobs WHERE route=1")
        self.assertEqual(await self.post(2, DW), "duplicate")
        self.pub.send_message.assert_awaited_once()

    async def test_release_unsent(self):
        self.db.execute(
            "UPDATE routes SET instant_c=1,instant_f=0,due=9999999999 WHERE id=1"
        )
        await self.post(1, DW)
        self.db.execute("UPDATE jobs SET state='skipped',payload='' WHERE route=1")
        self.assertEqual(await self.post(2, DW), "done")

    def test_distinct_share_keys(self):
        self.assertNotEqual(fingerprint(TB), fingerprint(TB.upper()))
        self.assertNotEqual(fingerprint(TB + "?id=1"), fingerprint(TB + "?id=2"))
