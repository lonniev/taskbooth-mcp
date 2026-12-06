"""Artist profiles: what an artist keeps, and that one client never learns what another may see."""

import pytest
from pynostr.key import PrivateKey
from tollbooth.vault_encryption import VaultCipher

from taskbooth_mcp import artists
from taskbooth_mcp.lifecycle import Action
from taskbooth_mcp.store import NotYours, TaskStore, checked_npub
from tests.sqlite_neon import SqliteNeon
from tests.test_tools import CHILD, OTHER_PARENT, PARENT, STRANGER, billing, call, queue  # noqa: F401 (fixtures)

NOW = 1_800_000_000
HIDDEN = "No artist profile for that npub is yours to see."
PROFILE = {
    "headline": "Portraits in oil, from life or photographs",
    "disciplines": ["portrait", "oil"],
    "about_work": "Three sittings, then six weeks in the studio.",
    "rate_card": [{"label": "Head and shoulders", "unit": "piece", "sats": 900_000, "note": "40 x 50 cm"}],
    "availability": {"status": "limited", "next_open_at": NOW + 30 * 86_400, "note": "One slot this spring"},
    "portfolio": [{"title": "The founder", "url": "https://example.org/founder.jpg", "note": ""}],
}


def _npub() -> str:
    return PrivateKey().public_key.bech32()


@pytest.fixture
async def db():
    store = TaskStore(SqliteNeon(cipher=VaultCipher(nsec_hex=PrivateKey().hex())))
    await store.ensure_schema()
    return store


@pytest.fixture
def people():
    return {"artist": _npub(), "buyer_a": _npub(), "buyer_b": _npub(), "stranger": _npub()}


# ---------------------------------------------------------------------------
# The rules, as pure functions
# ---------------------------------------------------------------------------


def test_the_artist_always_sees_it_viewers_only_while_invite_and_nobody_else():
    sees = lambda listing, npub: artists.may_see("npub1artist", listing, frozenset({"npub1viewer"}), npub)
    assert [sees("private", n) for n in ("npub1artist", "npub1viewer", "npub1stranger")] == [True, False, False]
    assert [sees("invite", n) for n in ("npub1artist", "npub1viewer", "npub1stranger")] == [True, True, False]


def test_v1_has_no_public_listing():
    assert artists.LISTINGS == ("private", "invite")
    with pytest.raises(ValueError, match="private, invite"):
        artists.checked_listing("public")


def test_viewers_are_distinct_never_the_artist_and_capped(people):
    a, b = people["buyer_a"], people["buyer_b"]
    named = artists.checked_viewers([a, b, a, people["artist"]], artist=people["artist"], npub=checked_npub)
    assert named == sorted({a, b})
    with pytest.raises(ValueError, match="at most 500 viewers"):
        artists.checked_viewers([_npub() for _ in range(501)], artist=people["artist"], npub=checked_npub)
    with pytest.raises(ValueError, match="not a valid npub|must be an npub"):
        artists.checked_viewers(["npub1nope"], artist=people["artist"], npub=checked_npub)


# ---------------------------------------------------------------------------
# Pinned as it stands: one artist working for two buyers
# ---------------------------------------------------------------------------


async def test_an_artist_sees_both_buyers_work_and_each_buyer_only_their_own(db, people):
    rubric = {"grades": [{"name": "Accepted", "sats": 100_000}, {"name": "Not accepted", "sats": 0}]}
    jobs = {}
    for buyer in ("buyer_a", "buyer_b"):
        jobs[buyer] = await db.post(people[buyer], title=f"A portrait for {buyer}", rubric=rubric,
                                     audience=[people["artist"]], needed_by=NOW + 30 * 86_400, at=NOW)
        await db.act(people["artist"], jobs[buyer], Action.CLAIM, at=NOW + 10)
    mine = {t["task_id"] for t in await db.tasks_of(people["artist"], at=NOW + 20)}
    assert mine == set(jobs.values())
    for buyer, other in (("buyer_a", "buyer_b"), ("buyer_b", "buyer_a")):
        assert [t["task_id"] for t in await db.tasks_of(people[buyer], at=NOW + 20)] == [jobs[buyer]]
        with pytest.raises(NotYours):
            await db.get(people[buyer], jobs[other], at=NOW + 20)
    with pytest.raises(NotYours):
        await db.get(people["stranger"], jobs["buyer_a"], at=NOW + 20)


# ---------------------------------------------------------------------------
# Keeping and reading a profile
# ---------------------------------------------------------------------------


async def test_before_saving_the_artist_reads_none_and_anyone_else_is_refused(db, people):
    assert await db.artist_profile(people["artist"], people["artist"]) is None
    with pytest.raises(NotYours, match=HIDDEN):
        await db.artist_profile(people["buyer_a"], people["artist"])


async def test_the_artist_reads_it_whole_and_it_is_sealed_at_rest(db, people):
    await db.save_artist_profile(people["artist"], PROFILE, "invite", [people["buyer_a"]], at=NOW)
    own = await db.artist_profile(people["artist"], people["artist"])
    assert own == {"npub": people["artist"], "updated_at": NOW, **PROFILE,
                   "listing": "invite", "viewers": [people["buyer_a"]]}
    row = db._neon.rows("taskbooth_artist_profiles")[0]
    assert row["listing"] == "invite" and "Portraits" not in row["data_enc"]
    assert {"taskbooth_artist_profiles", "taskbooth_artist_viewers"} <= db._neon.tables()


