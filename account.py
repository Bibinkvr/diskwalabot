"""Private account approval using Telegram's temporary device QR."""

import asyncio
from contextlib import suppress
from io import BytesIO

import qrcode
from telethon.errors import AuthRestartError, RPCError, SessionPasswordNeededError


async def check_owner(client, owner, *, fresh=False):
    account = await client.get_me()
    if not account or account.bot or account.id != owner:
        if fresh and account:
            await client.log_out()
        raise PermissionError("Telegram account must match OWNER_ID")


async def connect_qr(client, dashboard, owner, password_prompt=None):
    for attempt in range(2):
        try:
            challenge = await client.qr_login()
            break
        except AuthRestartError:
            if attempt == 1:
                raise
            await asyncio.sleep(1)
    picture = BytesIO()
    picture.name = "device.png"
    qrcode.make(challenge.url).save(picture, format="PNG")
    picture.seek(0)
    waiter = asyncio.create_task(challenge.wait())
    message = None
    needs_password = False
    try:
        await asyncio.sleep(0)
        message = await dashboard.send_file(
            owner,
            picture,
            silent=True,
            caption=(
                "Approve access to your Telegram account on your Relay host only. "
                "Scan from Telegram → Settings → Devices → Link Desktop Device. "
                "Never share this QR. Ignore it if you did not start login."
            ),
        )
        try:
            await waiter
        except SessionPasswordNeededError:
            needs_password = True
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        picture.close()
        if message is not None:
            with suppress(RPCError, OSError):
                await message.delete()
    if needs_password:
        if password_prompt is None:
            return False
        await dashboard.send_message(
            owner,
            "Enter your two-step password on the Relay host only. Never send it here.",
        )
        await client.sign_in(password=await password_prompt())
    await check_owner(client, owner, fresh=True)
    return True
