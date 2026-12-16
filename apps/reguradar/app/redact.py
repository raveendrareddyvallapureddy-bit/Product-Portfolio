"""Strip personal and secret data from text before it reaches a model."""
from __future__ import annotations

import re

PATTERNS = [
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("PAN", re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")),
    ("AADHAAR", re.compile(r"\b[2-9][0-9]{3}[ -]?[0-9]{4}[ -]?[0-9]{4}\b")),
    ("IFSC", re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")),
    ("CARD", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
    ("PHONE", re.compile(r"(?<![\w/.])(?:\+91[ -]?)?[6-9]\d{9}\b")),
    ("KEY", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b")),
]


def redact(text: str) -> tuple[str, list[str]]:
    """Returns the cleaned text and the kinds of data that were removed."""
    found = []
    for name, pattern in PATTERNS:
        text, n = pattern.subn(f"[{name}]", text)
        if n:
            found.append(name)
    return text, found
