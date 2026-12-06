"""Pitches: an artist offers a client a commission, and the client may post it for that artist alone."""

import time

import pytest
from fastmcp import Client
from pynostr.key import PrivateKey
from tollbooth.vault_encryption import VaultCipher

from taskbooth_mcp import pitches, server
from taskbooth_mcp.lifecycle import Action
from taskbooth_mcp.store import NotYours, TaskStore, _whole
from tests.sqlite_neon import SqliteNeon
from tests.test_tools import CHILD, PARENT, RUBRIC, SIBLING, billing, call, queue  # noqa: F401 (fixtures)

DAY = 86_400


# ---------------------------------------------------------------------------
# post_task, pinned as it stands before a pitch can be named
# ---------------------------------------------------------------------------


async def test_post_task_keeps_the_audience_it_is_given_sorted_and_once(billing, queue):  # noqa: F811
    r = await call("post_task", title="Clean your room", rubric=RUBRIC, audience=[SIBLING, CHILD, SIBLING],
                   needed_by=int(time.time()) + 2 * DAY, npub=PARENT)
    assert r["ok"]
    assert r["task"]["audience"] == sorted({CHILD, SIBLING})
    assert r["task"]["purchaser"] == PARENT
    assert r["task"]["standing"] == "posted"
    assert (billing["debit"], billing["rollback"]) == (1, 0)


async def test_post_task_refused_keeps_nothing_and_refunds(billing, queue):  # noqa: F811
    r = await call("post_task", title="Clean your room", rubric=RUBRIC, audience=[],
                   needed_by=int(time.time()) + 2 * DAY, npub=PARENT)
    assert not r.get("ok")
    assert queue._neon.rows("taskbooth_tasks") == []
    assert billing["rollback"] == 1


async def test_post_task_takes_the_parameters_it_always_has():
    async with Client(server.mcp) as c:
        tool = next(t for t in await c.list_tools() if t.name == "taskbooth_post_task")
    assert {"title", "rubric", "audience", "needed_by", "description", "earliest_start", "every_days",
            "tie_breaker", "assessors", "org_id", "project_id", "signature", "late", "deposit_pct", "cover",
            "milestones", "site", "npub"} <= set(tool.input_schema["properties"])
    assert set(tool.input_schema["required"]) == {"title", "rubric", "audience", "needed_by"}


# ---------------------------------------------------------------------------
# The rules, as pure functions
# ---------------------------------------------------------------------------

NOW = 1_800_000_000
HIDDEN = "No pitch with that id is yours to see."
PROPOSAL = {
    "title": "A portrait of your grandmother",
    "brief": "From two sittings and the photographs you have.",
    "deliverables": ["One oil portrait, 40 x 50 cm"],
    "rubric": {"grades": [{"name": "Accepted", "sats": 900_000}, {"name": "Not accepted", "sats": 0}]},
    "deposit_pct": 20,
    "needed_by": NOW + 60 * DAY,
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
    return {"artist": _npub(), "client": _npub(), "client_b": _npub(), "stranger": _npub()}


def test_a_sent_pitch_past_its_time_reads_as_expired_and_nothing_else_does():
    assert pitches.state_of("sent", NOW, NOW) == "expired"
    assert pitches.state_of("sent", NOW + 1, NOW) == "sent"
    assert pitches.state_of("accepted", NOW, NOW + DAY) == "accepted"


def test_a_pitch_stays_open_30_days_unless_set_within_90():
    assert pitches.checked_expiry(0, NOW, whole=_whole) == NOW + 30 * DAY
    assert pitches.checked_expiry(NOW + 90 * DAY, NOW, whole=_whole) == NOW + 90 * DAY
    for bad in (NOW, NOW + 90 * DAY + 1, "soon"):
        with pytest.raises(ValueError, match="expiry time"):
            pitches.checked_expiry(bad, NOW, whole=_whole)


def test_a_commission_from_a_pitch_is_for_its_artist_alone():
    assert pitches.audience_for([], "npub1a") == ["npub1a"]
    assert pitches.audience_for(["npub1a"], "npub1a") == ["npub1a"]
    for bad in (["npub1b"], ["npub1a", "npub1b"]):
        with pytest.raises(ValueError, match="artist who sent it alone"):
            pitches.audience_for(bad, "npub1a")


# ---------------------------------------------------------------------------
# Sending and reading
# ---------------------------------------------------------------------------


async def test_only_the_artist_and_the_client_read_a_pitch_and_it_is_sealed(db, people):
    pid = await db.send_pitch(people["artist"], people["client"], PROPOSAL, "I loved the photographs.", at=NOW)
    for who in ("artist", "client"):
        p = await db.pitch(people[who], pid, at=NOW)
        assert (p["artist"], p["client"], p["state"], p["task_id"]) == (people["artist"], people["client"], "sent", "")
        assert p["expires_at"] == NOW + 30 * DAY
        assert p["proposal"]["rubric"]["grades"][0] == {"name": "Accepted", "sats": 900_000, "criteria": ""}
        assert p["message"] == "I loved the photographs."
    for who in ("stranger", "client_b"):
        with pytest.raises(NotYours, match=HIDDEN):
            await db.pitch(people[who], pid, at=NOW)
    with pytest.raises(NotYours, match=HIDDEN):
        await db.pitch(people["client"], "no-such-pitch", at=NOW)
    [row] = db._neon.rows("taskbooth_pitches")
    assert "photographs" not in row["data_enc"] and "grandmother" not in row["data_enc"]
    assert {"taskbooth_pitches"} <= db._neon.tables()


async def test_nobody_pitches_to_themselves(db, people):
    with pytest.raises(ValueError, match="cannot pitch to yourself"):
        await db.send_pitch(people["artist"], people["artist"], PROPOSAL, at=NOW)
    assert db._neon.rows("taskbooth_pitches") == []


@pytest.mark.parametrize("change, words", [
    ({"title": ""}, "title is required"),
    ({"rubric": None}, "rubric"),
    ({"deposit_pct": 95}, "deposit percentage"),
    ({"deliverables": "a portrait"}, "deliverables"),
    ({"price": 5}, "no field price"),
])
async def test_a_proposal_is_refused_as_a_post_would_be_and_nothing_is_kept(db, people, change, words):
    with pytest.raises(ValueError, match=words):
        await db.send_pitch(people["artist"], people["client"], PROPOSAL | change, at=NOW)
    assert db._neon.rows("taskbooth_pitches") == []


async def test_at_most_three_open_to_one_client(db, people):
    sent = [await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW + i) for i in range(3)]
    with pytest.raises(ValueError, match="3 pitches open to this client"):
        await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW + 3)
    assert await db.send_pitch(people["artist"], people["client_b"], PROPOSAL, at=NOW + 3)
    await db.withdraw_pitch(people["artist"], sent[0], at=NOW + 4)
    assert await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW + 5)
    # One that ran out no longer counts.
    later = NOW + 31 * DAY
    assert await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=later)


