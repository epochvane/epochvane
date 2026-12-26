import re
import unicodedata

STOP_REPLY = "Stopping the run, as you asked."

_PATTERN = re.compile(
    r"(?:please |ok |okay )?(?:stop|cancel|abort)"
    r"(?: (?:it|this|now|working|the run|this run))*"
    r"(?: please)?"
)


def is_stop_request(text: str) -> bool:
    stripped = "".join(
        " " if ch.isspace() or unicodedata.category(ch).startswith("P") else ch
        for ch in text.lower()
    )
    normalized = " ".join(stripped.split())
    return _PATTERN.fullmatch(normalized) is not None
