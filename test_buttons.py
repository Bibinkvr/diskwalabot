"""Drive the actual inline markup, including Telegram's callback adapter."""

import asyncio
import os
import tempfile
import time
import unittest
from contextlib import chdir
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from telethon import TelegramClient, events

import app
from controls import get, names, options, put
from core import database
from dashboard import Dashboard
from test_backlog import Source, unique_reply
from worker import scan, tick


class Buttons(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = database(":memory:")
        self.addCleanup(self.db.close)
        self.member = Source(8)
        self.member.get_entity = AsyncMock(
            side_effect=lambda name: NS(bot=True, username=name.lstrip("@"))
        )
        self.publisher = AsyncMock()
        self.ui = Dashboard(
            self.db, self.member, app.command, AsyncMock(), bot=self.publisher
        )
        with self.db:
            self.db.execute("INSERT INTO routes(src,dst,cursor) VALUES(-1,-2,0)")
        await scan(self.member, self.db, self.ui.route(1))
        await self.show("home")

    async def show(self, cmd, callback=True):
        self.text, rows = await self.ui.handle(cmd, callback, True)
        self.assertTrue(self.text)
        self.assertTrue(bytes(TelegramClient.build_reply_markup(rows)))
        self.keys = {btn.text: btn.data.decode() for row in rows for btn in row}
        self.assertTrue(all(0 < len(v.encode()) <= 64 for v in self.keys.values()))

    async def tap(self, *labels):
        for label in labels:
            self.assertIn(label, self.keys)
            await self.show(self.keys[label])

    def job(self, i=1):
        return self.db.execute("SELECT * FROM jobs WHERE id=?", (i,)).fetchone()

    async def test_duplicate_filters(self):
        self.db.execute("UPDATE jobs SET state='duplicate' WHERE id=1")
        await self.tap("📋 All queues", "Skipped", "Deleted", "Duplicates")
        self.assertIn("Duplicates • 1", self.text)
        await self.tap("Recheck 1")
        self.assertEqual(self.job()["state"], "ready")

    async def test_pagination_and_retry_skip(self):
        self.db.execute("UPDATE jobs SET state='failed' WHERE id IN (1,8)")
        await self.tap("📋 All queues")
        self.assertNotIn("‹ Previous", self.keys)
        await self.tap("Next ›")
        self.assertNotIn("Next ›", self.keys)
        await self.tap("‹ Previous", "Held", "Retry 1", "Confirm")
        self.assertEqual(self.job()["state"], "ready")
        await self.show("queue")
        await self.tap("Held", "Skip 8", "Cancel")
        self.assertEqual(self.job(8)["state"], "failed")
        await self.show("queue")
        await self.tap("Held", "Skip 8", "Confirm")
        self.assertEqual(self.job(8)["state"], "skipped")

    async def test_stop_resume_keeps_checkpoint(self):
        self.db.execute("UPDATE routes SET hi=20,pos=8")
        await self.show("route 1")
        await self.tap("Old posts", "Stop", "Confirm")
        self.assertEqual(self.job()["state"], "stopped")
        await self.tap("Refresh", "Resume history")
        self.assertEqual(self.job()["state"], "ready")
        self.assertEqual(self.ui.route(1)["pos"], 8)

    async def test_preconversion_and_stop(self):
        self.db.execute("UPDATE routes SET due=?", (time.time() + 1000,))
        await self.tap("⚡ Convert all now")
        self.assertEqual(get(self.db, "batch"), 1)
        with patch("worker.convert", side_effect=unique_reply):
            await tick(self.member, self.db, self.publisher)
            self.assertTrue(self.job()["payload"])
            self.publisher.send_message.assert_not_awaited()
            await self.tap("Stop preconversion")
            await tick(self.member, self.db, self.publisher)
            self.assertFalse(self.job(2)["payload"])
            await self.tap("Convert to limits")
            await tick(self.member, self.db, self.publisher)
            self.assertTrue(self.job(2)["payload"])
            await self.tap("Stop preconversion")
            await self.show("route 1")
            await self.tap("Convert queue now")
            await tick(self.member, self.db, self.publisher)
            self.assertTrue(self.job(3)["payload"])
            await self.tap("Instant send OFF")
            await tick(self.member, self.db, self.publisher)
            self.publisher.send_message.assert_awaited_once()

    async def test_converter_primary_remove_reset(self):
        await self.tap("🤖 Converter bots", "DiskWala → DiskWala")
        self.assertNotIn("Remove", self.keys)
        await self.tap("Replace")
        await self.show("FirstBot,SecondBot", False)
        await self.tap("Confirm", "↑ SecondBot")
        self.assertEqual(names(self.db, "dw", []), ["SecondBot", "FirstBot"])
        await self.tap("Remove SecondBot")
        self.assertEqual(names(self.db, "dw", []), ["FirstBot"])
        await self.tap("Defaults")
        self.assertEqual(names(self.db, "dw", ["original"]), ["original"])

    async def test_clear_filters_and_caption(self):
        await self.tap("⚙ Global config", "Caption & filters", "Edit footer")
        await self.show("Footer", False)
        await self.tap("Clear footer", "＋ Removal text")
        await self.show("word", False)
        await self.tap("Clear filters", "Confirm")
        self.assertFalse(options(self.db, 0)["remove"])
        self.assertFalse(options(self.db, 0)["footer"])

    async def test_maintenance_only_when_safe(self):
        await self.tap("Owner tools", "Maintenance", "Clear pending queues", "Confirm")
        self.assertEqual(self.job()["state"], "ready")
        await self.tap("🏠 Dashboard", "⏸ Pause relay")
        await self.tap("Owner tools", "Maintenance", "Clear pending queues", "Confirm")
        self.assertEqual(self.job()["state"], "skipped")
        await self.tap(
            "Owner tools", "Maintenance", "Reset reporting statistics", "Confirm"
        )
        self.assertGreater(get(self.db, "since"), 0)
        await self.tap("Owner tools", "Maintenance", "Delete all routes", "Confirm")
        self.assertIsNone(self.job())
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM routes").fetchone()[0], 0
        )
        await self.tap("Owner tools", "Maintenance", "Reset relay database", "Confirm")
        self.assertEqual(get(self.db, "since"), 0)
        self.assertTrue(get(self.db, "paused"))

    async def test_route_controls_and_keypad(self):
        await self.show("route 1")
        await self.tap("Pause route")
        self.assertFalse(self.ui.route(1)["enabled"])
        await self.tap("‹ Back", "Enable route", "‹ Back", "Limits", "Separate custom limits")
        await self.tap(
            "9", "Clear", "4", "1", "⌫", "0", "Next number", "2", "5", "✓ Apply"
        )
        route = self.ui.route(1)
        self.assertEqual(
            (route["enabled"], route["climit"], route["flimit"]), (1, 40, 25)
        )


