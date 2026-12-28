"""Language of the texts that the backup page shows.

The code holds the English texts, ``german.py`` the German ones. Anything but
German is answered in English. The language belongs to the running request or
job, not to Home Assistant: two administrators may use different ones.
"""

from __future__ import annotations

from contextvars import ContextVar

from homeassistant.util import dt as dt_util

from .german import GERMAN

# The first sign of a line in the log of a job. The page turns it into a symbol.
GOOD = "✓ "
BAD = "✗ "
WARN = "! "

LANGUAGE: ContextVar[str] = ContextVar("opus_backup_language", default="en")


def set_language(language: str | None) -> None:
    """Use a language for the rest of the request, e.g. "de" or "en-GB"."""
    primary = (language or "").replace("_", "-").split("-", 1)[0].casefold()
    LANGUAGE.set("de" if primary == "de" else "en")


def tr(text: str, /, **values: object) -> str:
    """Return an English text in the current language, with its values."""
    if LANGUAGE.get() == "de":
        text = GERMAN.get(text, text)
    return text.format(**values) if values else text


def when_text(value: object) -> str:
    """Return a saved time as the clock shows it here, like the list of backups."""
    try:
        time = dt_util.parse_datetime(value) if isinstance(value, str) else None
        return f"{dt_util.as_local(time):%Y-%m-%d %H:%M}" if time else tr("unknown")
    except ValueError, OverflowError:
        # A file from elsewhere can name a day that does not exist.
        return tr("unknown")
