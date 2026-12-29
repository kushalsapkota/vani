"""Input validation for everything a client can send to Vani.

Each validator returns the cleaned value or raises ValueError with a sentence
that can be shown to an operator as is. Messages never repeat a secret.

Values accepted here end up inside pjsip.conf and extensions.conf (see
vani/asterisk_gen.py). Those files have no general quoting mechanism: a newline
starts a new directive, ``;`` starts a comment, ``${...}`` is evaluated when a
call arrives, and ``"``, ``<``, ``>`` delimit caller IDs. Such characters are
rejected, not escaped, because a mangled line can take down emergency routing.
"""

from __future__ import annotations

import datetime as _dt
import ipaddress
import re
import secrets
import unicodedata
from collections.abc import Iterable
from typing import Any

AI_TRIAGE_NUMBER = "700"

RING_TIMEOUT_MIN = 3  # same limits as db.update_hunt_group
RING_TIMEOUT_MAX = 60

NAME_MAX_CHARS = 64
# Asterisk copies the endpoint caller ID name into an 80-byte buffer. A longer
# Nepali name (3 bytes per letter) would be cut in the middle of a letter.
EXT_NAME_MAX_BYTES = 79

SIP_PASSWORD_MIN = 8
SIP_PASSWORD_MAX = 64
LOGIN_PASSWORD_MIN = 10
LOGIN_PASSWORD_MAX = 128
NOTE_MAX_CHARS = 4000

NEPAL_TZ = _dt.timezone(_dt.timedelta(hours=5, minutes=45), "Asia/Kathmandu")

_CONFIG_META = frozenset(';\\"`<>${}[]')
# Zero-width joiner and non-joiner are needed to spell some Nepali words.
_JOINERS = "\u200c\u200d"
_SIP_PASSWORD_RE = re.compile(r"[A-Za-z0-9!@#%^*_+=.~-]+")
_TRUNK_USER_RE = re.compile(r"[A-Za-z0-9._+@-]{1,64}")
_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")

# No 0/O, 1/l/I: these passwords are read aloud and typed on desk phones.
_LOWER = "abcdefghijkmnopqrstuvwxyz"
_UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_DIGITS = "23456789"


# ── Text primitives ─────────────────────────────────────────────────────────


def _is_control(ch: str) -> bool:
    """Control characters, line/paragraph separators and lone surrogates."""
    return unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp")


def _is_hidden(ch: str) -> bool:
    """Invisible format characters (e.g. text-direction overrides), private use."""
    return unicodedata.category(ch) in ("Cf", "Co") and ch not in _JOINERS


def _text(value: Any, field: str) -> str:
    """A str free of control characters, trimmed of ordinary spaces."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text.")
    # Checked before trimming, so a trailing newline is refused, not hidden.
    if any(_is_control(ch) for ch in value):
        raise ValueError(f"{field} must not contain line breaks or control characters.")
    return value.strip()


def _digits(value: Any, field: str) -> str:
    """Like _text, but also accepts a JSON integer."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    return _text(value, field)


def _integer(value: Any, field: str, low: int, high: int) -> int:
    text = _digits(value, field)
    if not re.fullmatch(r"[0-9]{1,9}", text) or not low <= int(text) <= high:
        raise ValueError(f"{field} must be a whole number from {low} to {high}.")
    return int(text)


def config_safe(value: Any, field: str = "Value") -> str:
    """Text that can be placed inside a generated Asterisk config line."""
    text = _text(value, field)
    # Normalise first: NFC turns some characters into ASCII ones, for example
    # the Greek question mark (U+037E) into ';'.
    text = unicodedata.normalize("NFC", text)
    if any(_is_hidden(ch) for ch in text):
        raise ValueError(f"{field} contains hidden formatting characters. Please type it again.")
    bad = sorted(_CONFIG_META.intersection(text))
    if bad:
        raise ValueError(f"{field} must not contain these characters: {' '.join(bad)}")
    return text


