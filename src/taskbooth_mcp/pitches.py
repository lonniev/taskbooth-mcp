"""A pitch: an artist offers one client a commission, and the client may post it.

A pitch is addressed to one client and read only by the two of them. It
carries a message and a proposal (a title, a brief, deliverables, the grades in
sats, a deposit and a needed-by time) as a starting point. It makes no contract:
the client accepts it by posting a commission from it (``post_task`` with its
``pitch_id``), which is for the artist alone, and signs the offer as for any other.

States: ``sent`` until the client posts from it (``accepted``), declines it, the
artist withdraws it, or it runs past ``expires_at`` (``expired``, read off the
clock, never written). An artist keeps at most :data:`MAX_OPEN` pitches open to
one client, and never pitches to themselves.

Pure: the store (:mod:`taskbooth_mcp.store`) keeps the rows.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

SENT = "sent"
ACCEPTED = "accepted"
DECLINED = "declined"
WITHDRAWN = "withdrawn"
EXPIRED = "expired"
STATES = (SENT, ACCEPTED, DECLINED, WITHDRAWN, EXPIRED)

MAX_OPEN = 3
DAY = 86_400
OPEN_DAYS = 30
MAX_OPEN_DAYS = 90
MAX_MESSAGE = 2000
_PROPOSAL = ("title", "brief", "deliverables", "rubric", "deposit_pct", "needed_by")


def state_of(stored: str, expires_at: int, at: int) -> str:
    """A pitch's state as of ``at``: a sent pitch past its time has expired."""
    return EXPIRED if stored == SENT and expires_at <= at else stored


def checked_expiry(value: Any, at: int, *, whole: Callable[..., int]) -> int:
    """When a pitch stops being open: 0 for :data:`OPEN_DAYS` from ``at``, else within :data:`MAX_OPEN_DAYS`."""
    if value in (0, None):
        return at + OPEN_DAYS * DAY
    return whole(value, "expiry time", least=at + 1, most=at + MAX_OPEN_DAYS * DAY)


def checked_proposal(value: Any, *, text: Callable[..., str], whole: Callable[..., int],
                     rubric: Callable[[Any], dict[str, Any]], deliverables: Callable[[Any], list[str]],
                     most_deposit: int) -> dict[str, Any]:
    """A proposal as it is stored. The checkers are the store's, so it is refused as a post would be."""
    if not isinstance(value, dict):
        raise ValueError("A proposal is an object of named fields.")
    unknown = sorted(set(value) - set(_PROPOSAL))
    if unknown:
        raise ValueError(f"A proposal has no field {', '.join(unknown)}. Its fields: {', '.join(_PROPOSAL)}.")
    return {
        "title": text(value.get("title", ""), "title", 200, required=True),
        "brief": text(value.get("brief", ""), "brief", 4000),
        "deliverables": deliverables(value.get("deliverables", [])),
        "rubric": rubric(value.get("rubric")),
        "deposit_pct": whole(value.get("deposit_pct", 0), "deposit percentage", most=most_deposit),
        "needed_by": whole(value.get("needed_by", 0), "needed-by time"),
    }


def checked_client(artist: str, client: str) -> str:
    if client == artist:
        raise ValueError("A pitch goes to someone else: you cannot pitch to yourself.")
    return client


def audience_for(audience: Any, artist: str) -> list[str]:
    """Who may claim a commission posted from a pitch: the artist who sent it, alone."""
    if audience not in ([], [artist], None):
        raise ValueError("A commission posted from a pitch is for the artist who sent it alone: "
                         "leave the audience empty or name only them.")
    return [artist]
