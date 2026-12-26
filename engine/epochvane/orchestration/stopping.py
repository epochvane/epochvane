import re

STOP_REPLY = "Stopping the run, as you asked."

_PATTERN = re.compile(
    r"(?:please |ok |okay )?(?:stop|cancel|abort)"
    r"(?: (?:it|this|now|working|the run|this run))*"
    r"(?: please)?"
)


def is_stop_request(text: str) -> bool:
    normalized = " ".join(re.sub(r"[^a-z]", " ", text.lower()).split())
    return _PATTERN.fullmatch(normalized) is not None
