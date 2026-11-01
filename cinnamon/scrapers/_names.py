"""Small title-normalisation helpers shared by anime scrapers."""

import re


def normalize_quotes(text: str) -> str:
    """Replace fancy/curly quotes with straight ASCII equivalents."""
    return (
        text.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u2013", "-")
        .replace("\u2014", "--")
    )


def simplify_query(text: str) -> str:
    """Strip common punctuation that anime search endpoints choke on."""
    return re.sub(r"[!?.,;:()\[\]{}@#$%^&*+=~`<>|/\\]", "", text).strip()


def normalize_name(text: str) -> str:
    """Normalise Unicode characters commonly used in anime titles to ASCII."""
    return text.replace("\u00d7", "x")  # multiplication sign -> x
