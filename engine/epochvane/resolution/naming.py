import re
import unicodedata

from epochvane.events.redaction import Redactor

_FILLERS = frozenset(
    {
        "can",
        "could",
        "would",
        "will",
        "you",
        "we",
        "i",
        "id",
        "please",
        "pls",
        "lets",
        "let",
        "us",
        "hey",
        "hi",
        "hello",
        "want",
        "need",
        "like",
        "to",
        "the",
        "a",
        "an",
    }
)


def branch_slug(objective: str) -> str:
    objective = Redactor().text(objective)
    line = next((candidate for candidate in objective.splitlines() if candidate.strip()), "")
    if not line:
        return ""
    line = re.sub(r"https?://\S+", "", line)
    line = line.replace("'", "").replace("\u2019", "")
    line = unicodedata.normalize("NFKD", line).encode("ascii", errors="ignore").decode().lower()
    words = [
        word for word in re.findall(r"[a-z0-9]+", line) if len(word) <= 20 and word != "redacted"
    ]
    while words and words[0] in _FILLERS:
        words.pop(0)
    words = words[:6]
    while words and len("-".join(words)) > 48:
        words.pop()
    return "-".join(words)
