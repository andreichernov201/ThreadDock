"""Small cancelable command queue, using the same round-robin policy as inline."""

import asyncio
from collections.abc import Awaitable, Callable
from itertools import count

from services.chat_tools.models import ChatScope
from services.reply_queue import ReplyQueue


class ToolJobs:
    def __init__(self, capacity: int, owner_capacity: int) -> None:
        self.capacity = min(capacity, 32)
        self.owner_capacity = min(owner_capacity, 4)
        self._reply_queue = ReplyQueue()
        self._sequence = count()
        self._tasks: dict[str, asyncio.Task] = {}
        self._routes: dict[str, tuple[ChatScope, asyncio.Future | None]] = {}
        self._closed = False

    def _live(self):
        for key, (scope, turn) in self._routes.items():
            task = self._tasks.get(key)
            if task and not task.done() and not task.cancelling():
                yield scope, turn, task

    def counts(self, scope: ChatScope) -> tuple[int, int]:
        turns = [turn for route, turn, _ in self._live() if route == scope and turn is not None]
        active = sum(turn.done() for turn in turns)
        return len(turns) - active, active

    def stop(self, scope: ChatScope) -> int:
        return sum(task.cancel() for route, _, task in self._live() if route == scope)

    def has_room(self, owner_id: int, *, fair: bool) -> bool:
        # Count cancelling jobs until their cleanup completes.
        live = [self._routes[key][0] for key, task in self._tasks.items() if not task.done()]
        return (
            not self._closed
            and len(live) < self.capacity + (0 if fair else 8)
            and sum(route.owner_id == owner_id for route in live) < self.owner_capacity + (0 if fair else 2)
        )

    def submit(
        self,
        scope: ChatScope,
        action: Callable[[], Awaitable[None]],
        *,
        fair: bool,
        timeout: float,
        expired: Callable[[], Awaitable[None]],
    ) -> bool:
        if not self.has_room(scope.owner_id, fair=fair):
            return False
        key = str(next(self._sequence))
        turn = self._reply_queue.reserve(scope.owner_id) if fair else None

        async def run():
            if turn is not None:
                try:
                    async with asyncio.timeout(timeout):
                        await turn
                except TimeoutError:
                    await expired()
                    return
            await action()

        task = asyncio.create_task(run(), name="chat-tool")
        self._routes[key] = (scope, turn)
        if turn is not None:
            self._reply_queue.track(self._tasks, key, turn, task)
        else:
            self._tasks[key] = task

        def finished(_):
            del self._routes[key]
            if turn is None:
                del self._tasks[key]

        task.add_done_callback(finished)
        return True

    async def close(self) -> None:
        self._closed = True
        snapshot = list(self._tasks.values())
        for task in snapshot:
            task.cancel()
        await asyncio.gather(*snapshot, return_exceptions=True)
