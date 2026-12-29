# ruff: noqa: F811 — the fixtures are imported, then named as test arguments
"""Opaque refs on a task, receipts of confirmed payments, and the composition skill."""

from __future__ import annotations

import pathlib
import time

import pytest
from fastmcp import Client

from taskbooth_mcp import catalog, payout, server
from taskbooth_mcp.agreement import offer_statement
from taskbooth_mcp.lifecycle import Action
from taskbooth_mcp.store import checked_ref, checked_refs, receipts_of
from tests.invoices import make_invoice
from tests.test_store import DAY, NOW, RUBRIC, _post, family  # noqa: F401
from tests.test_store import queue as store_queue  # noqa: F401
from tests.test_tools import (  # noqa: F401
    CHILD,
    OTHER_PARENT,
    PARENT,
    SIBLING,
    STRANGER,
    billing,
    call,
    post,
    queue,
    wallets,
)

ASSET = "folio://office/office-1/asset/asset-9"
OTHER_ASSET = "folio://office/office-1/asset/asset-8"
HTTPS_REF = "https://records.example/asset/9"


# ---------------------------------------------------------------------------
# URI checks: a scheme is required; nothing is interpreted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("uri", [ASSET, HTTPS_REF, "urn:isbn:0451450523", "nostr:npub1example"])
def test_a_uri_with_a_scheme_is_kept_as_given(uri):
    assert checked_ref(uri) == uri


def test_an_empty_reference_is_refused():
    with pytest.raises(ValueError, match="required"):
        checked_ref("")


@pytest.mark.parametrize("uri", ["not-a-uri", "has space://x", "/office/1", "://no-scheme"])
def test_what_is_not_a_uri_is_refused(uri):
    with pytest.raises(ValueError, match="URI"):
        checked_ref(uri)


def test_refs_are_a_short_list_of_distinct_uris():
    assert checked_refs(None) == []
    assert checked_refs([ASSET, HTTPS_REF]) == [ASSET, HTTPS_REF]
    with pytest.raises(ValueError, match="twice"):
        checked_refs([ASSET, ASSET])
    with pytest.raises(ValueError, match="at most"):
        checked_refs([f"folio://office/o/asset/{i}" for i in range(21)])


# ---------------------------------------------------------------------------
# Stored with the task, returned whole, filtered without losing a page
# ---------------------------------------------------------------------------


async def test_refs_are_stored_with_the_task_and_come_back_on_get(queue, billing, wallets):
    task = await post(refs=[ASSET, HTTPS_REF])
    seen = (await call("get_task", task_id=task, npub=PARENT))["task"]
    assert seen["refs"] == [ASSET, HTTPS_REF]
    listed = await call("list_tasks", npub=CHILD)
    assert listed["tasks"][0]["refs"] == [ASSET, HTTPS_REF]


async def test_a_task_posted_with_no_refs_reads_as_an_empty_list(queue, billing, wallets):
    task = await post()
    assert (await call("get_task", task_id=task, npub=PARENT))["task"]["refs"] == []


async def test_a_ref_that_is_not_a_uri_is_refused_and_nothing_is_kept(queue, billing, wallets):
    refused = await call("post_task", title="Restore the clock", rubric={
        "grades": [{"name": "Done", "sats": 1000}, {"name": "Not done", "sats": 0}],
    }, audience=[CHILD], needed_by=int(time.time()) + 86_400, refs=["the walnut clock"], npub=PARENT)
    assert not refused["success"] and "URI" in refused["error"]
    assert (await call("list_tasks", npub=PARENT))["tasks"] == []


async def test_refs_may_be_changed_until_someone_claims_the_task(queue, billing, wallets):
    task = await post(refs=[ASSET])
    edited = await call("edit_task", task_id=task, refs=[OTHER_ASSET], npub=PARENT)
    assert edited["task"]["refs"] == [OTHER_ASSET]
    await call("claim_task", task_id=task, npub=CHILD)
    refused = await call("edit_task", task_id=task, refs=[ASSET], npub=PARENT)
    assert not refused["success"]
    assert (await call("get_task", task_id=task, npub=PARENT))["task"]["refs"] == [OTHER_ASSET]


async def test_list_tasks_keeps_only_the_ref_and_still_pages(queue, billing, wallets):
    wanted = [await post(title=f"On the asset {n}", refs=[ASSET]) for n in range(3)]
    other = await post(title="On another asset", refs=[OTHER_ASSET])
    plain = await post(title="No refs")

    all_mine = await call("list_tasks", npub=PARENT)
    assert all_mine["total"] == 5 and {t["task_id"] for t in all_mine["tasks"]} == {*wanted, other, plain}

    filtered = await call("list_tasks", ref=ASSET, npub=PARENT)
    assert filtered["total"] == 3
    assert {t["task_id"] for t in filtered["tasks"]} == set(wanted)
    assert all(ASSET in t["refs"] for t in filtered["tasks"])

    first = await call("list_tasks", ref=ASSET, limit=2, offset=0, npub=PARENT)
    second = await call("list_tasks", ref=ASSET, limit=2, offset=2, npub=PARENT)
    assert first["total"] == second["total"] == 3
    assert first["limit"] == 2 and first["offset"] == 0
    assert len(first["tasks"]) == 2 and len(second["tasks"]) == 1
    assert {t["task_id"] for t in first["tasks"] + second["tasks"]} == set(wanted)
    assert not {t["task_id"] for t in first["tasks"]} & {t["task_id"] for t in second["tasks"]}

    bad = await call("list_tasks", ref="not-a-uri", npub=PARENT)
    assert not bad["success"] and "URI" in bad["error"]