async def test_each_client_lists_only_the_pitches_sent_to_them(db, people):
    a = await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW)
    b = await db.send_pitch(people["artist"], people["client_b"], PROPOSAL | {"title": "A mural"}, at=NOW + 1)
    assert [p["pitch_id"] for p in await db.pitches_of(people["artist"], "sent", at=NOW + 2)] == [b, a]
    assert [p["pitch_id"] for p in await db.pitches_of(people["client"], "received", at=NOW + 2)] == [a]
    assert [p["pitch_id"] for p in await db.pitches_of(people["client_b"], at=NOW + 2)] == [b]
    assert await db.pitches_of(people["client"], "sent", at=NOW + 2) == []
    assert await db.pitches_of(people["stranger"], at=NOW + 2) == []
    await db.decline_pitch(people["client"], a, at=NOW + 3)
    assert [p["pitch_id"] for p in await db.pitches_of(people["artist"], state="declined", at=NOW + 4)] == [a]
    assert [p["pitch_id"] for p in await db.pitches_of(people["artist"], state="expired", at=NOW + 31 * DAY)] == [b]
    with pytest.raises(ValueError, match="role"):
        await db.pitches_of(people["artist"], "mine")
    with pytest.raises(ValueError, match="state is one of"):
        await db.pitches_of(people["artist"], state="open")


# ---------------------------------------------------------------------------
# Revising, withdrawing and declining
# ---------------------------------------------------------------------------


async def test_the_artist_revises_an_open_pitch_and_what_is_left_out_stays(db, people):
    pid = await db.send_pitch(people["artist"], people["client"], PROPOSAL, "First note", at=NOW)
    p = await db.revise_pitch(people["artist"], pid, message="Second note", expires_at=NOW + 10 * DAY, at=NOW + 1)
    assert (p["message"], p["proposal"]["title"], p["expires_at"], p["updated_at"]) == (
        "Second note", PROPOSAL["title"], NOW + 10 * DAY, NOW + 1)
    p = await db.revise_pitch(people["artist"], pid, proposal=PROPOSAL | {"deposit_pct": 0}, at=NOW + 2)
    assert (p["message"], p["proposal"]["deposit_pct"], p["state"]) == ("Second note", 0, "sent")
    with pytest.raises(ValueError, match="pitch's artist"):
        await db.revise_pitch(people["client"], pid, message="Not mine to change", at=NOW + 3)
    with pytest.raises(NotYours):
        await db.revise_pitch(people["stranger"], pid, message="x", at=NOW + 3)


