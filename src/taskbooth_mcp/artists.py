"""An artist's profile: what a caller hands in, checked, and who may read it.

"Artist" is not an account type. It is the professional's side of the
commissions an npub takes on, and this profile is what that npub chooses to
show of it: a headline, the disciplines they work in, a few words about their
work, a rate card, when they are free, and links to work they choose to show.
Name, picture and the like come from the npub's own Nostr profile, not from here.

A profile is never listed anywhere. Its ``listing`` says who may read it:

- ``private`` (the default): only the artist.
- ``invite``: the artist, the npubs they name as viewers, and every client
  they have sent a pitch to (:mod:`taskbooth_mcp.pitches`).

A viewer sees the profile, never who else may see it. Rates are a starting
point; what a client is asked to pay is what the commission they post says.

Pure: the store (:mod:`taskbooth_mcp.store`) keeps the rows.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

PRIVATE = "private"
INVITE = "invite"
LISTINGS = (PRIVATE, INVITE)

MAX_VIEWERS = 500
MAX_DISCIPLINES = 8
MAX_RATES = 10
MAX_PORTFOLIO = 12
RATE_UNITS = ("hour", "day", "piece", "project")
AVAILABILITY = ("open", "limited", "closed")
#: Every sat there will ever be.
MAX_SATS = 2_100_000_000_000_000


def may_see(artist: str, listing: str, viewers: frozenset[str], npub: str) -> bool:
    """The artist always; their named viewers while the profile is ``invite``; nobody else."""
    return npub == artist or (listing == INVITE and npub in viewers)


def checked_listing(value: Any) -> str:
    if value not in LISTINGS:
        raise ValueError(f"A profile's listing is one of: {', '.join(LISTINGS)}.")
    return str(value)


def checked_viewers(value: Any, *, artist: str, npub: Callable[..., str]) -> list[str]:
    """The npubs who may read an ``invite`` profile: distinct, never the artist, at most :data:`MAX_VIEWERS`."""
    if not isinstance(value, list):
        raise ValueError("The viewers are a list of npubs.")
    viewers = sorted({npub(v, "viewer") for v in value} - {artist})
    if len(viewers) > MAX_VIEWERS:
        raise ValueError(f"A profile has at most {MAX_VIEWERS} viewers.")
    return viewers


def _items(value: Any, what: str, most: int) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"The {what} are a list.")
    if len(value) > most:
        raise ValueError(f"A profile has at most {most} {what}.")
    return value


def _fields(value: Any, what: str, allowed: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"Each of the {what} is an object of named fields.")
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise ValueError(f"The {what} have no field {', '.join(unknown)}. Their fields: {', '.join(allowed)}.")
    return value


def checked_profile(value: dict[str, Any], *, text: Callable[..., str], whole: Callable[..., int],
                    https: Callable[..., str]) -> dict[str, Any]:
    """A profile as it is stored.

    ``text``, ``whole`` and ``https`` are the store's own checkers, so a field is
    refused for exactly the reasons the same kind of value elsewhere would be.
    """
    disciplines = [text(d, "discipline", 40, required=True) for d in _items(value.get("disciplines"), "disciplines", MAX_DISCIPLINES)]
    rates = []
    for rate in _items(value.get("rate_card"), "rates", MAX_RATES):
        rate = _fields(rate, "rates", ("label", "unit", "sats", "note"))
        if rate.get("unit") not in RATE_UNITS:
            raise ValueError(f"A rate's unit is one of: {', '.join(RATE_UNITS)}.")
        rates.append({"label": text(rate.get("label", ""), "rate's label", 80, required=True), "unit": rate["unit"],
                      "sats": whole(rate.get("sats"), "rate in sats", least=1, most=MAX_SATS),
                      "note": text(rate.get("note", ""), "rate's note", 200)})
    free = _fields(value.get("availability") or {"status": "open"}, "availability", ("status", "next_open_at", "note"))
    if free.get("status") not in AVAILABILITY:
        raise ValueError(f"Availability is one of: {', '.join(AVAILABILITY)}.")
    work = []
    for item in _items(value.get("portfolio"), "portfolio links", MAX_PORTFOLIO):
        item = _fields(item, "portfolio links", ("title", "url", "note"))
        work.append({"title": text(item.get("title", ""), "portfolio title", 120, required=True),
                     "url": https(item.get("url", ""), "portfolio link", required=True),
                     "note": text(item.get("note", ""), "portfolio note", 200)})
    return {
        "headline": text(value.get("headline", ""), "headline", 120),
        "disciplines": disciplines,
        "about_work": text(value.get("about_work", ""), "about your work", 2000),
        "rate_card": rates,
        "availability": {"status": free["status"],
                         "next_open_at": whole(free.get("next_open_at", 0), "next open time"),
                         "note": text(free.get("note", ""), "availability note", 200)},
        "portfolio": work,
    }