# ── Names and notes ─────────────────────────────────────────────────────────


def display_name(
    value: Any,
    field: str = "Name",
    *,
    max_chars: int = NAME_MAX_CHARS,
    max_bytes: int | None = None,
) -> str:
    """One-line name in any script. For an extension use extension_name()."""
    text = " ".join(config_safe(value, field).split())
    if not text:
        raise ValueError(f"{field} is required.")
    if not any(unicodedata.category(ch)[0] in "LN" for ch in text):
        raise ValueError(f"{field} must contain at least one letter or number.")
    if len(text) > max_chars:
        raise ValueError(f"{field} must be at most {max_chars} characters.")
    if max_bytes is not None and len(text.encode("utf-8")) > max_bytes:
        raise ValueError(f"{field} is too long to show on phones. Please shorten it.")
    return text


def extension_name(value: Any, field: str = "Name") -> str:
    """Extension name; it is also the caller ID, so its byte length is limited."""
    return display_name(value, field, max_bytes=EXT_NAME_MAX_BYTES)


def note_text(value: Any, field: str = "Note", *, max_chars: int = NOTE_MAX_CHARS) -> str:
    """Free text for the database. May have several lines; NOT config safe."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text.")
    text = value.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u2028", "\n").replace("\u2029", "\n")
    # Pasted text often carries invisible marks. Drop them, never lose the note.
    text = "".join(ch for ch in text if not _is_hidden(ch))
    if any(_is_control(ch) and ch not in "\n\t" for ch in text):
        raise ValueError(f"{field} must not contain control characters.")
    text = unicodedata.normalize("NFC", text).strip()
    if not text.strip(_JOINERS):
        raise ValueError(f"{field} is required.")
    if len(text) > max_chars:
        raise ValueError(f"{field} must be at most {max_chars} characters.")
    return text


# ── Numbers ─────────────────────────────────────────────────────────────────


def _internal_number(value: Any, field: str) -> str:
    text = _digits(value, field)
    if not re.fullmatch(r"[0-9]{1,6}", text):
        raise ValueError(f"{field} must be 1 to 6 digits.")
    if text == AI_TRIAGE_NUMBER:
        raise ValueError(f"{AI_TRIAGE_NUMBER} is reserved for the AI triage line.")
    if re.fullmatch(r"8[0-9]{5}", text):
        raise ValueError("Six-digit numbers starting with 8 are reserved for conference rooms.")
    return text


def ext_number(value: Any, field: str = "Extension") -> str:
    """Extension: 3 to 6 digits, not starting with 0 and not reserved.

    The caller must check that no hunt group already has this number.
    """
    text = _internal_number(value, field)
    if text.startswith("0"):
        raise ValueError(f"{field} must not start with 0.")
    return text


def hunt_number(value: Any, field: str = "Service number") -> str:
    """Service number such as 100: 3 to 6 digits, not starting with 0, not reserved.

    The caller must check that no extension already has this number; a clash
    would send emergency calls to one desk, or that desk's calls to the group.
    """
    text = _internal_number(value, field)
    if text.startswith("0"):
        raise ValueError(f"{field} must not start with 0.")
    return text


def hunt_members(value: Any, field: str = "Phones") -> list[str]:
    """Ordered member extensions. The caller still checks that they exist."""
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{field} must be a list of extensions.")
    if not value:
        raise ValueError("At least one phone must stay in the group, or its calls cannot be answered.")
    members: list[str] = []
    for item in value:
        ext = ext_number(item)
        if ext in members:
            raise ValueError(f"Extension {ext} is listed twice.")
        members.append(ext)
    return members


def phone_number(value: Any, field: str = "Phone number") -> str:
    """Caller or contact number: 3 to 15 digits, optional leading +."""
    raw = _digits(value, field)
    text = re.sub(r"[ ().-]", "", raw)
    # Only long numbers are written with separators. "101 102" is a mistake,
    # and joining it would dial a number nobody meant.
    if text != raw and len(text) < 7:
        raise ValueError(f"{field} must be a single number without spaces or punctuation.")
    if not re.fullmatch(r"[0-9]{3,15}|\+[0-9]{7,15}", text):
        raise ValueError(f"{field} must be 3 to 15 digits, with an optional + for a country code.")
    return text


def dial_target(value: Any, field: str = "Number to dial") -> str:
    """Number for a transfer, conference or preset.

    An internal number, a local number (7 digits or more) or an international
    one with a leading +. Never * or #: *81 to *83 are the supervisor listen-in
    codes, which must not be reachable by transferring a call.
    """
    return phone_number(value, field)


def timeout(
    value: Any,
    field: str = "Ring time",
    *,
    low: int = RING_TIMEOUT_MIN,
    high: int = RING_TIMEOUT_MAX,
) -> int:
    """Whole seconds. Out-of-range values are refused, not silently changed."""
    return _integer(value, field, low, high)


# ── Trunks ──────────────────────────────────────────────────────────────────


def host(value: Any, field: str = "Host") -> str:
    """One host name or IPv4 address, without scheme, port or network mask.

    The value is also the trunk's ``identify match``, where 10.0.0.0/8 or
    0.0.0.0 would treat other machines as the telephone company.
    """
    text = _text(value, field).lower()
    if not text:
        raise ValueError(f"{field} is required.")
    if text.startswith(("sip:", "sips:")) or "/" in text:
        raise ValueError(f"{field} must be only a name or IP address, without sip: or a slash.")
    if text.count(":") == 1:
        raise ValueError(f"{field} must not include a port. Use the port field.")
    if ":" in text:
        raise ValueError(f"{field} must be an IPv4 address or a name. IPv6 is not supported.")
    labels = text.split(".")
    if labels[-1].isdecimal():
        try:
            addr = ipaddress.IPv4Address(text)
        except ValueError:
            raise ValueError(f"{field} is not a valid IP address.") from None
        if addr.is_multicast or addr.is_unspecified or addr.is_reserved:
            raise ValueError(f"{field} must be the address of a single device.")
        return str(addr)
    if len(text) > 253 or not all(_HOST_LABEL_RE.fullmatch(label) for label in labels):
        raise ValueError(f"{field} is not a valid host name or IP address.")
    return text


def port(value: Any, field: str = "Port") -> int:
    return _integer(value, field, 1, 65535)


def trunk_credentials(username: Any, password: Any) -> tuple[str, str]:
    """(username, password), both set or both empty.

    asterisk_gen leaves out authentication when either is missing, which would
    look like a working trunk whose outgoing calls are refused.
    """
    user = _text("" if username is None else username, "Trunk username")
    if user and not _TRUNK_USER_RE.fullmatch(user):
        raise ValueError(
            "Trunk username may only contain letters, digits and . _ + @ - (at most 64 characters)."
        )
    pwd = "" if password is None else password
    if not isinstance(pwd, str):
        raise ValueError("Trunk password must be text.")
    # The provider chooses this password, so accept all pjsip.conf can carry.
    # A leading > is lost because "password=>x" is read as "password => x".
    if pwd and (not re.fullmatch(r"[!-~]{1,128}", pwd) or ";" in pwd or "\\" in pwd or pwd[0] == ">"):
        raise ValueError(
            "Trunk password must be at most 128 plain characters, without spaces, ; or \\, "
            "and must not start with >."
        )
    if bool(user) != bool(pwd):
        raise ValueError("Enter both a trunk username and password, or leave both empty.")
    return user, pwd


# ── Passwords ───────────────────────────────────────────────────────────────


def is_default_sip_password(password: str, ext: str) -> bool:
    """True for the guessable passwords older versions and phone scripts used."""
    return password.lower() in (ext, f"vani{ext}")


def sip_password(value: Any, ext: str | None = None, field: str = "SIP password") -> str:
    """Phone password. Pass ext when it is being set, to refuse the defaults.

    Without ext the seeded vani<ext> passwords are accepted, so existing phones
    can be checked without locking them out.
    """
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text.")
    if not SIP_PASSWORD_MIN <= len(value) <= SIP_PASSWORD_MAX:
        raise ValueError(f"{field} must be {SIP_PASSWORD_MIN} to {SIP_PASSWORD_MAX} characters.")
    if not _SIP_PASSWORD_RE.fullmatch(value):
        raise ValueError(
            f"{field} may only contain English letters, digits and ! @ # % ^ * _ + = . ~ -"
        )
    if len(set(value)) < 4 or (ext is not None and is_default_sip_password(value, str(ext))):
        raise ValueError(f"{field} is too easy to guess. Please choose another.")
    return value


def login_password(value: Any, username: str = "", field: str = "Password") -> str:
    """Password for a dashboard user. Any script and spaces are allowed."""
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text.")
    if any(_is_control(ch) for ch in value):
        raise ValueError(f"{field} must not contain line breaks or control characters.")
    if not LOGIN_PASSWORD_MIN <= len(value) <= LOGIN_PASSWORD_MAX:
        raise ValueError(f"{field} must be {LOGIN_PASSWORD_MIN} to {LOGIN_PASSWORD_MAX} characters.")
    lowered = value.lower()
    if (
        len(set(value)) < 5
        or lowered == "change-me-strong-password"  # .env.example placeholder
        or (username and lowered.replace(username.lower(), "").strip("0123456789!@#. _-") == "")
    ):
        raise ValueError(f"{field} is too easy to guess. Please choose another.")
    return value


def strong_password(length: int = 16) -> str:
    """Generate a random password that sip_password() and login_password() accept."""
    if not 12 <= length <= SIP_PASSWORD_MAX:
        raise ValueError(f"Password length must be 12 to {SIP_PASSWORD_MAX}.")
    alphabet = _LOWER + _UPPER + _DIGITS
    while True:
        pwd = "".join(secrets.choice(alphabet) for _ in range(length))
        if (
            all(set(pwd) & set(group) for group in (_LOWER, _UPPER, _DIGITS))
            and len(set(pwd)) >= 5
        ):
            return pwd


# ── Dates and choices ───────────────────────────────────────────────────────


def date(value: Any, field: str = "Date") -> str:
    """Gregorian calendar date as YYYY-MM-DD."""
    text = _text(value, field)
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        raise ValueError(f"{field} must look like 2026-01-31.")
    # Bikram Sambat dates (2083-...) also parse, but would match no records.
    if not 2000 <= int(text[:4]) <= 2050:
        raise ValueError(f"{field} must be an AD (Gregorian) date between 2000 and 2050.")
    try:
        _dt.date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"{field} is not a real calendar date.") from None
    return text


def date_range(start: Any, end: Any) -> tuple[int | None, int | None]:
    """Epoch seconds [from, before) covering whole days in Nepal, end included.

    None or "" leaves that side open.
    """

    def midnight(value: Any, field: str, add_days: int) -> int | None:
        if value is None or value == "":
            return None
        day = _dt.datetime.fromisoformat(date(value, field)).replace(tzinfo=NEPAL_TZ)
        return int((day + _dt.timedelta(days=add_days)).timestamp())

    first = midnight(start, "From date", 0)
    before = midnight(end, "To date", 1)
    if first is not None and before is not None and first >= before:
        raise ValueError("From date must not be after To date.")
    return first, before


def choice(value: Any, allowed: Iterable[str], field: str = "Value") -> str:
    """The member of allowed equal to value, ignoring case."""
    options = list(allowed)
    text = _text(value, field)
    for option in options:
        if option.lower() == text.lower():
            return option
    raise ValueError(f"{field} must be one of: {', '.join(options)}.")
