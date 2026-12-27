"""Boundary between command routing and the individual tools."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiogram.types import Message

    from core.models import Destination


@dataclass(frozen=True, slots=True)
class Command:
    name: str
    arguments: str


@dataclass(frozen=True, slots=True)
class ChatScope:
    owner_id: int
    chat_id: int
    connection_id: str = ""


@dataclass(frozen=True, slots=True)
class ChatToolRequest:
    name: str
    arguments: str
    message: "Message"
    source: "Message | None"
    destination: "Destination"
    can_send: Callable[[], bool]


class ChatToolError(Exception):
    """Report a known user-facing error without exposing service details."""

    def __init__(self, key: str, **values):
        super().__init__(key)
        self.key = key
        self.params = values
