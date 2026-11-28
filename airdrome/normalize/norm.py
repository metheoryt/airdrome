import re
import unicodedata


_whitespace_re = re.compile(r"\s+")


def playlist_key(name: str) -> str:
    """A playlist's identity: its name ignoring case and surrounding spaces (no accent folding)."""
    return name.strip().casefold()


DECORATION_PATTERNS = [
    # a year at the end of the track
    r"\[\d{4}\]$",
    # ep at the end of the album
    r"\s+\-\s+ep$",
    r"\s+ep$",
    r"\s+\-\s+single$",
    r"\(.*?feat\..*?\)",  # (feat. xxx) (... feat. xxx)
    r"\(.*?ft\s+.*?\)",  # (ft xxx) (... ft xxx)
    r"\[.*?feat\..*?\]",  # [feat. xxx] [... feat. xxx]
    r"\(bonus track\)",
    r"\(.*?remastered.*?\)",
    r"feat\. .*?$",
    r"\(explicit\)$",
    r"\[re-recorded\]$",
    r"\(re-recorded\)$",
    r"\(переиздание\)$",
    r"\(золотое издание\)$",
    r"\(.*?edition\)$",
    r"\- remaster$",
    r"\- re-recorded$",
    r"\(.*?remaster\)$",
    r"\[.*?remaster\]$",
    r"\(.*?version.*?\)$",
    r"\(.*?deluxe.*?\)$",
    r"\[.*?deluxe.*?\]$",
    r"\(.*?motion picture.*?\)$",
    r"\(.*?extended play.*?\)$",
    r"\(.*?from.*?\)$",  # from netflix series etc
    r"\(.*?soundtrack.*?\)$",  # original game soundtrack etc
    # track numbers
    r"^\d+\.\s+",
    r"^\d+\s+\-\s+",
    r"^\|\d+\|\s+",
    "collectors edition",
]


def normalize_name(value: str | None) -> str:
    """
    Normalize artist / release / track names for identity comparison.

    Rules:
    - Unicode normalize (NFKC)
    - strip leading/trailing whitespace
    - collapse internal whitespace
    - lowercase

    Does NOT:
    - remove punctuation
    - remove 'feat.' / 'remaster' / etc
    - transliterate accents

    Those are display/semantic decisions, not identity decisions.
    """
    if not value:
        return ""

    for pattern in DECORATION_PATTERNS:
        value = re.sub(pattern, "", value, flags=re.IGNORECASE)

    # exclude special characters first, replace them with spaces to avoid word fusing
    for char in "/\\":
        value = value.replace(char, " ")

    for char in "-–,.:\"*[]()'’‘…►™":  # noqa: RUF001 — ambiguous quotes/dashes are the chars we strip; some need empty-string replacement
        if len(value) < 2:  # stop excluding if the value is too short
            break
        value = value.replace(char, "")

    value = unicodedata.normalize("NFKC", value)
    value = value.strip()
    value = _whitespace_re.sub(" ", value)
    value = value.lower()

    for k, v in {"ё": "e", "é": "e"}.items():
        value = value.replace(k, v)

    return value
