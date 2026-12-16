"""Bounded, process-local rotation for the single application event loop."""

from collections.abc import Iterable, Mapping
from itertools import islice


class RequesterRotation:
    def __init__(self) -> None:
        self._waiting: dict[int, None] = {}
        self._last: int | None = None
        self._deferred: int | None = None

    def choose(self, eligible: Iterable[int], *, active_cost: Mapping[int, int] | None = None) -> int:
        """Use a bounded cost hint; an overtaken head always gets the next turn."""
        users = dict.fromkeys(eligible)
        self._waiting = {user: None for user in self._waiting if user in users}
        for user in users:
            if user != self._last:
                self._waiting[user] = None
        if self._last in users:
            self._waiting[self._last] = None
        head = next(iter(self._waiting))
        winner = head
        if active_cost and head != self._deferred and active_cost.get(head, 0):
            winner = min(islice(self._waiting, 4), key=lambda user: active_cost.get(user, 0))
        self._deferred = head if winner != head else None
        self._last = winner
        del self._waiting[self._last]
        return self._last
