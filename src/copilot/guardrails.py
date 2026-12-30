"""Removes card numbers and credentials before text is stored or sent to a model."""

from __future__ import annotations

import re
from typing import Any

_CARD = re.compile(r"(?<![\w-])\d(?:[ -]?\d){12,18}(?![\w-])")
_SECRETS = [
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?i)\b(?:password|passcode|cvv2?|cvc|pin)\s*(?:is|[:=])\s*[^\s,;]+"),
]


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def redact(text: str) -> tuple[str, int]:
    """Only numbers that pass the Luhn check count as cards, so tracking numbers survive."""
    count = 0

    def card(match: re.Match[str]) -> str:
        nonlocal count
        digits = re.sub(r"\D", "", match[0])
        if not _luhn(digits):
            return match[0]
        count += 1
        return f"[CARD ending {digits[-4:]}]"

    text = _CARD.sub(card, text)
    for pattern in _SECRETS:
        text, found = pattern.subn("[REDACTED]", text)
        count += found
    return text, count


def redact_values(data: dict[str, Any]) -> tuple[dict[str, Any], int]:
    clean: dict[str, Any] = {}
    total = 0
    for key, value in data.items():
        if isinstance(value, str):
            value, count = redact(value)
            total += count
        clean[key] = value
    return clean, total
