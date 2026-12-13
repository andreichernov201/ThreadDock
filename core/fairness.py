"""Bounded, process-local rotation for the single application event loop."""

from collections.abc import Iterable


class RequesterRotation:
    def __init__(self) -> None:
        self._waiting: dict[int, None] = {}
        self._last: int | None = None

    def choose(self, eligible: Iterable[int]) -> int:
        """Keep waiting users ahead of newcomers and put the last turn at the tail."""
        users = dict.fromkeys(eligible)
        self._waiting = {user: None for user in self._waiting if user in users}
        for user in users:
            if user != self._last:
                self._waiting[user] = None
        if self._last in users:
            self._waiting[self._last] = None
        self._last = next(iter(self._waiting))
        del self._waiting[self._last]
        return self._last
