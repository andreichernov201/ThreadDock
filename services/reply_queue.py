"""One in-memory reply slot shared by inline selections and guest queries."""

import asyncio

from core.fairness import RequesterRotation


class ReplyQueue:
    def __init__(self) -> None:
        self._rotation = RequesterRotation()
        self._waiting: dict[asyncio.Future[None], int] = {}
        self._active: asyncio.Future[None] | None = None

    def reserve(self, user_id: int) -> asyncio.Future[None]:
        turn = asyncio.get_running_loop().create_future()
        self._waiting[turn] = user_id
        self._advance()
        return turn

    def track(self, tasks: dict[str, asyncio.Task], key: str, turn: asyncio.Future[None], task: asyncio.Task) -> None:
        tasks[key] = task

        def release(_):
            # A task can be cancelled before entering its coroutine.
            del tasks[key]
            del self._waiting[turn]
            if self._active is turn:
                self._active = None
                self._advance()

        task.add_done_callback(release)

    def _advance(self) -> None:
        if self._active is not None:
            return
        heads = {}
        for turn, user_id in self._waiting.items():
            if not turn.done():
                heads.setdefault(user_id, turn)
        if heads:
            self._active = heads[self._rotation.choose(heads)]
            self._active.set_result(None)
