"""Process-local conversation state and receipts. No message bodies or file IDs."""

from collections import OrderedDict
from dataclasses import dataclass

from services.chat_tools.models import ChatScope

MAX_CONVERSATIONS = 1024
MAX_RECEIPTS = 4096
MAX_MESSAGE_AGE = 120
UNDO_WINDOW = 600
STATE_IDLE = 2400


@dataclass(frozen=True, slots=True)
class Modes:
    echo: bool = False
    muted_until: float = 0


@dataclass(frozen=True, slots=True)
class Undo:
    changed_at: float
    modes: Modes | None = None
    message_ids: tuple[int, ...] = ()


@dataclass(slots=True)
class Conversation:
    modes: Modes = Modes()
    undo: Undo | None = None
    last_seen: float = 0
    spam_after: float = 0
    echo_after: float = 0
    generation: int = 0
    echo_generation: int = 0

    def timed_mute(self, now: float) -> bool:
        return self.modes.muted_until > now

    def active(self, now: float) -> bool:
        return self.modes.echo or self.timed_mute(now) or self.last_seen + STATE_IDLE > now

    def change(self, value: Modes, now: float) -> None:
        if value != self.modes:
            self.undo = Undo(now, modes=self.modes)
            self.set_modes(value)

    def set_modes(self, value: Modes) -> None:
        if value.echo != self.modes.echo:
            self.echo_generation += 1
        self.modes = value

    def remember(self, message_ids: tuple[int, ...], now: float) -> None:
        if 1 <= len(message_ids) <= 100 and all(type(value) is int and value > 0 for value in message_ids):
            self.undo = Undo(now, message_ids=tuple(dict.fromkeys(message_ids)))

    def take_undo(self, now: float) -> Undo | None:
        previous, self.undo = self.undo, None
        return previous if previous is not None and previous.changed_at + UNDO_WINDOW >= now else None


class ChatToolState:
    def __init__(self, boot_second: int):
        self.boot_second = boot_second
        self.conversations: dict[ChatScope, Conversation] = {}
        self.receipts: OrderedDict[tuple[ChatScope, int], float] = OrderedDict()

    def find(self, scope: ChatScope) -> Conversation | None:
        return self.conversations.get(scope)

    def open(self, scope: ChatScope, now: float) -> Conversation | None:
        if scope in self.conversations:
            state = self.conversations[scope]
        else:
            if len(self.conversations) >= MAX_CONVERSATIONS:
                self.conversations = {key: value for key, value in self.conversations.items() if value.active(now)}
            if len(self.conversations) >= MAX_CONVERSATIONS:
                return None
            state = self.conversations[scope] = Conversation()
        state.last_seen = now
        return state

    def claim(self, scope: ChatScope, message_id: int, sent_at: float, wall: float, now: float) -> bool:
        # A restarted consumer never replays old commands, including updates whose
        # outgoing Telegram request did not return a result before shutdown.
        if message_id <= 0 or sent_at <= self.boot_second or not -5 <= wall - sent_at <= MAX_MESSAGE_AGE:
            return False
        while self.receipts and next(iter(self.receipts.values())) <= now:
            self.receipts.popitem(last=False)
        key = (scope, message_id)
        if key in self.receipts or len(self.receipts) >= MAX_RECEIPTS:
            return False
        self.receipts[key] = now + MAX_MESSAGE_AGE + 5
        return True