async def test_the_client_declines_with_a_reason_the_artist_reads_and_then_it_is_settled(db, people):
    pid = await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW)
    with pytest.raises(ValueError, match="pitch's client"):
        await db.decline_pitch(people["artist"], pid, at=NOW + 1)
    p = await db.decline_pitch(people["client"], pid, "We chose watercolour.", at=NOW + 1)
    assert (p["state"], p["reason"]) == ("declined", "We chose watercolour.")
    assert (await db.pitch(people["artist"], pid, at=NOW + 2))["reason"] == "We chose watercolour."
    for settle in (db.withdraw_pitch(people["artist"], pid, at=NOW + 2),
                   db.revise_pitch(people["artist"], pid, message="Please?", at=NOW + 2),
                   db.decline_pitch(people["client"], pid, at=NOW + 2)):
        with pytest.raises(ValueError, match="That pitch is declined"):
            await settle


async def test_only_the_artist_withdraws_and_an_expired_pitch_cannot_change(db, people):
    pid = await db.send_pitch(people["artist"], people["client"], PROPOSAL, expires_at=NOW + DAY, at=NOW)
    with pytest.raises(ValueError, match="pitch's artist"):
        await db.withdraw_pitch(people["client"], pid, at=NOW + 1)
    with pytest.raises(ValueError, match="That pitch is expired"):
        await db.withdraw_pitch(people["artist"], pid, at=NOW + DAY)
    gone = await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW)
    assert (await db.withdraw_pitch(people["artist"], gone, at=NOW + 1))["state"] == "withdrawn"


async def test_a_pitch_declined_while_the_artist_withdraws_stays_declined(db, people, monkeypatch):
    pid = await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW)
    stale = await db.pitch(people["artist"], pid, at=NOW)
    await db.decline_pitch(people["client"], pid, at=NOW + 1)
    read = db.pitch

    async def read_stale_once(npub, pitch_id, at=None):
        monkeypatch.setattr(db, "pitch", read)
        return stale
    monkeypatch.setattr(db, "pitch", read_stale_once)
    with pytest.raises(ValueError, match="changed just now"):
        await db.withdraw_pitch(people["artist"], pid, at=NOW + 2)
    assert (await db.pitch(people["artist"], pid, at=NOW + 3))["state"] == "declined"


# ---------------------------------------------------------------------------
# Posting a commission from a pitch
# ---------------------------------------------------------------------------


async def _post_from(db, client, pid, at, **over):
    args = {"title": PROPOSAL["title"], "rubric": PROPOSAL["rubric"], "audience": [],
            "needed_by": PROPOSAL["needed_by"], "pitch_id": pid, "at": at} | over
    return await db.post(client, **args)


async def test_posting_from_a_pitch_is_for_the_artist_alone_and_accepts_it(db, people):
    pid = await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW)
    task_id = await _post_from(db, people["client"], pid, NOW + 1)
    task = await db.get(people["client"], task_id, at=NOW + 1)
    assert (task["audience"], task["pitch_id"]) == ([people["artist"]], pid)
    p = await db.pitch(people["artist"], pid, at=NOW + 2)
    assert (p["state"], p["task_id"], p["updated_at"]) == ("accepted", task_id, NOW + 1)
    await db.act(people["artist"], task_id, Action.CLAIM, at=NOW + 3)
    assert (await db.get(people["client"], task_id, at=NOW + 3))["performer"] == people["artist"]
    with pytest.raises(ValueError, match="That pitch is accepted"):
        await _post_from(db, people["client"], pid, NOW + 4)
    with pytest.raises(ValueError, match="That pitch is accepted"):
        await db.withdraw_pitch(people["artist"], pid, at=NOW + 4)
    assert len(db._neon.rows("taskbooth_tasks")) == 1


async def test_naming_anyone_else_or_posting_someone_elses_pitch_keeps_nothing(db, people):
    pid = await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW)
    with pytest.raises(ValueError, match="artist who sent it alone"):
        await _post_from(db, people["client"], pid, NOW + 1, audience=[people["artist"], people["stranger"]])
    with pytest.raises(ValueError, match="Only the client a pitch was sent to"):
        await _post_from(db, people["artist"], pid, NOW + 1)
    for other in ("client_b", "stranger"):
        with pytest.raises(ValueError, match=HIDDEN):
            await _post_from(db, people[other], pid, NOW + 1)
    with pytest.raises(ValueError, match="needed-by time must be in the future"):
        await _post_from(db, people["client"], pid, NOW + 1, needed_by=NOW)
    assert db._neon.rows("taskbooth_tasks") == []
    assert (await db.pitch(people["client"], pid, at=NOW + 2))["state"] == "sent"


