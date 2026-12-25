import os
import unittest
from datetime import UTC, datetime
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telethon import types

from core import accepted, choose, database, ingest, kind, links, next_time
from worker import convert, tick

os.environ.update(API_ID="123", OWNER_ID="1", API_HASH="test")
from app import command
from dashboard import counts

TB = "https://1024terabox.com/s/abc"
DW = "https://diskwala.com/f/123"
OUT = "https://diskwala.com/f/456"


def msg(i, text=DW, album=None, reply=None):
    return NS(
        raw_text=text,
        id=i,
        out=False,
        entities=[],
        buttons=[],
        media=None,
        noforwards=False,
        reply_to_msg_id=reply,
        grouped_id=album,
        date=datetime.fromtimestamp(1, UTC),
    )


class Relay(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.publisher = AsyncMock()
        self.publisher.prepare.side_effect = lambda user, media: media
        self.db = database(":memory:")
        self.db.executemany(
            "INSERT INTO routes(src,dst) VALUES(?,?)", [(-1, -5), (-2, -6), (-1, -7)]
        )
        self.client = AsyncMock()
        self.client.get_messages.return_value = [msg(1)]
        self.addCleanup(self.db.close)

    def test_hidden_links(self):
        m = msg(1, "Visit https://example.com")
        m.entities = [NS(url=DW)]
        m.buttons = [[NS(url=TB)]]
        self.assertEqual(links([m]), {DW: "dw", TB: "tb"})

    def test_filters(self):
        for url in (
            "https://diskwala.com.evil.com/f/x",
            "https://diskwala.com@bad.test/f/a",
            "https://diskwala.com/botinfo",
        ):
            self.assertIsNone(kind(url))
        ingest(self.db, 1, [msg(1, "join my channel")], 100)
        self.assertIsNone(choose(self.db, 100))

    def test_correlation(self):
        for m in (
            msg(1, OUT, reply=6),
            msg(1, OUT),
            msg(1, DW, reply=5),
            msg(1, OUT + " " + DW, reply=5),
        ):
            self.assertIsNone(accepted(m, 5, DW))

    async def test_converter(self):
        self.client.get_entity.return_value = NS(bot=True)
        self.client.send_message.return_value = NS(id=7)
        self.client.get_messages.side_effect = [
            [msg(8, "pending", reply=7)],
            [msg(8, OUT, reply=7)],
        ]
        with patch("worker.asyncio.sleep", new=AsyncMock()):
            self.assertEqual((await convert(self.client, "tb", TB))[0], OUT)
        self.client.get_entity.assert_awaited_once_with("TB2DW_2_LinkConverterBot")

    def test_album_boundary(self):
        batch = [msg(1, DW, 42), msg(2, "", 42)]
        ingest(self.db, 1, batch, 100, True)
        self.assertIsNone(choose(self.db, 100))
        ingest(self.db, 1, batch, 100)
        ingest(self.db, 1, batch, 100)
        self.assertEqual(choose(self.db, 100)["ids"], "1,2")
        self.assertEqual(self.db.execute("select count(*) from jobs").fetchone()[0], 1)

    @patch("worker.convert", return_value=(OUT, msg(3, OUT)))
    async def test_album_publish(self, mock):
        batch = [msg(1, TB, 42), msg(2, "", 42)]
        for m in batch:
            m.media = types.MessageMediaPhoto()
        ingest(self.db, 1, batch, 100)
        self.client.get_messages.return_value = batch
        await tick(self.client, self.db, self.publisher)
        self.publisher.send_file.assert_awaited_once_with(
            -5, [m.media for m in batch], caption=OUT, parse_mode=None
        )

    @patch("worker.convert", return_value=(OUT, msg(3, OUT)))
    async def test_round_robin_and_routes(self, mock):
        for rid in (1, 3, 2):
            ingest(self.db, rid, [msg(1)], 100)
        await command(self.client, self.db, "/header 1 Hello")
        await command(self.client, self.db, "/footer 1 Bye")
        for _ in range(4):
            await tick(self.client, self.db, self.publisher)
        calls = self.publisher.send_message.await_args_list
        self.assertEqual(
            [c.args for c in calls],
            [(-5, "Hello\n\n" + OUT + "\n\nBye"), (-6, OUT), (-7, OUT)],
        )

    @patch("worker.convert", side_effect=TimeoutError)
    async def test_fail_closed(self, mock):
        ingest(self.db, 1, [msg(1)], 100)
        await tick(self.client, self.db, self.publisher)
        self.client.send_message.assert_not_awaited()
        self.assertIn("retrying", counts(self.db))
        await command(self.client, self.db, "/retry 1")
        self.assertIsNotNone(choose(self.db, 100))

    def test_schedule(self):
        self.assertEqual(next_time("05:31,18:00", 0, "Asia/Kolkata"), 60)
        self.assertEqual(next_time("05:31", 60, "Asia/Kolkata"), 86460)
        self.assertEqual(next_time("120", 10, "UTC"), 130)

    def test_crash_recovery(self):
        with TemporaryDirectory() as td:
            db = database(td + "/queue")
            db.execute("INSERT INTO jobs(route,state) VALUES(1,'sending')")
            db.commit()
            db.close()
            db = database(td + "/queue")
            self.assertEqual(
                db.execute("SELECT state FROM jobs").fetchone()[0], "review"
            )
            db.close()

    async def test_pause(self):
        ingest(self.db, 1, [msg(1)], 100)
        await command(self.client, self.db, "/pause 1")
        self.assertIsNone(choose(self.db, 100))

    async def test_forward(self):
        self.client.get_entity.return_value = NS(bot=True)
        self.client.forward_messages.return_value = NS(id=91)
        self.client.get_messages.return_value = [msg(92, OUT, reply=91)]
        original = msg(2)
        with patch("worker.asyncio.sleep", new=AsyncMock()):
            self.assertEqual((await convert(self.client, "dw", DW, original))[0], OUT)
        self.client.forward_messages.assert_awaited_once_with(
            self.client.get_entity.return_value, original
        )
        self.client.get_entity.assert_awaited_once_with("DW2DW_LinkConverterBot")

    @patch("worker.convert", side_effect=[(OUT, msg(3, OUT)), TimeoutError()])
    async def test_mixed_incomplete(self, mock):
        batch = [msg(1, DW + " " + TB)]
        ingest(self.db, 1, batch, 100)
        self.client.get_messages.return_value = batch
        await tick(self.client, self.db, self.publisher)
        self.assertEqual([c.args[1] for c in mock.await_args_list], ["dw", "tb"])
        self.client.send_message.assert_not_awaited()

    async def test_mixed_routing(self):
        batch = [msg(1, DW + " " + TB)]
        ingest(self.db, 1, batch, 100)
        second = "https://diskwala.com/f/789"
        dw, tb = NS(bot=True, id=1), NS(bot=True, id=2)
        self.client.get_entity.side_effect = [dw, tb]
        self.client.send_message.side_effect = [NS(id=11), NS(id=12), NS(id=13)]
        self.client.get_messages.side_effect = [
            batch,
            [msg(20, OUT, reply=11)],
            [msg(21, second, reply=12)],
        ]
        with patch("worker.asyncio.sleep", new=AsyncMock()):
            await tick(self.client, self.db, self.publisher)
        self.assertEqual(
            [c.args[0] for c in self.client.get_entity.await_args_list],
            ["DW2DW_LinkConverterBot", "TB2DW_2_LinkConverterBot"],
        )
        self.assertEqual(
            [c.args for c in self.client.send_message.await_args_list],
            [(dw, DW), (tb, TB)],
        )

        self.publisher.send_message.assert_awaited_once_with(
            -5, OUT + "\n" + second, parse_mode=None, link_preview=False
        )

    async def test_terasharefile_photo_reply(self):
        title = "🎬 : 16240\nപുതിയ വീഡിയോ"
        source = msg(
            1,
            title
            + "\nA : https://terasharefile.com/s/example\nBackup :\nhttps://t.me/+test",
        )
        source.media = types.MessageMediaPhoto()
        ingest(self.db, 1, [source], 100)
        url = "https://www.diskwala.com/app/example"
        expected = title + "\nA : " + url
        reply = msg(47, expected + "\n\nBackup :\nhttps://t.me/+test\nNew ad", reply=42)
        reply.media = types.MessageMediaPhoto()
        bot = NS(bot=True)
        self.client.get_entity.return_value = bot
        self.client.forward_messages.return_value = NS(id=42)
        self.client.get_messages.side_effect = [
            [source],
            [msg(46, OUT, reply=41), reply],
        ]
        with patch("worker.asyncio.sleep", new=AsyncMock()):
            await tick(self.client, self.db, self.publisher)
        self.client.get_entity.assert_awaited_once_with("TB2DW_2_LinkConverterBot")
        self.client.forward_messages.assert_awaited_once_with(bot, source)
        self.publisher.send_file.assert_awaited_once_with(
            -5, reply.media, caption=expected, parse_mode=None
        )
        self.assertIs(self.publisher.send_file.await_args.args[1], reply.media)

    async def test_disk_photo_without_reply_header(self):
        original = "https://www.diskwala.com/app/old123"
        output = "https://www.diskwala.com/app/new456"
        intro = "🎬 Sample Film 2026\n🔊 FILIPINO TAGALOG"
        body = intro + "\n⚡ Fast Streaming via Filenext or Diskwala\nDiskwala\n📥"
        source = msg(
            1,
            body + original + "\nFilenext\nhttps://videonext.in/s/demo\nBackup: @test",
        )
        reply = msg(
            12,
            body
            + output
            + "\nFilenext\n🔔 Subscribe for More Updates! 👉 JOIN TELEGRAM\n🛡 Backup:",
        )
        source.media = types.MessageMediaPhoto(photo=types.PhotoEmpty(123))
        reply.media = types.MessageMediaPhoto(photo=types.PhotoEmpty(123))
        ingest(self.db, 1, [source], 100)
        self.client.get_entity.return_value = NS(bot=True)
        self.client.forward_messages.return_value = NS(id=10)
        self.client.get_messages.side_effect = [[source], [msg(11, OUT), reply]]
        with patch("worker.asyncio.sleep", new=AsyncMock()):
            await tick(self.client, self.db, self.publisher)
        self.client.get_entity.assert_awaited_once_with("DW2DW_LinkConverterBot")
        self.publisher.send_file.assert_awaited_once_with(
            -5, reply.media, caption=intro + "\nDiskwala\n📥" + output, parse_mode=None
        )

    def test_disk_fallback_isolation(self):
        from worker import NoVerifiedReply, select_reply

        def photo(i, url, key=1, title="Sample title", reply=None):
            m = msg(i, title + "\n" + url, reply=reply)
            m.media = types.MessageMediaPhoto(photo=types.PhotoEmpty(key))
            return m

        source = photo(1, DW)
        for other in (
            photo(4, OUT),
            photo(9, OUT, 2),
            photo(9, OUT, title="Other title"),
            photo(9, OUT, reply=2),
            photo(9, DW + "?tracking=1"),
        ):
            self.assertIsNone(select_reply([other], 5, "dw", DW, source))
        self.assertIsNone(select_reply([photo(9, OUT)], 5, "tb", TB, source))
        with self.assertRaises(NoVerifiedReply):
            select_reply([photo(8, OUT), photo(9, OUT + "2")], 5, "dw", DW, source)

    async def test_convert_reuses_existing_reply_without_resending(self):
        self.client.get_entity.return_value = NS(bot=True)
        self.client.get_messages.return_value = [msg(92, OUT, reply=91)]
        original = msg(2)
        result, _ = await convert(self.client, "dw", DW, original, request_id=91)
        self.assertEqual(result, OUT)
        self.client.forward_messages.assert_not_awaited()
        self.client.send_message.assert_not_awaited()

    async def test_convert_saves_sent_id(self):
        self.client.get_entity.return_value = NS(bot=True)
        self.client.forward_messages.return_value = NS(id=55)
        self.client.get_messages.return_value = [msg(56, OUT, reply=55)]
        seen = []
        with patch("worker.asyncio.sleep", new=AsyncMock()):
            result, _ = await convert(
                self.client, "dw", DW, msg(2), on_sent=seen.append
            )
        self.assertEqual(result, OUT)
        self.assertEqual(seen, [55])

    async def test_convert_waits_for_existing_request_instead_of_resending(self):
        self.client.get_entity.return_value = NS(bot=True)
        self.client.get_messages.side_effect = [
            [],
            [msg(92, "still converting", reply=91)],
            [msg(92, OUT, reply=91)],
        ]
        with patch("worker.asyncio.sleep", new=AsyncMock()):
            result, _ = await convert(self.client, "tb", TB, request_id=91)
        self.assertEqual(result, OUT)
        self.client.forward_messages.assert_not_awaited()
        self.client.send_message.assert_not_awaited()
