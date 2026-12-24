"""One relay per directory, optional encrypted Telethon session storage."""

import sqlite3
from pathlib import Path

from telethon.sessions import StringSession


def acquire(path):
    guard = sqlite3.connect(path, timeout=0)
    try:
        guard.execute("BEGIN EXCLUSIVE")
    except sqlite3.OperationalError:
        guard.close()
        raise RuntimeError("Another Relay process is using this data folder") from None
    return guard


class SessionStore:
    def __init__(self, folder, key):
        self.folder = Path(folder)
        self.path = self.folder / "account.enc"
        self.cipher = None
        if key:
            from cryptography.fernet import Fernet

            self.cipher = Fernet(key.encode())
            if (self.folder / "account.session").exists():
                raise RuntimeError(
                    "Move the existing account.session to a private backup before enabling encrypted login"
                )
        elif self.path.exists():
            raise RuntimeError(
                "SESSION_KEY required for the existing encrypted session"
            )

    def open(self):
        if not self.cipher:
            return str(self.folder / "account")
        data = (
            self.cipher.decrypt(self.path.read_bytes()).decode()
            if self.path.exists()
            else None
        )
        return StringSession(data)

    def save(self, user):
        if self.cipher:
            encoded = StringSession.save(user.session)
            if not encoded:
                raise RuntimeError("No authorized session")
            tmp = self.path.with_suffix(".tmp")
            tmp.write_bytes(self.cipher.encrypt(encoded.encode()))
            tmp.replace(self.path)

    def clear(self):
        if self.cipher:
            self.path.unlink(missing_ok=True)
