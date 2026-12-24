import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from telethon import types

from app import command
from controls import set_limits
from core import database, ingest
from delivery import BotAccessRequired, ProtectedSource, Publisher, channel
from test_backlog import Source
from test_relay import OUT, msg
from worker import scan, tick


def entity(i, post=None, protected=False):
    return types.Channel(
        id=i,
        title="Test",
        photo=types.ChatPhotoEmpty(),
        date=None,
        broadcast=True,
        creator=False,
        noforwards=protected,
        admin_rights=types.ChatAdminRights(post_messages=post)
        if post is not None
        else None,
    )


class Delivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = self.temp.name + "/relay.db"
        self.db = database(self.path)
        self.addCleanup(lambda: self.db.close())
        self.member = AsyncMock()
        self.bot = AsyncMock()
        self.member.get_entity.return_value = entity(10)
        self.bot.get_entity.return_value = entity(20, True)
        self.member.get_messages.return_value = [msg(1)]
        self.pub = Publisher(self.bot)

    async def route(self):
        await command(self.member, self.db, "/add @src @dst all", bot=self.bot)
        ingest(self.db, 1, [msg(1)], 100)

    async def test_bot_only(self):
        await self.route()
        self.member.get_entity.assert_awaited_once_with("@src")
        self.bot.get_entity.assert_awaited_once_with("@dst")
        with patch("worker.convert", return_value=(OUT, msg(2, OUT))):
            await tick(self.member, self.db, self.pub)
        self.bot.send_message.assert_awaited_once_with(
            -1000000000020, OUT, parse_mode=None, link_preview=False
        )
        self.member.send_message.assert_not_awaited()

    async def test_permission_loss(self):
        await self.route()
        self.bot.get_entity.return_value = entity(20, False)
        with self.assertRaises(BotAccessRequired):
            await channel(self.bot, "@dst", True)
        with patch("worker.convert") as convert:
            await tick(self.member, self.db, self.pub)
            convert.assert_not_awaited()
        self.member.send_message.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(
            tuple(self.db.execute("SELECT enabled,error FROM routes").fetchone()),
            (0, "BotAccessRequired"),
        )

    async def test_member_media_to_admin(self):
        await self.route()
        post = msg(1)
        post.media = types.MessageMediaPhoto(photo=types.PhotoEmpty(7))
        self.member.get_messages.return_value = [post]

        def download(item, file):
            file.write(b"photo test")

        self.member.download_media.side_effect = download
        self.bot.upload_file.return_value = "bot-upload"
        with patch("worker.convert", return_value=(OUT, msg(2, OUT))):
            await tick(self.member, self.db, self.pub)
        self.bot.send_file.assert_awaited_once_with(
            -1000000000020, "bot-upload", caption=OUT, parse_mode=None
        )
        self.member.send_file.assert_not_awaited()
        self.assertFalse(Path(self.bot.upload_file.await_args.args[0]).exists())

    async def test_protection(self):
        await self.route()
        protected = msg(2)
        protected.noforwards = True
        ingest(self.db, 1, [protected], 100)
        self.assertEqual(
            self.db.execute("SELECT state FROM jobs WHERE tag='m2'").fetchone()[0],
            "protected",
        )
        self.member.get_entity.return_value = entity(10, protected=True)
        with self.assertRaises(ProtectedSource):
            await channel(self.member, "@src")
        with patch("worker.convert") as convert:
            await tick(self.member, self.db, self.pub)
            convert.assert_not_awaited()
        self.member.download_media.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()

    async def test_2500_independent_daily_limits(self):
        client = Source(2500)
        pub = AsyncMock()
        with self.db:
            self.db.executemany(
                "INSERT INTO routes(src,dst,cursor,instant_f) VALUES(?,?,0,1)",
                [(-1, -3), (-2, -4)],
            )

        async def scan_all():
            for r in self.db.execute("SELECT * FROM routes").fetchall():
                await scan(client, self.db, r)

        await scan_all()
        now = time.time()
        with (
            patch("worker.convert", return_value=(OUT, msg(2, OUT))) as converter,
            patch("time.time", return_value=now) as clock,
        ):
            for _ in range(85):
                await tick(client, self.db, pub)
            self.assertEqual(converter.await_count, 80)
            self.assertEqual(
                [r[0] for r in self.db.execute("SELECT converted FROM routes")],
                [40, 40],
            )
            self.db.close()
            self.db = database(self.path)
            client.posts[2501] = msg(2501)
            for _ in range(26):
                await scan_all()
            self.assertEqual(
                self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 5002
            )
            await tick(client, self.db, pub)
            self.assertEqual(converter.await_count, 80)
            clock.return_value = now + 86400
            await tick(client, self.db, pub)
            self.assertEqual(
                self.db.execute("SELECT sum(converted) FROM routes").fetchone()[0], 1
            )
            self.assertEqual(converter.await_count, 81)
            self.assertEqual(pub.send_message.await_count, 81)

    async def test_same_source_different_route_limits(self):
        client = Source(10)
        pub = AsyncMock()
        with self.db:
            self.db.executemany(
                "INSERT INTO routes(src,dst,cursor,instant_f) VALUES(-1,?,0,1)",
                [(-3,), (-4,)],
            )
            set_limits(self.db, 1, 1, 0)
            set_limits(self.db, 2, 4, 0)
        for route in self.db.execute("SELECT * FROM routes").fetchall():
            await scan(client, self.db, route)
        with patch("worker.convert", return_value=(OUT, msg(2, OUT))):
            for _ in range(8):
                await tick(client, self.db, pub)
        targets = [c.args[0] for c in pub.send_message.await_args_list]
        self.assertEqual(targets.count(-3), 1)
        self.assertEqual(targets.count(-4), 4)

    async def test_old_global_limit_upgrade(self):
        with self.db:
            self.db.execute("PRAGMA user_version=0")
            self.db.executemany(
                "INSERT INTO routes(src,dst,cursor,climit,converted) VALUES(-1,?,1,?,?)",
                [(-3, 0, 30), (-4, 15, 10)],
            )
        self.db.close()
        self.db = database(self.path)
        self.assertEqual(
            [
                tuple(r)
                for r in self.db.execute(
                    "SELECT climit,converted FROM routes ORDER BY id"
                )
            ],
            [(40, 30), (15, 10)],
        )
        with self.db:
            set_limits(self.db, 2, 0, 0)
        self.db.close()
        self.db = database(self.path)
        self.assertEqual(
            self.db.execute("SELECT climit FROM routes WHERE id=2").fetchone()[0], 0
        )

    async def test_three_routes_history_and_live_both_converters(self):
        # Message IDs intentionally repeat across the three source channels.
        from types import SimpleNamespace

        mapping = {-101: -201, -102: -202, -103: -203}
        channels = {src: Source(0) for src in mapping}
        expected = []
        requests = {}
        with self.db:
            self.db.executemany(
                "INSERT INTO routes(src,dst,cursor,instant_f) VALUES(?,?,0,1)",
                mapping.items(),
            )

        for age, first in (("old", 1), ("live", 3)):
            for route in self.db.execute("SELECT * FROM routes").fetchall():
                src = route["src"]
                for i, (domain, bot) in enumerate(
                    [
                        ("terasharefile.com/s", "TB2DW_2_LinkConverterBot"),
                        ("www.diskwala.com/app", "DW2DW_LinkConverterBot"),
                    ],
                    first,
                ):
                    label = f"{abs(src)}-{age}-{i}"
                    url = f"https://{domain}/{label}"
                    output = f"https://www.diskwala.com/app/result-{label}"
                    channels[src].posts[i] = msg(i, url)
                    expected.append((mapping[src], output))
                    requests[url] = (bot, output)
                await scan(channels[src], self.db, route)

        self.assertEqual(
            [
                tuple(x)
                for x in self.db.execute(
                    "SELECT route,history,count(*) FROM jobs GROUP BY route,history ORDER BY route,history"
                )
            ],
            [(r, h, 2) for r in range(1, 4) for h in (0, 1)],
        )
        replies = {}

        def lookup(target):
            if target in channels:
                return entity(abs(target))
            return SimpleNamespace(bot=True, username=target)

        def forward(bot, post):
            name, output = requests[post.raw_text]
            self.assertEqual(bot.username, name)
            sent = 100 + len(replies)
            replies[sent] = output
            return msg(sent)

        async def read(target, **kw):
            if isinstance(target, int):
                return await channels[target].get_messages(target, **kw)
            sent = kw["min_id"]
            return [
                msg(sent + 2, OUT, reply=sent - 1),
                msg(sent + 1, replies[sent], reply=sent),
            ]

        self.member.get_entity.side_effect = lookup
        self.member.forward_messages.side_effect = forward
        self.member.get_messages.side_effect = read
        self.bot.get_entity.side_effect = lambda dst: entity(abs(dst), True)
        with (
            patch("worker.asyncio.sleep", new=AsyncMock()),
            patch.dict(
                "os.environ",
                {
                    "FORWARD_POST": "1",
                    "TB_BOTS": "TB2DW_2_LinkConverterBot",
                    "DW_BOTS": "DW2DW_LinkConverterBot",
                },
            ),
        ):
            for _ in range(13):
                await tick(self.member, self.db, self.pub)
        self.assertCountEqual(
            [c.args for c in self.bot.send_message.await_args_list], expected
        )
        self.assertEqual(self.member.forward_messages.await_count, 12)
        self.member.send_message.assert_not_awaited()
