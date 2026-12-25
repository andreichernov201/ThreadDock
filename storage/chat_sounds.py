"""Private, explicitly saved sound clips. No archive dependency or local audio files."""

import re
import time
from dataclasses import dataclass

_MAX_PER_OWNER = 50
_MAX_TOTAL = 2_000
_CLIP_ID = re.compile(r"[a-f0-9]{20}\Z")
_TABLE = "chat_tool_sounds"
_SOUND_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_tool_sounds (
 bot_id INTEGER NOT NULL CHECK(bot_id>0), owner_id INTEGER NOT NULL CHECK(owner_id>0),
 clip_id TEXT NOT NULL CHECK(length(clip_id)=20), title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 64),
 file_id TEXT NOT NULL CHECK(length(file_id) BETWEEN 1 AND 512), created_at INTEGER NOT NULL,
 PRIMARY KEY(bot_id,owner_id,clip_id)
)
"""


@dataclass(frozen=True, slots=True, repr=False)
class Sound:
    id: str
    title: str
    file_id: str


def valid_sound_identifier(value: str) -> bool:
    return bool(_CLIP_ID.fullmatch(value))


class SoundLibrary:
    def __init__(self, connection, bot_id: int):
        if type(bot_id) is not int or bot_id <= 0:
            raise ValueError("Invalid sound library identity")
        self.db = connection
        self.bot_id = bot_id

    def _exists(self) -> bool:
        return (
            self.db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (_TABLE,)).fetchone()
            is not None
        )

    def has_space(self, owner_id: int) -> bool:
        if not self._exists():
            return True
        own, total = self.db.execute(
            """SELECT count(*) FILTER (WHERE bot_id=? AND owner_id=?),count(*) FROM chat_tool_sounds""",
            (self.bot_id, owner_id),
        ).fetchone()
        return own < _MAX_PER_OWNER and total < _MAX_TOTAL

    def save(self, owner_id: int, sound: Sound) -> bool:
        if (
            type(owner_id) is not int
            or owner_id <= 0
            or not valid_sound_identifier(sound.id)
            or not 1 <= len(sound.title.strip()) <= 64
            or "\0" in sound.title
            or not 1 <= len(sound.file_id) <= 512
            or not sound.file_id.isascii()
            or not sound.file_id.isprintable()
        ):
            raise ValueError("Invalid sound metadata")
        with self.db:
            self.db.execute(_SOUND_SCHEMA)
            cursor = self.db.execute(
                """INSERT OR IGNORE INTO chat_tool_sounds (bot_id,owner_id,clip_id,title,file_id,created_at)
                SELECT ?,?,?,?,?,?
                WHERE (SELECT count(*) FROM chat_tool_sounds WHERE bot_id=? AND owner_id=?)<?
                  AND (SELECT count(*) FROM chat_tool_sounds)<?""",
                (
                    self.bot_id,
                    owner_id,
                    sound.id,
                    sound.title,
                    sound.file_id,
                    time.time_ns(),
                    self.bot_id,
                    owner_id,
                    _MAX_PER_OWNER,
                    _MAX_TOTAL,
                ),
            )
            return cursor.rowcount == 1

    def search(self, owner_id: int, query: str = "") -> tuple[Sound, ...]:
        if not self._exists():
            return ()
        words = query.casefold().split()[:16]
        rows = self.db.execute(
            """SELECT clip_id,title,file_id FROM chat_tool_sounds
               WHERE bot_id=? AND owner_id=? ORDER BY created_at DESC,clip_id LIMIT ?""",
            (self.bot_id, owner_id, _MAX_PER_OWNER),
        )
        return tuple(Sound(*row) for row in rows if all(word in row[1].casefold() for word in words))

    def delete(self, owner_id: int, clip_id: str) -> bool:
        if not valid_sound_identifier(clip_id) or not self._exists():
            return False
        with self.db:
            return (
                self.db.execute(
                    "DELETE FROM chat_tool_sounds WHERE bot_id=? AND owner_id=? AND clip_id=?",
                    (self.bot_id, owner_id, clip_id),
                ).rowcount
                == 1
            )