async def test_private_is_the_artists_alone_in_the_same_words_as_no_profile(db, people):
    await db.save_artist_profile(people["artist"], PROFILE, at=NOW)
    assert (await db.artist_profile(people["artist"], people["artist"]))["listing"] == "private"
    for other in ("buyer_a", "stranger"):
        with pytest.raises(NotYours, match=HIDDEN):
            await db.artist_profile(people[other], people["artist"])


async def test_two_buyers_one_artist_a_viewer_never_learns_who_else_may_see(db, people):
    a, b = people["buyer_a"], people["buyer_b"]
    await db.save_artist_profile(people["artist"], PROFILE, "invite", [a], at=NOW)
    seen = await db.artist_profile(a, people["artist"])
    assert seen == {"npub": people["artist"], "updated_at": NOW, **PROFILE}
    assert "viewers" not in seen and "listing" not in seen
    with pytest.raises(NotYours, match=HIDDEN):
        await db.artist_profile(b, people["artist"])

    # Both invited: each sees the same profile, and neither sees the other named in it.
    await db.save_artist_profile(people["artist"], PROFILE, "invite", [a, b], at=NOW + 1)
    as_a, as_b = await db.artist_profile(a, people["artist"]), await db.artist_profile(b, people["artist"])
    assert as_a == as_b and b not in str(as_a) and a not in str(as_b)


async def test_saving_replaces_the_viewers_and_private_hides_it_again(db, people):
    a, b = people["buyer_a"], people["buyer_b"]
    await db.save_artist_profile(people["artist"], PROFILE, "invite", [a], at=NOW)
    await db.save_artist_profile(people["artist"], PROFILE, "invite", [b], at=NOW + 1)
    assert await db.artist_profile(b, people["artist"])
    with pytest.raises(NotYours):
        await db.artist_profile(a, people["artist"])
    assert [r["viewer_npub"] for r in db._neon.rows("taskbooth_artist_viewers")] == [b]

    await db.save_artist_profile(people["artist"], PROFILE, "private", [b], at=NOW + 2)
    with pytest.raises(NotYours):
        await db.artist_profile(b, people["artist"])
    assert (await db.artist_profile(people["artist"], people["artist"]))["viewers"] == [b]


async def test_an_empty_profile_is_open_with_nothing_listed(db, people):
    await db.save_artist_profile(people["artist"], {}, at=NOW)
    own = await db.artist_profile(people["artist"], people["artist"])
    assert own["availability"] == {"status": "open", "next_open_at": 0, "note": ""}
    assert own["disciplines"] == own["rate_card"] == own["portfolio"] == []


@pytest.mark.parametrize(("change", "refusal"), [
    ({"disciplines": [f"tag{i}" for i in range(9)]}, "at most 8 disciplines"),
    ({"rate_card": [{"label": "Sitting", "unit": "week", "sats": 1}]}, "unit is one of"),
    ({"rate_card": [{"label": "Sitting", "unit": "hour", "sats": 0}]}, "rate in sats"),
    ({"rate_card": [{"label": "Sitting", "unit": "hour", "sats": 1, "fiat": 5}]}, "no field fiat"),
    ({"availability": {"status": "busy"}}, "Availability is one of"),
    ({"portfolio": [{"title": "Me", "url": "http://example.org"}]}, "https:// address"),
    ({"portfolio": [{"title": "Me"}]}, "portfolio link is required"),
    ({"headline": "x" * 121}, "headline is longer than 120"),
])
async def test_a_bad_field_is_refused_and_nothing_is_kept(db, people, change, refusal):
    with pytest.raises(ValueError, match=refusal):
        await db.save_artist_profile(people["artist"], PROFILE | change, at=NOW)
    assert db._neon.rows("taskbooth_artist_profiles") == []


async def test_the_spec_url_is_still_checked_the_same_way():
    from taskbooth_mcp.store import checked_https
    assert checked_https("", "spec URL") == ""
    with pytest.raises(ValueError, match="The spec URL must be an https:// address."):
        checked_https("https://example.org/a b", "spec URL")


# ---------------------------------------------------------------------------
# Through the tools
# ---------------------------------------------------------------------------


async def test_through_the_tools_a_viewer_reads_it_and_a_stranger_is_refused_and_refunded(billing, queue):  # noqa: F811
    artist, viewer = CHILD, PARENT
    saved = await call("save_artist_profile", headline="Chores done properly", disciplines=["tidying"],
                       listing="invite", viewers=[viewer], npub=artist)
    assert saved == {"ok": True}
    own = (await call("get_artist_profile", npub=artist))["profile"]
    assert own["headline"] == "Chores done properly" and own["viewers"] == [viewer]
    seen = (await call("get_artist_profile", of_npub=artist, npub=viewer))["profile"]
    assert seen["disciplines"] == ["tidying"] and "viewers" not in seen

    before = billing["rollback"]
    for other in (STRANGER, OTHER_PARENT):
        refused = await call("get_artist_profile", of_npub=artist, npub=other)
        assert HIDDEN in str(refused)
    assert billing["rollback"] == before + 2
    assert (await call("get_artist_profile", npub=STRANGER))["profile"] is None
