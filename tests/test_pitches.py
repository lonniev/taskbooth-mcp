"""Pitches: an artist offers a client a commission, and the client may post it for that artist alone."""

import time

from fastmcp import Client

from taskbooth_mcp import server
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