async def test_refs_are_named_on_the_offer_and_copied_to_the_next_occurrence(store_queue, family):
    _, db = store_queue
    task = await _post(db, family, refs=[ASSET], every_days=7)
    assert f"Ref: {ASSET}" in offer_statement(await db._load(task))
    await db.act(family["child"], task, Action.CLAIM, at=NOW + 10)
    await db.act(family["child"], task, Action.MARK_DONE, at=NOW + 20)
    later = [t for t in await db.tasks_of(family["parent"], at=NOW + 20) if t["task_id"] != task]
    assert len(later) == 1 and later[0]["refs"] == [ASSET]


async def test_refs_are_never_stored_in_the_clear(store_queue, family):
    neon, db = store_queue
    await _post(db, family, refs=[ASSET])
    dump = repr([neon.rows(t) for t in neon.tables()])
    assert ASSET not in dump
    assert "office-1" not in dump


# ---------------------------------------------------------------------------
# Receipts: confirmed payments, same access as get_task
# ---------------------------------------------------------------------------


RECEIPT_KEYS = {"kind", "sats", "payment_hash", "paid_at", "payer", "payee", "refs", "cover_page_ip_option"}


async def test_receipts_name_the_deposit_and_the_award(queue, billing, wallets):
    needed = int(time.time()) + 14 * 86_400
    task = await post(
        refs=[ASSET], deposit_pct=20, needed_by=needed,
        milestones=[{"name": "Halfway", "due_at": int(time.time()) + 7 * 86_400, "pct": 30}],
    )
    await call("claim_task", task_id=task, npub=CHILD)
    empty = await call("task_receipts", task_id=task, npub=PARENT)
    assert empty["ok"] and empty["receipts"] == []

    deposit = (await call("request_deposit", task_id=task, npub=PARENT))["deposit"]
    await call("confirm_deposit", task_id=task, npub=CHILD)
    after_deposit = (await call("task_receipts", task_id=task, npub=CHILD))["receipts"]
    assert [r["kind"] for r in after_deposit] == ["deposit"]
    assert after_deposit[0]["payment_hash"] == deposit["payment_hash"]
    assert after_deposit[0]["sats"] == 400  # 20% of Spotless's 2000

    # A milestone falls due on its date; this one is still ahead, so it is not a receipt yet.
    early = await call("request_milestone", task_id=task, index=0, npub=PARENT)
    assert not early["success"]

    await call("mark_done", task_id=task, npub=CHILD)
    await call("assess_task", task_id=task, grade="Spotless", npub=PARENT)
    award = (await call("request_payout", task_id=task, npub=PARENT))["payout"]
    await call("confirm_paid", task_id=task, npub=CHILD)

    receipts = (await call("task_receipts", task_id=task, npub=PARENT))["receipts"]
    assert [r["kind"] for r in receipts] == ["deposit", "award"]
    assert set(receipts[0]) == RECEIPT_KEYS
    for receipt in receipts:
        assert receipt["payer"] == PARENT and receipt["payee"] == CHILD
        assert receipt["refs"] == [ASSET]
        assert receipt["cover_page_ip_option"] == ""
        assert receipt["paid_at"]
    assert receipts[1]["payment_hash"] == award["payment_hash"]
    assert receipts[1]["sats"] == award["sats"]


async def test_a_paid_milestone_is_a_receipt(store_queue, family):
    _, db = store_queue
    task = await db.post(
        family["parent"], title="Portrait", rubric=RUBRIC, audience=[family["child"]],
        needed_by=NOW + 30 * DAY, deposit_pct=10, refs=[ASSET],
        milestones=[{"name": "Halfway", "due_at": NOW + 10 * DAY, "pct": 20}],
        at=NOW,
    )
    await db.act(family["child"], task, Action.CLAIM, at=NOW + 10)

    async def resolve_deposit(address, sats):
        return make_invoice(sats, created_at=NOW + 20)

    async def resolve_milestone(address, sats):
        return make_invoice(sats, created_at=NOW + 10 * DAY)

    claimed = await db.advance_task(family["parent"], task, None, at=NOW + 20)
    deposit = await payout.advance_invoice(db, claimed, None, address="artist@wallet.example",
                                           requested_by=family["parent"], at=NOW + 20, resolve=resolve_deposit)
    await db.confirm_advance(family["child"], task, None, at=NOW + 30)

    claimed = await db.advance_task(family["parent"], task, 0, at=NOW + 10 * DAY)
    milestone = await payout.advance_invoice(db, claimed, 0, address="artist@wallet.example",
                                             requested_by=family["parent"], at=NOW + 10 * DAY,
                                             resolve=resolve_milestone)
    await db.confirm_advance(family["child"], task, 0, at=NOW + 10 * DAY + 60)

    receipts = await db.receipts(family["parent"], task, at=NOW + 10 * DAY + 60)
    assert [r["kind"] for r in receipts] == ["deposit", "milestone"]
    assert receipts[0]["payment_hash"] == deposit["payment_hash"]
    assert receipts[1]["payment_hash"] == milestone["payment_hash"]
    assert receipts[1]["sats"] == 400  # 20% of 2000
    assert receipts[0]["cover_page_ip_option"] == ""
    assert receipts[0]["refs"] == [ASSET]


