"""Canonical wire IDs for MAX's standard emoji reactions."""


def emoji_key(value: str | None) -> str:
    return (value or "").replace("\ufe0e", "").replace("\ufe0f", "")


# Presentation selectors are meaningful in MAX IDs: heart needs FE0F, thumb
# does not. Do not blanket-strip selectors from every emoji or alter skin tones.
_STANDARD_IDS = {emoji_key(value): value for value in (
    "👍", "❤️", "🤣", "🔥", "😭", "💯", "💩", "😡",
)}


def max_reaction_id(value: str) -> str:
    return _STANDARD_IDS.get(emoji_key(value), value)


def codepoints(value: str) -> str:
    return " ".join(f"U+{ord(char):04X}" for char in value)