async def test_a_declined_or_expired_pitch_cannot_be_posted_from(db, people):
    declined = await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW)
    await db.decline_pitch(people["client"], declined, at=NOW + 1)
    with pytest.raises(ValueError, match="That pitch is declined"):
        await _post_from(db, people["client"], declined, NOW + 2)
    short = await db.send_pitch(people["artist"], people["client"], PROPOSAL, expires_at=NOW + DAY, at=NOW)
    with pytest.raises(ValueError, match="That pitch is expired"):
        await _post_from(db, people["client"], short, NOW + DAY)
    assert db._neon.rows("taskbooth_tasks") == []


async def test_a_pitch_withdrawn_while_the_client_posts_is_not_accepted_and_nothing_is_kept(db, people, monkeypatch):
    pid = await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW)
    read = db._pitch_to_accept

    async def read_then_withdrawn(client, pitch_id, at):
        found = await read(client, pitch_id, at)
        await db.withdraw_pitch(people["artist"], pitch_id, at=at)
        return found
    monkeypatch.setattr(db, "_pitch_to_accept", read_then_withdrawn)
    with pytest.raises(ValueError, match="changed as you posted"):
        await _post_from(db, people["client"], pid, NOW + 1)
    assert db._neon.rows("taskbooth_tasks") == []
    assert (await db.pitch(people["client"], pid, at=NOW + 2))["state"] == "withdrawn"


async def test_a_task_that_cannot_be_written_leaves_the_pitch_open(db, people, monkeypatch):
    pid = await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW)

    async def broken(**kw):
        raise RuntimeError("the database went away")
    monkeypatch.setattr(db, "_insert", broken)
    with pytest.raises(RuntimeError):
        await _post_from(db, people["client"], pid, NOW + 1)
    p = await db.pitch(people["client"], pid, at=NOW + 2)
    assert (p["state"], p["task_id"]) == ("sent", "")


# ---------------------------------------------------------------------------
# A pitched client may read the artist's invite-only profile
# ---------------------------------------------------------------------------

PROFILE = {"headline": "Portraits in oil"}


async def test_a_client_pitched_to_reads_an_invite_only_profile_never_a_private_one(db, people):
    await db.save_artist_profile(people["artist"], PROFILE, listing="invite", viewers=[], at=NOW)
    await db.send_pitch(people["artist"], people["client"], PROPOSAL, at=NOW)
    seen = await db.artist_profile(people["client"], people["artist"])
    assert seen["headline"] == "Portraits in oil" and "viewers" not in seen
    with pytest.raises(NotYours):
        await db.artist_profile(people["client_b"], people["artist"])
    assert (await db.artist_profile(people["artist"], people["artist"]))["viewers"] == []
    await db.save_artist_profile(people["artist"], PROFILE, listing="private", at=NOW + 1)
    with pytest.raises(NotYours):
        await db.artist_profile(people["client"], people["artist"])


# ---------------------------------------------------------------------------
# Through the tools
# ---------------------------------------------------------------------------


async def test_through_the_tools_a_pitch_becomes_the_artists_commission(billing, queue):  # noqa: F811
    proposal = PROPOSAL | {"needed_by": int(time.time()) + 60 * DAY}
    sent = await call("send_pitch", client_npub=PARENT, proposal=proposal, message="Hello", npub=CHILD)
    assert sent["ok"] and sent["pitch"]["state"] == "sent"
    pid = sent["pitch"]["pitch_id"]
    assert [p["pitch_id"] for p in (await call("list_pitches", role="received", npub=PARENT))["pitches"]] == [pid]
    before = billing["rollback"]
    assert not (await call("get_pitch", pitch_id=pid, npub=SIBLING)).get("ok")
    assert not (await call("send_pitch", client_npub=CHILD, proposal=proposal, npub=CHILD)).get("ok")
    assert billing["rollback"] == before + 2
    posted = await call("post_task", title=proposal["title"], rubric=proposal["rubric"], audience=[],
                        needed_by=proposal["needed_by"], pitch_id=pid, npub=PARENT)
    assert posted["ok"] and posted["task"]["audience"] == [CHILD]
    got = await call("get_pitch", pitch_id=pid, npub=CHILD)
    assert (got["pitch"]["state"], got["pitch"]["task_id"]) == ("accepted", posted["task"]["task_id"])
    again = await call("send_pitch", client_npub=PARENT, proposal=proposal, npub=CHILD)
    revised = await call("revise_pitch", pitch_id=again["pitch"]["pitch_id"], message="Updated", npub=CHILD)
    assert revised["pitch"]["message"] == "Updated"
    declined = await call("decline_pitch", pitch_id=again["pitch"]["pitch_id"], reason="Not now", npub=PARENT)
    assert declined["pitch"]["state"] == "declined"
    third = await call("send_pitch", client_npub=PARENT, proposal=proposal, npub=CHILD)
    assert (await call("withdraw_pitch", pitch_id=third["pitch"]["pitch_id"], npub=CHILD))["pitch"]["state"] == "withdrawn"