async def test_receipts_follow_the_same_access_rules_as_get_task(queue, billing, wallets):
    task = await post(refs=[ASSET])
    for who in (PARENT, CHILD, SIBLING, OTHER_PARENT):
        seen = await call("get_task", task_id=task, npub=who)
        receipts = await call("task_receipts", task_id=task, npub=who)
        assert seen["ok"] and receipts["ok"] and receipts["receipts"] == [], who

    refused_get = await call("get_task", task_id=task, npub=STRANGER)
    refused_receipts = await call("task_receipts", task_id=task, npub=STRANGER)
    assert not refused_get["success"] and "yours to see" in refused_get["error"]
    assert not refused_receipts["success"] and "yours to see" in refused_receipts["error"]

    await call("claim_task", task_id=task, npub=CHILD)
    # The sibling was in the audience; once claimed, the task is no longer theirs to see.
    assert not (await call("get_task", task_id=task, npub=SIBLING))["success"]
    assert not (await call("task_receipts", task_id=task, npub=SIBLING))["success"]
    assert (await call("task_receipts", task_id=task, npub=CHILD))["ok"]


def test_receipts_of_leaves_unpaid_invoices_out():
    task = {
        "purchaser": "npub1payer", "performer": "npub1payee", "refs": [ASSET],
        "cover": {"ip_option": "worker_keeps"},
        "deposit": {"sats": 100, "payment_hash": "aa" * 32, "paid_at": 10},
        "milestones": [{"sats": 200, "payment_hash": "bb" * 32}],
    }
    unpaid_award = {"sats": 300, "payment_hash": "cc" * 32, "paid_at": None}
    receipts = receipts_of(task, unpaid_award)
    assert [r["kind"] for r in receipts] == ["deposit"]
    paid = receipts_of(task, {**unpaid_award, "paid_at": 20})
    assert [r["kind"] for r in paid] == ["deposit", "award"]
    assert paid[1]["cover_page_ip_option"] == "worker_keeps"


# ---------------------------------------------------------------------------
# The composition skill, as a resource and a prompt
# ---------------------------------------------------------------------------


async def test_the_composition_skill_is_served_as_a_resource_and_a_prompt():
    skill = catalog.get_skill("commission-referenced-asset")
    assert skill["uri"] == "skill://commission-referenced-asset/SKILL.md"
    body = skill["body"]
    for name in (
        "taskbooth_post_task", "taskbooth_edit_task", "taskbooth_get_task", "taskbooth_list_tasks",
        "taskbooth_task_receipts", "taskbooth_claim_task", "taskbooth_mark_done", "taskbooth_assess_task",
        "taskbooth_request_deposit", "taskbooth_confirm_deposit", "taskbooth_request_milestone",
        "taskbooth_confirm_milestone", "taskbooth_request_payout", "taskbooth_confirm_paid",
        "foliosteward_get_asset", "foliosteward_save_work_order", "foliosteward_list_work_orders",
    ):
        assert name in body, name
    assert "foliosteward_record_vendor_payment" not in body

    async with Client(server.mcp) as client:
        resources = await client.list_resources()
        uris = {str(r.uri) for r in resources}
        assert "skill://commission-referenced-asset/SKILL.md" in uris
        read = await client.read_resource("skill://commission-referenced-asset/SKILL.md")
        text = read[0].text if isinstance(read, list) else read.contents[0].content
        assert "taskbooth_task_receipts" in text
        prompts = {p.name for p in await client.list_prompts()}
        assert "commission_referenced_asset" in prompts
        prompt = await client.get_prompt("commission_referenced_asset")
        spoken = prompt.messages[0].content
        spoken_text = spoken.text if hasattr(spoken, "text") else str(spoken)
        assert "taskbooth_post_task" in spoken_text
        tools = {t.name for t in await client.list_tools()}
        assert "taskbooth_task_receipts" in tools
        assert all(n.startswith("taskbooth_") for n in tools)


def test_taskbooth_python_does_not_interpret_folio_uris():
    """Refs stay opaque: no FolioSteward-specific parsing lives in this Operator."""
    root = pathlib.Path(__file__).resolve().parents[1] / "src" / "taskbooth_mcp"
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "foliosteward" not in text.lower(), path
        assert 'startswith("folio' not in text and "startswith('folio" not in text, path
        assert "scheme == \"folio\"" not in text and "scheme == 'folio'" not in text, path
