"""Engine-independent value normalizers used for narrowing and scoring."""

import re
import unicodedata
from typing import Any, Callable, Optional

_SPACES = re.compile(r"\s+")


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = _SPACES.sub(" ", str(value)).strip()
    return text or None


def none(value: Any) -> Optional[str]:
    """Collapse whitespace only."""
    return _text(value)


def digits(value: Any) -> Optional[str]:
    """Keep digits only (CNPJ, phone, EAN)."""
    text = _text(value)
    if text is None:
        return None
    only_digits = re.sub(r"\D", "", text)
    return only_digits or None


def casefold(value: Any) -> Optional[str]:
    """Collapse whitespace and casefold."""
    text = _text(value)
    return text.casefold() if text else None


def casefold_unaccent(value: Any) -> Optional[str]:
    """Casefold and remove accents and punctuation (names, titles)."""
    text = casefold(value)
    if text is None:
        return None
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    # Punctuation is noise for names ("ACME LTDA." == "Acme Ltda").
    return _SPACES.sub(" ", re.sub(r"[^\w\s]", " ", stripped)).strip() or None


def cnpj(value: Any) -> Optional[str]:
    """14 digits with valid check digits, else None.

    A mistyped CNPJ is then treated as unknown rather than as proof of a
    different company, so the other signals can still find the supplier.
    """
    number = digits(value)
    if not number or len(number) != 14 or len(set(number)) == 1:
        return None

    def check(base: str) -> str:
        weights = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2][-len(base):]
        total = sum(int(d) * w for d, w in zip(base, weights))
        return "0" if total % 11 < 2 else str(11 - total % 11)

    first = check(number[:12])
    return number if number[12:] == first + check(number[:12] + first) else None


def phone(value: Any) -> Optional[str]:
    """Last 10 digits, so ``+55 31 3333-4444`` equals ``(31) 3333-4444``."""
    number = digits(value)
    if not number or len(number) < 8:
        return None
    return number[-10:]


NORMALIZERS: dict[str, Callable[[Any], Optional[str]]] = {
    "none": none,
    "digits": digits,
    "casefold": casefold,
    "casefold_unaccent": casefold_unaccent,
    "cnpj": cnpj,
    "phone": phone,
}


def normalize(name: str, value: Any) -> Optional[str]:
    """Apply the normalizer called ``name``."""
    return NORMALIZERS[name](value)


def formatted_cnpj(value: Any) -> Optional[str]:
    """``12345678000190`` -> ``12.345.678/0001-90`` (None unless 14 digits)."""
    number = digits(value)
    if not number or len(number) != 14:
        return None
    return f"{number[:2]}.{number[2:5]}.{number[5:8]}/{number[8:12]}-{number[12:]}"
