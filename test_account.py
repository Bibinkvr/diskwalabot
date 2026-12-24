import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from telethon.errors import SessionPasswordNeededError

from account import connect_qr


class AccountTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = AsyncMock()
        self.dashboard = AsyncMock()
        self.challenge = NS(url="test-only", wait=AsyncMock())
        self.user.qr_login.return_value = self.challenge
        self.user.get_me.return_value = NS(id=10, bot=False)
        self.delete = self.dashboard.send_file.return_value.delete

    async def test_connected(self):
        self.assertTrue(await connect_qr(self.user, self.dashboard, 10))
        self.assertEqual(self.dashboard.send_file.await_args.args[0], 10)
        self.delete.assert_awaited_once()

    async def test_expiry(self):
        self.challenge.wait.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            await connect_qr(self.user, self.dashboard, 10)
        self.delete.assert_awaited_once()

    async def test_wrong_owner(self):
        with self.assertRaises(PermissionError):
            await connect_qr(self.user, self.dashboard, 20)
        self.user.log_out.assert_awaited_once()

    async def test_headless_password(self):
        self.challenge.wait.side_effect = SessionPasswordNeededError(None)
        self.assertFalse(await connect_qr(self.user, self.dashboard, 10))
        self.user.sign_in.assert_not_awaited()
        self.delete.assert_awaited_once()

    async def test_local_password(self):
        self.challenge.wait.side_effect = SessionPasswordNeededError(None)
        self.assertTrue(
            await connect_qr(
                self.user, self.dashboard, 10, AsyncMock(return_value="dummy")
            )
        )
        self.user.sign_in.assert_awaited_once_with(password="dummy")
        self.assertNotIn("dummy", str(self.dashboard.mock_calls))
