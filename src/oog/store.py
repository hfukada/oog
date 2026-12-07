"""Which agent session and owner belong to each Discord thread/DM."""

import sqlite3

from .config import config


class Store:
    def __init__(self) -> None:
        config.state_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(config.state_dir / "oog.db")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS conversations ("
            " channel_id INTEGER PRIMARY KEY,"  # thread id, or DM channel id
            " owner_id INTEGER NOT NULL,"       # the only user oog answers here
            " session_id TEXT)"
        )
        self.db.commit()

    def get(self, channel_id: int) -> tuple[int, str | None] | None:
        row = self.db.execute(
            "SELECT owner_id, session_id FROM conversations WHERE channel_id = ?", (channel_id,)
        ).fetchone()
        return (row[0], row[1]) if row else None

    def claim(self, channel_id: int, owner_id: int) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO conversations (channel_id, owner_id) VALUES (?, ?)",
            (channel_id, owner_id),
        )
        self.db.commit()

    def set_session(self, channel_id: int, session_id: str) -> None:
        self.db.execute(
            "UPDATE conversations SET session_id = ? WHERE channel_id = ?", (session_id, channel_id)
        )
        self.db.commit()

    def reset(self, channel_id: int) -> None:
        self.db.execute("UPDATE conversations SET session_id = NULL WHERE channel_id = ?", (channel_id,))
        self.db.commit()
