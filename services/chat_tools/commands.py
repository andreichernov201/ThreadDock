"""Parse command syntax and render small tools without Telegram dependencies."""

import re
from secrets import randbelow

from services.chat_tools.models import ChatToolError, Command

NAMES = frozenset({"help", "echo", "mute", "unmute", "spam", "stop", "status", "undo", "random", "ascii"})
NAME = re.compile(r"[a-z][a-z0-9_]{0,15}", re.ASCII | re.IGNORECASE)
DURATION = re.compile(r"([1-9][0-9]{0,4})([smh])")
INTEGER = re.compile(r"[+-]?[0-9]{1,18}")
PREFIXES = frozenset({".", "!", "~", ";"})
MAX_MUTE_SECONDS = 24 * 60 * 60
MAX_ART_LENGTH = 4096

# Five 3-bit rows per character. Small enough to fit a Telegram message
# without depending on installed fonts or loading a renderer.
GLYPHS = {
    "A": "25755",
    "B": "65656",
    "C": "34443",
    "D": "65556",
    "E": "74647",
    "F": "74644",
    "G": "34553",
    "H": "55755",
    "I": "72227",
    "J": "11152",
    "K": "55655",
    "L": "44447",
    "M": "57755",
    "N": "57775",
    "O": "25552",
    "P": "65644",
    "Q": "25573",
    "R": "65655",
    "S": "34216",
    "T": "72222",
    "U": "55557",
    "V": "55552",
    "W": "55577",
    "X": "55255",
    "Y": "55222",
    "Z": "71247",
    "0": "75757",
    "1": "26227",
    "2": "61247",
    "3": "61216",
    "4": "55711",
    "5": "74616",
    "6": "34653",
    "7": "71122",
    "8": "25252",
    "9": "35616",
    "!": "22202",
    "?": "61202",
    "-": "00700",
    ".": "00002",
    " ": "00000",
}
TRANSLITERATE = str.maketrans(
    dict(
        zip(
            "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯ",
            (
                "A",
                "B",
                "V",
                "G",
                "D",
                "E",
                "YO",
                "ZH",
                "Z",
                "I",
                "Y",
                "K",
                "L",
                "M",
                "N",
                "O",
                "P",
                "R",
                "S",
                "T",
                "U",
                "F",
                "KH",
                "TS",
                "CH",
                "SH",
                "SHCH",
                "",
                "Y",
                "",
                "E",
                "YU",
                "YA",
            ),
            strict=True,
        )
    )
)


def parse(text: str, prefix: str) -> Command | None:
    if not text.startswith(prefix):
        return None
    parts = text[len(prefix) :].split(maxsplit=1)
    if not parts or text[len(prefix) : len(prefix) + 1].isspace() or not NAME.fullmatch(parts[0]):
        return None
    return Command(parts[0].lower(), parts[1].strip() if len(parts) == 2 else "")


def mute_seconds(value: str) -> int:
    match = DURATION.fullmatch(value.lower())
    if match is None:
        raise ChatToolError("CHAT_TOOLS_MUTE_USAGE")
    amount, unit = match.groups()
    seconds = int(amount) * {"s": 1, "m": 60, "h": 3600}[unit]
    if seconds > MAX_MUTE_SECONDS:
        raise ChatToolError("CHAT_TOOLS_MUTE_USAGE")
    return seconds


def random_number(arguments: str) -> int:
    parts = arguments.split() if arguments else ["1", "100"]
    if len(parts) != 2 or any(not INTEGER.fullmatch(value) for value in parts):
        raise ChatToolError("CHAT_TOOLS_RANDOM_USAGE")
    low, high = map(int, parts)
    if low > high:
        raise ChatToolError("CHAT_TOOLS_RANDOM_USAGE")
    return low + randbelow(high - low + 1)


def ascii_art(arguments: str, reply: str = "") -> str:
    style, value = "block", arguments.strip()
    if value.startswith("--style"):
        parts = value.split(maxsplit=2)
        if len(parts) < 2 or parts[0] != "--style":
            raise ChatToolError("CHAT_TOOLS_ASCII_USAGE")
        style, value = parts[1].lower(), parts[2] if len(parts) == 3 else ""
    if style not in {"block", "dots"}:
        raise ChatToolError("CHAT_TOOLS_ASCII_USAGE")
    value = value or reply
    if len(value) > MAX_ART_LENGTH:
        raise ChatToolError("CHAT_TOOLS_ASCII_USAGE")
    value = " ".join(value.split()).upper().translate(TRANSLITERATE).strip()
    # The last visible glyph starts after four columns per preceding glyph.
    if not 1 <= len(value) <= MAX_ART_LENGTH // 4 + 1:
        raise ChatToolError("CHAT_TOOLS_ASCII_USAGE")
    mark = "#" if style == "block" else "*"
    glyphs = [GLYPHS.get(char, GLYPHS["?"]) for char in value]
    rows = [
        " ".join("".join(mark if int(glyph[row]) & bit else " " for bit in (4, 2, 1)) for glyph in glyphs).rstrip()
        for row in range(5)
    ]
    art = "\n".join(rows)
    if len(art) > MAX_ART_LENGTH:
        raise ChatToolError("CHAT_TOOLS_ASCII_USAGE")
    return art


def spam_arguments(arguments: str) -> tuple[int, str]:
    parts = arguments.split(maxsplit=1)
    if not parts or parts[0] not in {"2", "3", "4", "5"}:
        raise ChatToolError("CHAT_TOOLS_SPAM_USAGE")
    return int(parts[0]), parts[1] if len(parts) == 2 else ""
