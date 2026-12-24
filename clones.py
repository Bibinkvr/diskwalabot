"""Owner-managed child processes. Each profile has a separate working directory."""

import asyncio
import os
import re
import sys
from pathlib import Path

from dotenv import dotenv_values
from telethon import Button


class Clones:
    def __init__(self, root=Path("data/clones")):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.children = {}

    def profiles(self):
        return sorted(
            p.name
            for p in self.root.iterdir()
            if re.fullmatch("[a-zA-Z0-9_-]{1,32}", p.name)
            and not p.is_symlink()
            and (p / ".env").is_file()
        )

    def create(self, name):
        if not re.fullmatch("[a-zA-Z0-9_-]{1,32}", name) or len(self.profiles()) >= 25:
            raise ValueError()
        directory = self.root / name
        directory.mkdir(mode=0o700)
        with (directory / ".env").open("x") as f:
            f.write("BOT_TOKEN=\nOWNER_ID=\nAPI_ID=\nAPI_HASH=\n")
        (directory / ".env").chmod(0o600)

    async def archive(self, name):
        if name not in self.profiles():
            raise ValueError()
        await self.stop(name)
        path = self.root / name
        (path / ".enabled").unlink(missing_ok=True)
        (path / ".env").rename(path / ".env.disabled")

    def buttons(self):
        rows = []
        for name in self.profiles()[:25]:
            running = name in self.children and self.children[name].returncode is None
            rows.append(
                [
                    Button.inline(
                        ("Stop " if running else "Start ") + name,
                        ("halt " if running else "launch ") + name,
                    ),
                    Button.inline("Remove", "archive " + name),
                ]
            )
        rows.append(
            [
                Button.inline("＋ Create profile", "profile"),
                Button.inline("Refresh", "clones"),
            ]
        )
        return rows

    async def launch(self, name):
        if name not in self.profiles():
            raise ValueError()
        if name in self.children and self.children[name].returncode is None:
            return
        path = self.root / name
        settings = dotenv_values(path / ".env", interpolate=False)
        if not all(
            settings.get(x) for x in ("OWNER_ID", "API_ID", "API_HASH", "BOT_TOKEN")
        ):
            raise ValueError()
        token = settings["BOT_TOKEN"]
        if token == os.getenv("BOT_TOKEN") or any(
            n != name
            and dotenv_values(self.root / n / ".env", interpolate=False).get(
                "BOT_TOKEN"
            )
            == token
            for n in self.profiles()
        ):
            raise ValueError()
        env = {
            k: v
            for k, v in os.environ.items()
            if k
            in (
                "PATH",
                "HOME",
                "LANG",
                "SYSTEMROOT",
                "USERPROFILE",
                "TEMP",
                "TMP",
                "VIRTUAL_ENV",
            )
        }
        env["RELAY_CHILD"] = "1"
        self.children[name] = await asyncio.create_subprocess_exec(
            sys.executable,
            str(Path(__file__).with_name("app.py").resolve()),
            cwd=path,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
        )
        (path / ".enabled").touch()

    async def stop(self, name, disable=True):
        if name not in self.children:
            return
        proc = self.children.pop(name)
        if disable:
            (self.root / name / ".enabled").unlink(missing_ok=True)
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except TimeoutError:
                proc.kill()
                await proc.wait()

    async def restore(self):
        for name in self.profiles():
            if (self.root / name / ".enabled").exists():
                try:
                    await self.launch(name)
                except (OSError, ValueError):
                    print("Invalid clone profile", name)

    async def close(self):
        for name in list(self.children):
            await self.stop(name, False)
