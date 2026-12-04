import re
import logging
from typing import Optional
from urllib.parse import parse_qsl, urlsplit

class LocalizedSanitization:
    """
    Handles regex extraction, data cleaning, and type conversion.
    Can be configured per region (e.g., US vs Brazil number formats).
    """

    def __init__(self, decimal_separator: str = ".", thousands_separator: str = ",", currency_fallback: str = "",
                 phone_country_code: Optional[str] = None) -> None:
        self.decimal_separator = decimal_separator
        self.thousands_separator = thousands_separator
        self.numeric_regex = re.compile(
            rf"[^\d\-{re.escape(self.decimal_separator)}{re.escape(self.thousands_separator)}]"
        )
        self.currency_regex = re.compile(r"([$€£¥₹₽¢₩₪₫฿]|R\$|[A-Z]{3})")
        self.default_currency_fallback = currency_fallback
        self.phone_country_code = re.sub(r"\D", "", phone_country_code or "") or None
        self.logger = logging.getLogger("sanitization")

    @classmethod
    def from_locale(cls, locale: object) -> "LocalizedSanitization":
        """Build a sanitizer from a ``MarketplaceConfig.locale`` section."""
        return cls(
            decimal_separator=getattr(locale, "decimal_separator", "."),
            thousands_separator=getattr(locale, "thousands_separator", ","),
            currency_fallback=getattr(locale, "currency_fallback", ""),
            phone_country_code=getattr(locale, "phone_country_code", None),
        )

    def try_parse_price(self, raw_price: Optional[str]) -> Optional[float]:
        """Like ``parse_price`` but ``None`` when there is no readable price.

        Use it wherever "no price found" must not be confused with a price of
        zero (for example before overwriting a price read elsewhere).
        """
        if not raw_price or not re.search(r"\d", raw_price):
            return None
        cleaned = self.numeric_regex.sub("", raw_price).replace(self.thousands_separator, "")
        if self.decimal_separator != ".":
            cleaned = cleaned.replace(self.decimal_separator, ".")
        try:
            return float(cleaned)
        except ValueError:
            self.logger.warning("Could not parse price %r", raw_price)
            return None

    def parse_price(self, raw_price: str) -> float:
        """ Converts strings like '$1,234.50' or 'R$ 1.234,50' into a clean float. """
        if not raw_price:
            return 0.0

        # 1. Remove currency symbols, spaces, and letters using regex
        cleaned_str = self.numeric_regex.sub("", raw_price)
        # 2. Remove thousands separators
        cleaned_str = cleaned_str.replace(self.thousands_separator, "")
        # 3. Swap the localized decimal separator to a standard Python dot
        if self.decimal_separator != ".":
            cleaned_str = cleaned_str.replace(self.decimal_separator, ".")

        try:
            return float(cleaned_str)
        except ValueError:
            self.logger.warning(f"Warning: Could not parse price '{raw_price}'")
            return 0.0

    def extract_currency_symbol(self, raw_price: str) -> Optional[str]:
        """
        Extracts the currency symbol or code from a price string.
        Examples:
            '$1,234.50' -> '$'
            '100 USD' -> 'USD'
            'R$ 50,00' -> 'R$'
        """
        if not raw_price:
            return None

        match = self.currency_regex.search(raw_price)
        return match.group(1) if match else None

    def extract_vendor_id(self, url: str) -> Optional[str]:
        """Extract a seller ID from realistic marketplace seller URLs."""
        if not url:
            return None
        try:
            query = parse_qsl(urlsplit(url).query, keep_blank_values=False)
        except ValueError:
            self.logger.warning("Could not parse vendor URL: %s", url)
            return None
        for key, value in query:
            if key.casefold() in {"seller", "sellerid"} and value:
                return value
        return None

    def normalize_phone(self, raw: str) -> Optional[str]:
        """``(31) 99760-6208`` -> ``+5531997606208`` (E.164); None if implausible.

        A number already starting with ``+`` (or with the configured country
        code) keeps its country code; a national number gets
        ``phone_country_code``. Without a configured country code, national
        numbers are returned as plain digits.
        """
        if not raw:
            return None
        explicit = raw.strip().startswith("+")
        digits = re.sub(r"\D", "", raw).lstrip("0") if not explicit else re.sub(r"\D", "", raw)
        if not 8 <= len(digits) <= 15:
            return None
        code = self.phone_country_code
        if explicit or (code and digits.startswith(code) and len(digits) > 11):
            return "+" + digits
        return f"+{code}{digits}" if code else digits

    def normalize_email(self, raw: str) -> Optional[str]:
        """Trim and lower-case an email address; None if it is not one."""
        value = (raw or "").strip().strip(".,;:<>()[]").lower()
        return value if re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}", value) else None