class TelegramAdapter(unittest.IsolatedAsyncioTestCase):
    async def test_session_and_navigation(self):
        user, admin, newuser = AsyncMock(), MagicMock(), AsyncMock()
        user.is_user_authorized.return_value = True
        admin.start = AsyncMock()
        admin.on.side_effect = lambda event: self.register
        db = database(":memory:")
        self.addCleanup(db.close)

        async def press(data, owner=7):
            e = MagicMock(spec=events.CallbackQuery.Event)
            e.chat_id = e.sender_id = owner
            e.data = data.encode()
            e.edit, e.answer, e.respond = AsyncMock(), AsyncMock(), AsyncMock()
            await self.handler(e)
            if owner != 7:
                e.edit.assert_not_awaited()
                return
            e.answer.assert_awaited_once()
            e.edit.assert_awaited_once()
            self.assertNotIn("Action failed", e.edit.await_args.args[0])
            return {
                x.text: x.data.decode()
                for row in e.edit.await_args.kwargs["buttons"]
                for x in row
            }

        async def drive():
            await press("toggle", 8)
            self.assertFalse(get(db, "paused"))
            rows = await press("close")
            rows = await press(rows["Open dashboard"])
            rows = await press(rows["🟢 Account connected"])
            with db:
                put(db, "busy", 1)
            rows = await press(rows["Reconnect"])
            user.disconnect.assert_not_awaited()
            with db:
                put(db, "busy", 0)
            rows = await press(rows["Retry reconnect"])
            user.disconnect.assert_awaited_once()
            rows = await press(rows["🟢 Account connected"])
            rows = await press(rows["Log out"])
            rows = await press(rows["Confirm"])
            user.log_out.assert_awaited_once()
            self.assertIn("Connect account • QR", rows)
            self.assertNotIn("Local OTP", rows)
            newuser.is_user_authorized.return_value = False
            rows = await press(rows["Connect account • QR"])
            self.assertIn("🟢 Account connected", rows)

        admin.run_until_disconnected = drive

        async def parked(*args):
            await asyncio.Event().wait()

        with (
            tempfile.TemporaryDirectory() as temp,
            chdir(temp),
            patch.dict(
                os.environ,
                {
                    "API_ID": "1",
                    "API_HASH": "dummy",
                    "OWNER_ID": "7",
                    "BOT_TOKEN": "dummy",
                    "RELAY_CHILD": "1",
                    "SESSION_KEY": "",
                },
            ),
            patch.object(app, "TelegramClient", side_effect=[user, admin, newuser]),
            patch.object(app, "check_owner", new=AsyncMock()),
            patch.object(app, "database", return_value=db),
            patch.object(app, "run", new=parked),
            patch.object(app, "GUI", False),
            patch.object(app.sys.stdin, "isatty", return_value=False),
            patch.object(app, "connect_qr", new=AsyncMock(return_value=True)) as qr,
        ):
            await app.main()
            qr.assert_awaited_once()

    def register(self, func):
        self.handler = func
        return func
