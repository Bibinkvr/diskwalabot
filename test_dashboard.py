import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from app import command
from controls import get, inside, put, reset_day
from core import database
from dashboard import Dashboard
from test_backlog import Source
from test_relay import OUT, msg
from worker import StorageFull, scan, tick


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.publisher = AsyncMock()
        self.publisher.get_entity.return_value = NS(title="Destination")
        self.publisher.prepare.side_effect = lambda user, media: media
        self.db = database(":memory:")
        self.addCleanup(self.db.close)
        self.client = Source(3)
        self.client.get_entity = AsyncMock(
            return_value=NS(title="Channel", bot=True, username="ExampleBot")
        )
        self.client.get_dialogs = AsyncMock(return_value=[])

        async def channel(client, value, destination=False):
            return int(value)

        self.ui = Dashboard(self.db, self.client, command, channel, bot=self.publisher)
        with self.db:
            self.db.execute("INSERT INTO routes(src,dst,cursor) VALUES(-1,-2,0)")

    def r(self):
        return self.ui.route(1)

    async def click(self, cmd):
        text, rows = await self.ui.handle(cmd, True, True)
        self.assertTrue(text)
        self.assertLessEqual(len(text), 4096)
        for row in rows:
            for btn in row:
                self.assertLessEqual(len(btn.data), 64)
        return rows

    async def reply(self, value):
        return await self.ui.handle(value, False, True)

    async def test_menus(self):
        for cmd in (
            "home",
            "routes",
            "monitor",
            "stats",
            "export",
            "route 1",
            "progress 1",
            "queue",
            "queue 0 1 cached",
            "pools",
            "pool dw",
            "pool tb",
            "time 0",
            "limits 1",
            "config",
            "maintenance",
            "owner",
            "filters 1",
            "chats",
            "help",
            "account",
            "probe 1",
            "clones",
        ):
            await self.click(cmd)

    async def test_inline_creation_and_range(self):
        await self.click("source")
        await self.reply("-3")
        _, rows = await self.reply("-4")
        await self.ui.bulk("-3 -> -4 2")
        self.assertEqual(self.ui.route(2)["pos"], 1)
        await self.click("range 2")
        await self.reply("1 3")
        self.assertEqual(self.ui.route(2)["lo"], 1)
        with self.assertRaises(ValueError):
            await self.ui.bulk("-7 -8\n-8 -9")
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM routes").fetchone()[0], 2
        )

    async def test_approval_replay(self):
        await self.click("toggle")
        rows = await self.click("confirm delete 1")
        token = rows[0][0].data.decode()
        await self.click(token)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM routes").fetchone()[0], 0
        )
        text, _ = await self.ui.handle(token, True, True)
        self.assertIn("expired", text)
        with self.assertRaises(PermissionError):
            await self.click("wipe 0")

    async def test_pool(self):
        await self.click("editpool dw")
        _, rows = await self.reply("@ExampleBot")
        self.assertEqual(get(self.db, "bots:dw"), 0)
        await self.click(rows[0][0].data.decode())
        self.assertIn("ExampleBot", get(self.db, "bots:dw"))

    async def test_caption_quota_and_cache(self):
        await scan(self.client, self.db, self.r())
        await self.click("custom 1")
        await self.reply("1 1")
        await self.click("interval 1 3600")
        await self.click("flipc 1")
        await self.click("header 0")
        await self.reply("Global")
        await self.click("footer 1")
        await self.reply("Footer")
        await self.click("remove 0")
        await self.reply("diskwala")
        with patch("worker.convert", return_value=(OUT, msg(8, OUT))) as send:
            await tick(self.client, self.db, self.publisher)
            await tick(self.client, self.db, self.publisher)
            self.assertEqual(self.r()["converted"], 1)
            self.publisher.send_message.assert_not_awaited()
            await self.click("flipf 1")
            await tick(self.client, self.db, self.publisher)
            await tick(self.client, self.db, self.publisher)
            self.assertEqual(self.r()["published"], 1)
            self.assertEqual(send.await_count, 1)
            self.assertEqual(
                self.publisher.send_message.await_args.args[1],
                "Global\n\n" + OUT + "\n\nFooter",
            )
        with self.db:
            reset_day(self.db, time.time() + 86400)
        self.assertEqual(self.r()["converted"], 0)

    async def test_storage_and_pause(self):
        await scan(self.client, self.db, self.r())
        with patch("worker.convert", side_effect=StorageFull()) as c:
            await self.click("toggle")
            await tick(self.client, self.db, self.publisher)
            c.assert_not_awaited()
            await self.click("toggle")
            await tick(self.client, self.db, self.publisher)
            self.assertEqual(get(self.db, "storage"), 1)
            await self.click("storage")
            self.assertFalse(get(self.db, "storage"))

    async def test_skip_expired_slot(self):
        with self.db:
            self.db.execute("UPDATE routes SET schedule='17:00',due=1")
        await tick(self.client, self.db, self.publisher)
        self.assertEqual(self.r()["published"], 0)

    async def test_windows(self):
        self.assertTrue(inside("22:00-06:00", "01:00"))
        self.assertFalse(inside("22:00-06:00", "12:00"))
        await self.click("hours 0 19:00-23:59")
        self.assertEqual(self.r()["hours"], "19:00-23:59")
        await self.click("cap 0 100")
        self.assertEqual(self.r()["flimit"], 100)

    async def test_actual_add_via_inline_buttons(self):
        attrs = AsyncMock(return_value=NS())
        from telethon import types

        channels = [
            types.Channel(
                id=i,
                title=str(i),
                photo=types.ChatPhotoEmpty(),
                date=None,
                creator=False,
                broadcast=True,
                admin_rights=types.ChatAdminRights(post_messages=True)
                if i == 4
                else None,
            )
            for i in (3, 4)
        ]
        attrs.return_value = channels[0]
        self.publisher.get_entity.return_value = channels[1]
        self.client.get_entity = attrs
        await self.click("source")
        await self.reply("-1000000000003")
        _, rows = await self.reply("-1000000000004")
        await self.click(rows[0][0].data.decode())
        self.assertEqual(self.ui.route(2)["hi"], 3)

    async def test_duplicate_process_guard(self):
        from tempfile import TemporaryDirectory

        from runtime import acquire

        with TemporaryDirectory() as folder:
            path = folder + "/lock"
            guard = acquire(path)
            with self.assertRaises(RuntimeError):
                acquire(path)
            guard.close()
            acquire(path).close()

    async def test_encrypted_roundtrip(self):
        from tempfile import TemporaryDirectory

        from cryptography.fernet import Fernet
        from telethon.crypto import AuthKey

        from runtime import SessionStore

        with TemporaryDirectory() as folder:
            store = SessionStore(folder, Fernet.generate_key().decode())
            ses = store.open()
            ses.set_dc(2, "127.0.0.1", 443)
            ses.auth_key = AuthKey(data=bytes(range(256)))
            store.save(NS(session=ses))
            self.assertEqual(store.open().auth_key.key, ses.auth_key.key)
            self.assertNotIn(ses.save().encode(), store.path.read_bytes())
            with self.assertRaises(RuntimeError):
                SessionStore(folder, None)
            store.clear()
            self.assertFalse(store.path.exists())

    async def test_clone_lifecycle(self):
        from tempfile import TemporaryDirectory

        from clones import Clones

        with TemporaryDirectory() as folder:
            manager = Clones(__import__("pathlib").Path(folder))
            self.ui.clones = manager
            await self.click("profile")
            await self.reply("Shop1")
            self.assertEqual(manager.profiles(), ["Shop1"])
            with self.assertRaises(ValueError):
                manager.create("../bad")
            with self.assertRaises(ValueError):
                await manager.launch("Shop1")
            (manager.root / "Shop1" / ".env").write_text(
                "OWNER_ID=9\nAPI_ID=4\nAPI_HASH=test\nBOT_TOKEN=dummy\n"
            )
            proc = AsyncMock()
            proc.returncode = 0
            with patch(
                "clones.asyncio.create_subprocess_exec", return_value=proc
            ) as start:
                await self.click("launch Shop1")
                self.assertNotIn("BOT_TOKEN", start.await_args.kwargs["env"])
            rows = await self.click("archive Shop1")
            await self.click(rows[0][0].data.decode())
            self.assertEqual(manager.profiles(), [])

    async def test_conversion_failover(self):
        await scan(self.client, self.db, self.r())
        with self.db:
            put(self.db, "bots:dw", '["FirstBot","SecondBot"]')
        with patch(
            "worker.convert", side_effect=[ValueError(), (OUT, msg(5, OUT))]
        ) as convert:
            await tick(self.client, self.db, self.publisher)
            self.assertEqual(
                [c.kwargs["name"] for c in convert.await_args_list],
                ["FirstBot", "SecondBot"],
            )
            self.publisher.send_message.assert_awaited_once()

    async def test_shared_source_cap(self):
        with self.db:
            self.db.execute("INSERT INTO routes(src,dst,cursor) VALUES(-1,-3,0)")
        for r in [self.r(), self.ui.route(2)]:
            await scan(self.client, self.db, r)
        await self.click("shared 1")
        await self.reply("1")
        with patch("worker.convert", return_value=(OUT, msg(8, OUT))) as convert:
            await tick(self.client, self.db, self.publisher)
            await tick(self.client, self.db, self.publisher)
            self.assertEqual(convert.await_count, 1)
            await self.click("shared 2")
            await self.reply("0")
            await tick(self.client, self.db, self.publisher)
            self.assertEqual(convert.await_count, 2)

    async def tap(self, rows, *labels):
        for label in labels:
            btn = next((btn for row in rows for btn in row if btn.text == label), None)
            self.assertIsNotNone(btn, label)
            rows = await self.click(btn.data.decode())
        return rows

    async def test_button_only_picker_and_first_id(self):
        self.client.get_dialogs.return_value = [
            NS(id=i, entity=NS(creator=True, broadcast=True), name=n, is_channel=True)
            for i, n in [(-3, "Source"), (-4, "Destination")]
        ]
        rows = await self.click("routes")
        await self.tap(
            rows,
            "＋ Add route",
            "Choose from my channels",
            "Source · -3",
            "Choose from my channels",
            "Destination · -4",
            "Start at ID",
            "2",
            "✓ Apply",
        )
        route = self.ui.route(2)
        self.assertEqual(
            (route["src"], route["dst"], route["lo"], route["hi"]), (-3, -4, 2, 3)
        )

    async def test_button_only_range_limits_schedule(self):
        await scan(self.client, self.db, self.r())
        await self.tap(
            await self.click("route 1"),
            "Old posts",
            "Choose ID range",
            "1",
            "Next number",
            "3",
            "✓ Apply",
        )
        self.assertEqual((self.r()["lo"], self.r()["hi"]), (1, 3))
        await self.tap(
            await self.click("route 1"),
            "Limits",
            "Separate custom limits",
            "5",
            "0",
            "Next number",
            "2",
            "5",
            "✓ Apply",
        )
        self.assertEqual((self.r()["climit"], self.r()["flimit"]), (50, 25))
        await self.tap(
            await self.click("route 1"),
            "Time & interval",
            "Custom interval / slots",
            *"09:00,18:30",
            "✓ Apply",
        )
        self.assertEqual(self.r()["schedule"], "09:00,18:30")
        await self.tap(
            await self.click("route 1"),
            "Time & interval",
            "Window",
            *"07:00-21:00",
            "✓ Apply",
        )
        self.assertEqual(self.r()["hours"], "07:00-21:00")

    async def test_button_clear_and_no_chat_commands(self):
        rows = await self.click("filters 1")
        await self.tap(rows, "Edit header")
        _, rows = await self.reply("News")
        self.assertEqual(self.r()["header"], "News")
        await self.tap(rows, "Clear header")
        self.assertEqual(self.r()["header"], "")
        for text in ("/pause 1", "/set_limit 1 30 10", "/hstop 1 confirm", "toggle"):
            _, rows = await self.reply(text)
            self.assertTrue(any(btn.data == b"routes" for row in rows for btn in row))
        self.assertEqual(
            (self.r()["enabled"], self.r()["climit"], self.r()["paused"]), (1, 40, 0)
        )

    async def test_expired_pad(self):
        rows = await self.click("range 1")
        old = rows[0][0].data.decode()
        await self.click("speed 1")
        text, _ = await self.ui.handle(old, True, True)
        self.assertIn("expired", text)
        self.assertEqual(self.r()["schedule"], "30")

    async def test_all_sources_button(self):
        await self.ui.bulk("-3 -4")
        self.assertEqual(self.ui.route(2)["hi"], 3)
        with self.db:
            self.db.execute("UPDATE routes SET initialized=1,cursor=3,hi=0,pos=0")
            self.db.execute("UPDATE routes SET paused=1 WHERE id=2")
        await self.tap(await self.click("routes"), "Scan all sources", "Confirm")
        self.assertEqual(self.r()["hi"], 3)
        self.assertEqual(self.ui.route(2)["hi"], 0)
