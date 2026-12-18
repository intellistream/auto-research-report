"""Research-only quantity normalization; never change the archived source text."""

import re
import unicodedata
from dataclasses import replace

from sage_vllm_daily.review.rules import extract_numbers as _extract_numbers


def normalize_quantities(text):
    # Keep Unicode offsets stable for the hardware/configuration guards.
    text = "".join(
        unicodedata.normalize("NFKC", char) if "\uff01" <= char <= "\uff5e" else char
        for char in text
    )
    text = text.replace("\u200b", " ").replace("\u2060", " ")
    # A range separator is not a minus sign on its second endpoint.
    return re.sub(
        r"(?<![A-Za-z0-9_.])(\d+(?:[,.]\d+)*)(\s*)[-–—~～至](\s*)(?=[+]?\d)", r"\1\2–\3", text
    )


def extract_numbers(text):
    normalized = normalize_quantities(text)
    numbers = _extract_numbers(normalized)
    # A trailing unit scopes both endpoints of this one explicit range.
    for index in range(len(numbers) - 1):
        left, right = numbers[index : index + 2]
        between = normalized[left.end : right.start].strip()
        if between == "–" and not left.unit and right.unit:
            numbers[index] = replace(left, unit=right.unit)
    return numbers
