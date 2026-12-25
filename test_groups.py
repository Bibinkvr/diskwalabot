import asyncio
import json
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telethon import TelegramClient, types
from telethon.sessions import MemorySession

from app import command
from controls import put
from core import database, ingest
from dashboard import Dashboard
from delivery import channel, refresh_peers
from groups import member, prepared
from test_backlog import Source, unique_reply
from test_delivery import entity
from test_relay import OUT, msg
from worker import run, tick


class Groups(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name + "/relay.db"
        self.db = database(self.path)
        self.addCleanup(lambda: self.db.close())
        self.user = AsyncMock()
        self.bot = AsyncMock()
        self.ui = Dashboard(self.db, self.user, command, channel, bot=self.bot)
        self.pub = AsyncMock()
        self.pub.prepare.side_effect = lambda u, m: m
        self.user.get_messages.side_effect = lambda src, ids: [
            msg(i, f"https://diskwala.com/app/{abs(src)}-{i}") for i in ids
        ]
        with self.db:
            for i in range(1, 4):
                self.db.execute(
                    "INSERT INTO routes(src,dst,initialized,cursor,instant_f,pilot) VALUES(?, -9,1,0,1,1)",
                    (-i,),
                )
        self.addCleanup(patch.stopall)
        self.convert = patch("worker.convert", side_effect=unique_reply).start()

    def grouped(self):
        for i in range(1, 4):
            if i > 1:
                member(self.db, 1, i, True)
            ingest(self.db, i, self.user.get_messages.side_effect(-i, [1, 2, 3]), 100)

    async def step(self, lane):
        await tick(self.user, self.db, self.pub, 1, lane)

    async def test_rotation_refill_restart(self):
        self.grouped()
        self.db.execute("UPDATE routes SET capacity=3,climit=4 WHERE id=1")
        for _ in range(5):
            await self.step("fill")
        self.assertEqual(self.convert.await_count, 3)
        self.assertEqual(prepared(self.db, 1), 3)
        self.db.close()
        self.db = database(self.path)
        await self.step("send")
        await self.step("fill")
        self.assertEqual(prepared(self.db, 1), 3)
        for _ in range(5):
            await self.step("send")
            await self.step("fill")
        self.assertEqual(
            [call.args[1] for call in self.pub.send_message.await_args_list],
            [OUT + "-" + part for part in ("1-1", "2-1", "3-1", "1-2")],
        )
        self.assertEqual(self.convert.await_count, 4)
        self.assertEqual(prepared(self.db, 1), 0)

    async def test_group_window_and_send_cap(self):
        self.grouped()
        self.db.execute(
            "UPDATE routes SET flimit=1,due=?,instant_f=0 WHERE id=1",
            (time.time() + 600,),
        )
        for _ in range(2):
            await self.step("fill")
        await self.step("send")
        self.pub.send_message.assert_not_awaited()
        self.db.execute("UPDATE routes SET due=0 WHERE id=1")
        await self.step("send")
        self.db.execute("UPDATE routes SET due=0 WHERE id=1")
        await self.step("send")
        self.pub.send_message.assert_awaited_once()
        self.assertEqual(prepared(self.db, 1), 1)

    async def test_wrong_destination(self):
        self.db.execute("UPDATE routes SET dst=-8 WHERE id=2")
        self.db.commit()
        with self.assertRaises(ValueError):
            member(self.db, 1, 2, True)
        self.assertEqual(self.ui.route(2)["parent"], 0)

    async def click(self, action, callback=True):
        text, rows = await self.ui.handle(action, callback, True)
        self.assertTrue(bytes(TelegramClient.build_reply_markup(rows)))
        self.keys = {x.text: x.data.decode() for row in rows for x in row}
        self.assertTrue(all(len(v.encode()) <= 64 for v in self.keys.values()))
        return text

    async def tap(self, *labels):
        for label in labels:
            result = await self.click(self.keys[label])
        return result

    async def test_buttons(self):
        await self.click("route 1")
        await self.tap("Route settings & sources", "Rename")
        await self.click("Kerala", False)
        await self.tap("Capacity")
        await self.click("8", False)
        await self.tap("Auto-Pilot ON", "Edit sources")
        with self.db:
            put(self.db, "paused", 1)
        await self.tap("Add -2")
        self.assertEqual(self.ui.route(2)["parent"], 1)
        await self.tap("Prepared queue")
        self.assertEqual(self.ui.route(1)["label"], "Kerala")
        self.assertEqual(self.ui.route(1)["capacity"], 8)
        await self.click("members 1")
        await self.tap("Remove -2")
        self.assertEqual(self.ui.route(2)["enabled"], 0)
        self.assertIn("Next slot", await self.click("home"))

    async def test_optional_user(self):
        self.user.get_entity.side_effect = lambda target: entity(
            abs(target), target == -9
        )
        await self.click("group 1")
        await self.tap("Publisher • Bot", "Confirm")
        self.grouped()
        await self.step("fill")
        await self.step("send")
        self.user.send_message.assert_awaited_once()
        self.pub.send_message.assert_not_awaited()

    async def test_register_peers_and_link(self):
        src = entity(71)
        src.access_hash = 734
        dst = entity(72, True)
        dst.access_hash = 721
        self.user.get_entity.return_value = src
        self.bot.get_entity.return_value = dst
        self.bot.get_me.return_value = NS(id=100)
        self.user.get_me.return_value = NS(id=200)
        self.user.session = MemorySession()
        self.bot.session = MemorySession()
        for role in ("source", "destination"):
            await self.click("book " + role)
            await self.tap("＋ Register channel")
            await self.click("@" + role, False)
        await refresh_peers(self.db, self.user, self.bot)
        self.assertEqual(
            self.user.session.get_input_entity(-1000000000071).access_hash, 734
        )
        self.assertEqual(
            self.bot.session.get_input_entity(-1000000000072).access_hash, 721
        )
        self.user.get_messages.side_effect = None
        self.user.get_messages.return_value = [msg(9)]
        await self.click("pair destination -1000000000071 -1000000000072")
        self.user.iter_messages = lambda src, min_id, reverse, limit: Source(
            9
        ).iter_messages(src, min_id, 0, reverse, limit)
        await self.click("fetchlink 4")
        await self.click("https://t.me/c/71/4 2", False)
        self.assertEqual(
            [r[0] for r in self.db.execute("SELECT ids FROM jobs ORDER BY id")],
            ["4", "5"],
        )
        self.assertEqual(self.ui.route(4)["cursor"], 9)
        await self.click("fetchlink 4")
        await self.click("https://t.me/public_channel/6", False)
        self.assertEqual(self.ui.route(4)["lo"], 6)

    async def test_reply_album(self):
        patch.stopall()
        post = msg(1)
        ingest(self.db, 1, [post], 100)
        self.user.get_entity.return_value = NS(bot=True, id=71)
        self.user.forward_messages.return_value = msg(20)
        a = msg(21, OUT, album=998, reply=20)
        c = msg(22, "", album=998)
        for m in (a, c):
            m.media = types.MessageMediaPhoto(photo=types.PhotoEmpty(m.id))
        self.user.get_messages.side_effect = [
            [post],
            [a],
            [msg(23, "ad"), c, a],
            [post],
            [a, c],
        ]
        with patch("worker.asyncio.sleep", new=AsyncMock()):
            await self.step("fill")
        self.db.close()
        self.db = database(self.path)
        await self.step("send")
        self.assertEqual(self.pub.send_file.await_args.args[1], [a.media, c.media])
        record = json.loads(self.db.execute("SELECT responses FROM jobs").fetchone()[0])
        self.assertEqual(record[0]["ids"], [21, 22])

    async def test_live_scheduler_parallel(self):
        self.db.execute("UPDATE routes SET dst=src-100,cursor=1")
        for i in range(1, 4):
            ingest(self.db, i, self.user.get_messages.side_effect(-i, [1]), 100)
            await tick(self.user, self.db, self.pub, i, "fill")
        self.user.is_connected = lambda: True
        self.user.get_entity.return_value = entity(1)
        self.user.iter_messages = Source(0).iter_messages
        self.pub.bot = self.bot
        arrived = asyncio.Event()

        async def hold(*args, **kwargs):
            if self.pub.send_message.await_count == 3:
                arrived.set()
            await arrived.wait()

        self.pub.send_message.side_effect = hold
        with patch("worker.refresh_peers", new=AsyncMock()):
            task = asyncio.create_task(run(self.user, self.db, self.pub))
            try:
                await asyncio.wait_for(arrived.wait(), 3)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(
            len({c.args[0] for c in self.pub.send_message.await_args_list}), 3
        )

    async def test_remove_primary_keeps_jobs_and_budget(self):
        self.grouped()
        self.db.execute("UPDATE routes SET climit=2 WHERE id=1")
        await self.step("fill")
        await self.step("fill")
        put(self.db, "paused", 1)
        await self.click("members 1")
        await self.tap("Remove primary -1", "Confirm")
        self.assertEqual(self.ui.route(1)["src"], -2)
        self.assertEqual(self.ui.route(2)["src"], -1)
        self.assertFalse(self.ui.route(2)["enabled"])
        put(self.db, "paused", 0)
        await self.step("fill")
        self.assertEqual(self.convert.await_count, 2)
        await self.step("send")
        self.pub.send_message.assert_awaited_once_with(
            -9, OUT + "-2-1", parse_mode=None, link_preview=False
        )
        member(self.db, 1, 2, True)
        self.assertEqual(
            self.db.execute("SELECT converted FROM effective WHERE id=1").fetchone()[0],
            2,
        )

    async def test_lost_media_is_held(self):
        self.grouped()
        reply = msg(81, OUT)
        reply.relay_bot = 72
        reply.media = types.MessageMediaPhoto(photo=types.PhotoEmpty(77))
        self.convert.side_effect = None
        self.convert.return_value = (OUT, reply)
        await self.step("fill")
        self.user.get_messages.side_effect = [
            [msg(1, "https://diskwala.com/app/1-1")],
            [None],
        ]
        await self.step("send")
        self.pub.send_file.assert_not_awaited()
        self.pub.send_message.assert_not_awaited()
        self.assertEqual(
            self.db.execute("SELECT state FROM jobs WHERE id=1").fetchone()[0], "failed"
        )
