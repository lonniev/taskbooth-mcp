"""Task Booth — work posted with a signed rubric, paid in sats after it is graded.

A purchaser posts a task with a rubric: the grades, and the sats each grade earns.
A performer (a person or an agent, any npub) claims it, does it, and marks it done.
The purchaser checks the work in the real world and picks a grade. The sats go
from the purchaser's own wallet to the performer's, and this Operator never holds
them.

This module is the bootstrap: the standard DPYC tools (check_balance,
purchase_credits, Secure Courier, Oracle, pricing, peer grants) come from
``register_standard_tools`` in the tollbooth-dpyc wheel. The Task Booth's own
tools join ``_DOMAIN_TOOLS`` as they are built.

Run locally:
    python -m taskbooth_mcp.server
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from typing import Any

import httpx
from fastmcp import FastMCP
from fastmcp.skills.provider import SkillCatalogProvider
from mcp.types import Icon
from tollbooth import cashu
from tollbooth.credential_templates import CredentialTemplate, FieldSpec
from tollbooth.credential_validators import validate_btcpay_creds
from tollbooth.llm_call import EFFORTS, ask
from tollbooth.lnurl import LnurlResolutionError, resolve_lightning_address
from tollbooth.params import PatronNpub
from tollbooth.properties import PropertySpec, llm_model_property
from tollbooth.runtime import OperatorRuntime, register_standard_tools
from tollbooth.tool_identity import (
    CREATES,
    DELETES,
    READS,
    READS_REMOTE,
    STANDARD_IDENTITIES,
    WRITES,
    WRITES_REMOTE,
    ToolIdentity,
)

from taskbooth_mcp import __version__, catalog, draft, escrow, feed, minttest, payout, price, terms
from taskbooth_mcp import mints as watch
from taskbooth_mcp.agreement import inspection_hash, inspection_statement
from taskbooth_mcp.lifecycle import Action, State
from taskbooth_mcp.store import NotYours, TaskStore, new_id

logger = logging.getLogger(__name__)

#: The Horizon project's own URL. The holder connection's OAuth endpoints live here.
SERVICE_URL = "https://taskbooth-mcp.fastmcp.app"

mcp = FastMCP(
    "taskbooth-mcp",
    version=__version__,
    icons=[Icon(src="https://tollbooth-dpyc.com/dpyc-logo.png", mimeType="image/png")],
    instructions=(
        "Task Booth — work posted with a signed rubric and paid in sats after it "
        "is graded. Monetized via Tollbooth DPYC Bitcoin Lightning micropayments.\n\n"
        "## How it works\n"
        "A purchaser posts a task with a rubric: the grades, and the sats each "
        "grade earns. A performer claims it, does it, and marks it done. The "
        "purchaser checks the work and picks a grade, and the sats go from the "
        "purchaser's own wallet to the performer's. This Operator never holds them.\n\n"
        "## A task, start to finish\n"
        "1. The purchaser calls taskbooth_post_task with a title, a rubric, the npubs "
        "who may claim it (the audience) and a needed-by time.\n"
        "2. A performer in the audience calls taskbooth_claim_task.\n"
        "3. The performer does the work and calls taskbooth_mark_done.\n"
        "4. The purchaser checks the work and calls taskbooth_assess_task with a grade "
        "from the rubric, or taskbooth_reject_task.\n"
        "5. The performer calls taskbooth_accept_assessment, or taskbooth_appeal_assessment "
        "once; the rubric's tie-breaker then calls taskbooth_decide_appeal. The top "
        "grade needs no acceptance.\n"
        "6. The task is now owed. taskbooth_request_payout returns a Lightning invoice "
        "for exactly the grade's sats. The purchaser pays it from any wallet. The invoice "
        "comes from the performer's payout_address (a Lightning address, set with "
        "taskbooth_set_my_property) when they have one. A performer without one makes an "
        "invoice for that amount in their own wallet and passes it as invoice.\n"
        "7. The performer calls taskbooth_confirm_paid when the sats arrive.\n\n"
        "A task posted with deposit_pct asks for that share of its top grade once it is "
        "claimed. taskbooth_request_deposit returns the invoice, the purchaser pays it, and "
        "the performer calls taskbooth_confirm_deposit. The award then pays only what the "
        "grade earns beyond the deposit.\n\n"
        "Milestones are dated part-payments of the top grade, payable from their date: "
        "taskbooth_request_milestone and taskbooth_confirm_milestone work like the deposit's "
        "tools, by milestone index. A cover page (spec link and hash, deliverables, a deemed "
        "grade, IP and confidentiality) puts the job under the MakerMarket Standard Terms, "
        "whose text and hash taskbooth_standard_terms returns. Finished work the purchaser "
        "leaves ungraded past the cover page's deemed-acceptance period is graded at its "
        "deemed grade. Every amount is in sats.\n\n"
        "A task with a cover page is a contract once both parties sign the same offer: "
        "taskbooth_offer_terms shows the statement and its hash. The purchaser signs before "
        "anyone may claim it, and the performer signs before marking it done. An agent with "
        "its own key calls taskbooth_sign_offer as a signed request; anyone else calls "
        "taskbooth_request_offer_signature, replies to the DM, then calls "
        "taskbooth_receive_offer_signature.\n\n"
        "A cover page may name an inspector (inspector_npub), who signs the offer like an "
        "arbiter and, once the work is delivered, gives one signed opinion of it: "
        "taskbooth_inspect_task, or taskbooth_request_inspection_signature then "
        "taskbooth_receive_inspection_signature. The opinion is advice only; it grades "
        "nothing and holds no escrow key. taskbooth_reputation counts what any npub did on "
        "commissions as client, artist, arbiter and inspector.\n\n"
        "An artist keeps a profile with taskbooth_save_artist_profile: a headline, disciplines, "
        "a rate card, availability and portfolio links. Nothing lists it; it is private, or "
        "invite-only for the npubs the artist names. taskbooth_get_artist_profile reads one the "
        "artist lets you read. A client commissions that artist by posting a task with the "
        "artist as its only audience.\n\n"
        "An artist may also pitch one client: taskbooth_send_pitch sends a message and a proposal "
        "(title, brief, deliverables, rubric, deposit, needed-by time), read only by the two of them, "
        "open for 30 days unless set otherwise, at most 3 open to one client. The client accepts by "
        "posting a commission from it, taskbooth_post_task with its pitch_id: that commission is for "
        "the artist alone, and the pitch reads as accepted. Otherwise the client may decline it, and "
        "the artist may revise or withdraw it while it is open. A client pitched to may read the "
        "artist's invite-only profile.\n\n"
        "taskbooth_mint_facts and taskbooth_find_mints report what is known of Cashu escrow mints: "
        "the NUTs each claims, its uptime and reviews on cashumints.space, the Round Robin Auditor's "
        "record, and this Operator's live lock test there. They judge nothing; the reader does. "
        "The Operator runs a live test with taskbooth_mint_test_start and taskbooth_mint_test_sign.\n\n"
        "taskbooth_calendar_publish mints a calendar feed of your tasks for a phone's "
        "calendar app; taskbooth_calendar_list and taskbooth_calendar_revoke manage it.\n\n"
        "taskbooth_list_tasks shows every task you have a part in; taskbooth_get_task "
        "and taskbooth_task_history show one. A task may carry opaque reference URIs "
        "(refs) that name work in another system; taskbooth_list_tasks keeps those "
        "that match a ref, and pages with limit and offset. taskbooth_task_receipts "
        "lists the deposit, milestones and award confirmed paid on a task. A task "
        "past its needed-by time and still unclaimed reads as expired. Times are Unix "
        "seconds. One npub may hold every role on a task, so you can post, claim, "
        "grade and pay yourself to try it.\n\n"
        "The composition skill skill://commission-referenced-asset/SKILL.md, also "
        "served as the prompt commission_referenced_asset, explains commissioning "
        "work on a referenced asset and handing receipts to the owning system of record.\n\n"
        "## Operator onboarding\n"
        "Call taskbooth_get_operator_onboarding_status to check readiness.\n"
        "1. Register with an Authority (provides a Neon database automatically)\n"
        "2. Deliver operator secrets via Secure Courier: btcpay_host, "
        "btcpay_api_key, btcpay_store_id; optionally llm_api_key, so taskbooth_draft_task can "
        "draft a job from an idea. Call taskbooth_request_credential_channel to start.\n\n"
        "## Pricing\n"
        "Tool prices are set by the operator's pricing model. Use "
        "`taskbooth_check_price` to preview and `taskbooth_check_balance` to see your balance."
    ),
)

# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------

# Frozen UUIDs — minted once at tool birth and never changed.
POST_TASK_UUID = "da1fd787-3e7a-48c7-a94c-2809a36be9bb"
LIST_TASKS_UUID = "fdb1f7f9-1695-4d42-9c5f-7baecfcbb7ad"
GET_TASK_UUID = "b1a27481-967e-47c6-9619-04ff80706140"
TASK_HISTORY_UUID = "4f45575d-8223-4a4c-8dea-d452b5c32177"
CLAIM_TASK_UUID = "162db38d-98bc-45d6-bd9d-3487d63ed6df"
RELEASE_CLAIM_UUID = "f5894f1c-098f-4055-bfd7-ad53b98ab068"
WITHDRAW_TASK_UUID = "071c7ff5-f73a-4525-8959-67f0ae703e51"
MARK_DONE_UUID = "bf4363af-1fe5-4d10-b752-89d3705c7e6f"
ASSESS_TASK_UUID = "af1b1232-b336-4e76-86c0-6b74960e778b"
REJECT_TASK_UUID = "47245915-a9f0-408a-9ac9-172620b66e67"
ACCEPT_ASSESSMENT_UUID = "14ccb2e9-08c9-4412-8f73-8a093a71f917"
APPEAL_ASSESSMENT_UUID = "2e7bc8c7-d50a-47c0-9d6f-8fbc282c19f9"
DECIDE_APPEAL_UUID = "6d1ca911-8ca3-4cf2-9474-089256a3fba7"
CLAIM_CAUSE_UUID = "b4c94c22-ed97-49ff-9fcf-eb46e54a59dd"
DECIDE_CAUSE_UUID = "48463091-f4d3-43ba-a0d2-220d93247eb0"
DELEGATE_ASSESSOR_UUID = "fbb5abdb-95dc-4a05-b816-7239271db34c"
REQUEST_PAYOUT_UUID = "5969f5f9-ed64-4b15-ad4a-015d8192b960"
CONFIRM_PAID_UUID = "fc620f48-1061-41ff-8d73-8fb41d627617"
SAVE_RUBRIC_TEMPLATE_UUID = "ab2db4cf-915f-4979-a1b1-26e72abfcfbf"
LIST_RUBRIC_TEMPLATES_UUID = "a9114167-0545-4417-94b8-0458b9c4dbae"
BTC_PRICE_UUID = "1d9f26c9-7883-45b0-b626-9b5e66c38a44"
CALENDAR_PUBLISH_UUID = "d58d1de3-9455-46cf-ad9f-cc63f063e0de"
CALENDAR_FETCH_UUID = "e91b5e42-a7ce-4a07-a7a3-2948f25fb534"
CALENDAR_LIST_UUID = "a2a11111-6c18-4c91-a80e-dd39385321b5"
CALENDAR_REVOKE_UUID = "e0fe233b-2b79-4902-8429-f956b0d766dc"
EDIT_TASK_UUID = "9621461f-699c-4a6d-96c3-7f2c9278a9ba"
NUDGE_TASK_UUID = "d1a006a3-4b43-447c-82e3-97ca2229651f"
REQUEST_DEPOSIT_UUID = "771d7242-dcdd-466b-ba61-f9c06d18a547"
CONFIRM_DEPOSIT_UUID = "118e4115-a77d-4569-9162-e62a81ce6088"
REQUEST_MILESTONE_UUID = "bc0046f7-0c57-4866-ac2f-9850b3adfcce"
CONFIRM_MILESTONE_UUID = "04b1d2a2-9280-468b-935c-06c6593c3b60"
STANDARD_TERMS_UUID = "e9653c73-6503-45af-a0b5-1e336ebe7660"
OFFER_TERMS_UUID = "ede94cef-da9f-43c8-818d-0cccffdfb9fe"
SIGN_OFFER_UUID = "ebb9aa17-2ab9-4e30-b19a-2adae5524231"
REQUEST_OFFER_SIGNATURE_UUID = "28ed89a0-b1c5-45cd-a77b-de8ef919d391"
RECEIVE_OFFER_SIGNATURE_UUID = "599ac87b-fa6d-405d-8509-280b30bdd49c"
SAVE_ORGANIZATION_UUID = "0ac80c75-0f6f-4103-a124-04aa2fde8880"
LIST_ORGANIZATIONS_UUID = "79afc839-9b86-4796-9add-d64873bff833"
GET_ORGANIZATION_UUID = "826274a4-cb23-4c5b-8b52-968feaa2dd7b"
SAVE_MEMBER_UUID = "cd661183-58c4-4627-8946-0f0bc9f83901"
REMOVE_MEMBER_UUID = "0743b2af-ef8e-449d-90b1-d70f2c665b4b"
SAVE_PROJECT_UUID = "35b7db5c-db49-46d5-a2a2-b3e80c261fb0"
ARCHIVE_PROJECT_UUID = "da662acd-f718-4308-b006-c64faf3bdf18"
GET_PROJECT_UUID = "49b3fa09-53cd-48d5-a5cb-90185427663d"
ESCROW_INVOICE_UUID = "f56bc35c-58c4-486e-b6b0-7a20d44d4061"
ESCROW_STATUS_UUID = "cc34e815-f5cb-4690-8c0e-56928aa3844c"
ESCROW_PROPOSE_UUID = "d69f5474-42e1-4899-b77e-de6bf4bb3491"
ESCROW_COLLECT_UUID = "a308862f-7b58-499d-80b1-f3ab68295a47"
ESCROW_SIGN_UUID = "2ea31626-27a0-44c4-b07c-b11faf20925e"
INSPECT_TASK_UUID = "7d03afcd-e04e-40e7-ae3f-f97a7f482c0c"
REQUEST_INSPECTION_SIGNATURE_UUID = "4c4551ca-d4e5-4d8d-b842-f6e4c40ec3ef"
RECEIVE_INSPECTION_SIGNATURE_UUID = "405dcda0-e7c9-4d6d-92ff-e475acb2856d"
REPUTATION_UUID = "035bf3fd-c12b-4bfc-91df-0f52133b8729"
FILE_TASK_UUID = "4a56d010-554d-4aa1-83f2-2ddf0f96523c"
MINT_FACTS_UUID = "e5851a38-f1d8-4edc-84af-a9421370af00"
FIND_MINTS_UUID = "5bf164e8-6d76-493e-8089-aa620238519c"
MINT_TEST_START_UUID = "a4a850c6-5461-490e-ad5f-4bbf6ac6959c"
MINT_TEST_SIGN_UUID = "78fd8956-63a5-480d-811b-f100cc359344"
MINT_TEST_LIST_UUID = "75e6cab5-5f1e-498c-a3a1-8231e1804022"
DRAFT_TASK_UUID = "f076ae67-8f1d-4ff0-8a15-96cf8564a91f"
SAVE_ARTIST_PROFILE_UUID = "cde65521-a15c-4b46-8af2-06e1ac36b92d"
GET_ARTIST_PROFILE_UUID = "62b75661-d3bc-4707-aaed-1a6f87af65fd"
SEND_PITCH_UUID = "99ce950a-5d7d-4f98-9ca4-d49a0100a995"
LIST_PITCHES_UUID = "99d7fc49-2416-486d-a6c8-8d91f9c776dc"
GET_PITCH_UUID = "eb7e467c-21a8-4be0-acbe-15ceadc9f99e"
REVISE_PITCH_UUID = "ab2797a5-95ab-4256-915f-f0ca8d415f4f"
WITHDRAW_PITCH_UUID = "6b5e32d8-5911-4e9f-a354-5bf65932aef9"
DECLINE_PITCH_UUID = "0e8a37b3-2c68-4bb5-9ec3-f792fa716737"
TASK_RECEIPTS_UUID = "0ce248cd-1f77-4612-8a4f-8470ff380623"


def _identity(tool_id: str, capability: str, category: str, title: str, behavior: Any, intent: str) -> ToolIdentity:
    return ToolIdentity(tool_id=tool_id, capability=capability, category=category, title=title,
                        behavior=behavior, intent=intent)


#: The Task Booth's own tools, each with a frozen UUID minted once at its birth.
_DOMAIN_TOOLS: list[ToolIdentity] = [
    _identity(POST_TASK_UUID, "post_task", "write", "Post a task", CREATES,
              "Post a task with its rubric, its audience and a needed-by time"),
    _identity(EDIT_TASK_UUID, "edit_task", "write", "Edit a task", WRITES,
              "Change a posted task's terms while nobody has claimed it"),
    _identity(NUDGE_TASK_UUID, "nudge_task", "write", "Send a reminder", WRITES,
              "Remind the purchaser to pay, or the performer that the deadline is near"),
    _identity(LIST_TASKS_UUID, "list_tasks", "read", "List tasks", READS,
              "Every task the caller posted, performs, grades or may claim"),
    _identity(GET_TASK_UUID, "get_task", "read", "Get a task", READS,
              "One task whole, with its payout when one is owed"),
    _identity(TASK_RECEIPTS_UUID, "task_receipts", "read", "Task receipts", READS,
              "The deposit, milestones and award confirmed paid on a task"),
    _identity(TASK_HISTORY_UUID, "task_history", "read", "Task history", READS,
              "Every move made on a task, with who made it and when"),
    _identity(CLAIM_TASK_UUID, "claim_task", "write", "Claim a task", WRITES,
              "Take on a posted task as its performer"),
    _identity(RELEASE_CLAIM_UUID, "release_claim", "write", "Release a claim", WRITES,
              "Give a claimed task back, or take back a stale claim"),
    _identity(WITHDRAW_TASK_UUID, "withdraw_task", "write", "Withdraw a task", WRITES,
              "Take back a task nobody has claimed"),
    _identity(MARK_DONE_UUID, "mark_done", "write", "Mark a task done", WRITES,
              "Say the work is finished and ready to be checked"),
    _identity(ASSESS_TASK_UUID, "assess_task", "write", "Assess a task", WRITES,
              "Give finished work a grade from its rubric"),
    _identity(REJECT_TASK_UUID, "reject_task", "write", "Reject a task", WRITES,
              "Say the work was not done or not accepted at all"),
    _identity(ACCEPT_ASSESSMENT_UUID, "accept_assessment", "write", "Accept an assessment", WRITES,
              "Agree with the grade, which makes it final"),
    _identity(APPEAL_ASSESSMENT_UUID, "appeal_assessment", "write", "Appeal an assessment", WRITES,
              "Ask the rubric's tie-breaker to look at the grade, once"),
    _identity(DECIDE_APPEAL_UUID, "decide_appeal", "write", "Decide an appeal", WRITES,
              "Settle an appeal with a final grade"),
    _identity(CLAIM_CAUSE_UUID, "claim_cause", "write", "Claim cause for a failure to deliver", WRITES,
              "Say why the work could not be delivered, once, for the arbiter to rule on"),
    _identity(DECIDE_CAUSE_UUID, "decide_cause", "write", "Rule on a claim of cause", WRITES,
              "Uphold or reject a performer's claim of cause, as the arbiter"),
    _identity(DELEGATE_ASSESSOR_UUID, "delegate_assessor", "write", "Delegate an assessor", WRITES,
              "Let another npub grade a task for the purchaser"),
    _identity(REQUEST_PAYOUT_UUID, "request_payout", "write", "Request the payout invoice", WRITES_REMOTE,
              "The Lightning invoice that pays an owed task"),
    _identity(REQUEST_DEPOSIT_UUID, "request_deposit", "write", "Request the deposit invoice", WRITES_REMOTE,
              "The Lightning invoice that pays a claimed task's deposit"),
    _identity(CONFIRM_DEPOSIT_UUID, "confirm_deposit", "write", "Confirm the deposit", WRITES,
              "Say the sats for a claimed task's deposit arrived"),
    _identity(REQUEST_MILESTONE_UUID, "request_milestone", "write", "Request a milestone invoice", WRITES_REMOTE,
              "The Lightning invoice that pays a task's milestone once it falls due"),
    _identity(CONFIRM_MILESTONE_UUID, "confirm_milestone", "write", "Confirm a milestone", WRITES,
              "Say the sats for a task's milestone arrived"),
    _identity(INSPECT_TASK_UUID, "inspect_task", "write", "Give the inspector's opinion", WRITES,
              "Sign the inspector's opinion of a job's finished work with your own key"),
    _identity(REQUEST_INSPECTION_SIGNATURE_UUID, "request_inspection_signature", "write",
              "Ask to sign the inspector's opinion by DM", WRITES_REMOTE,
              "Have the inspector's opinion sent as a Nostr DM, to sign by replying"),
    _identity(RECEIVE_INSPECTION_SIGNATURE_UUID, "receive_inspection_signature", "write",
              "Keep the inspector's signed opinion", WRITES_REMOTE,
              "Collect the signed reply to the opinion DM and keep it as the inspector's opinion"),
    _identity(FILE_TASK_UUID, "file_task", "write", "Move a task into a Project", WRITES,
              "File a task you posted in a Project of an Organization you are in, or move it to another"),
    _identity(REPUTATION_UUID, "reputation", "free", "An npub's reputation", READS,
              "Counts of what an npub did on commissions as client, artist, arbiter and inspector"),
    _identity(SAVE_ARTIST_PROFILE_UUID, "save_artist_profile", "write", "Save your artist profile", WRITES,
              "Keep what you show clients as an artist, and the npubs you let read it"),
    _identity(GET_ARTIST_PROFILE_UUID, "get_artist_profile", "read", "Read an artist profile", READS,
              "Your own artist profile, or one an artist lets you read"),
    _identity(SEND_PITCH_UUID, "send_pitch", "write", "Send a pitch", CREATES,
              "Offer one client a commission, as an artist"),
    _identity(LIST_PITCHES_UUID, "list_pitches", "read", "List pitches", READS,
              "The pitches you sent or received"),
    _identity(GET_PITCH_UUID, "get_pitch", "read", "Read a pitch", READS,
              "One pitch you sent or received"),
    _identity(REVISE_PITCH_UUID, "revise_pitch", "write", "Revise a pitch", WRITES,
              "Change a pitch you sent that is still open"),
    _identity(WITHDRAW_PITCH_UUID, "withdraw_pitch", "write", "Withdraw a pitch", WRITES,
              "Take back a pitch you sent that is still open"),
    _identity(DECLINE_PITCH_UUID, "decline_pitch", "write", "Decline a pitch", WRITES,
              "Turn down a pitch sent to you"),
    _identity(STANDARD_TERMS_UUID, "standard_terms", "free", "The Standard Terms", READS,
              "The Standard Terms a cover page puts a job under, with the hash a signature covers"),
    _identity(OFFER_TERMS_UUID, "offer_terms", "read", "Read the offer to sign", READS,
              "A task's terms as the one statement both parties sign, its hash, and who has signed"),
    _identity(SIGN_OFFER_UUID, "sign_offer", "write", "Sign the offer", WRITES,
              "Sign a task's offer with your own key, by calling this tool as a signed request"),
    _identity(REQUEST_OFFER_SIGNATURE_UUID, "request_offer_signature", "write", "Ask to sign by DM", WRITES_REMOTE,
              "Have the offer sent to you as a Nostr DM, to sign by replying"),
    _identity(RECEIVE_OFFER_SIGNATURE_UUID, "receive_offer_signature", "write", "Collect a DM signature",
              WRITES_REMOTE, "Collect your signed reply to the offer and keep it as your signature"),
    _identity(CONFIRM_PAID_UUID, "confirm_paid", "write", "Confirm payment", WRITES,
              "Say the sats for an owed task arrived"),
    _identity(SAVE_RUBRIC_TEMPLATE_UUID, "save_rubric_template", "write", "Save a rubric template", WRITES,
              "Keep a rubric to reuse on later tasks"),
    _identity(LIST_RUBRIC_TEMPLATES_UUID, "list_rubric_templates", "read", "List rubric templates", READS,
              "The rubrics the caller has kept"),
    _identity(CALENDAR_PUBLISH_UUID, "calendar_publish", "write", "Publish a calendar feed", CREATES,
              "Mint a calendar feed of the caller's tasks, reached by an unguessable token"),
    _identity(CALENDAR_FETCH_UUID, "calendar_fetch", "free", "Fetch a calendar feed", READS,
              "Read a calendar feed by its token, for the site that serves it"),
    _identity(CALENDAR_LIST_UUID, "calendar_list", "read", "List calendar feeds", READS,
              "The calendar feeds the caller keeps, and how often each is read"),
    _identity(CALENDAR_REVOKE_UUID, "calendar_revoke", "write", "Revoke a calendar feed", DELETES,
              "Stop a calendar feed so its token opens nothing"),
    _identity(SAVE_ORGANIZATION_UUID, "save_organization", "write", "Save an Organization", CREATES,
              "Make an Organization to file tasks under, or rename one you own"),
    _identity(LIST_ORGANIZATIONS_UUID, "list_organizations", "read", "List Organizations", READS,
              "The Organizations you own or belong to"),
    _identity(GET_ORGANIZATION_UUID, "get_organization", "read", "Get an Organization", READS,
              "An Organization with its members and Projects"),
    _identity(SAVE_MEMBER_UUID, "save_member", "write", "Add a member", WRITES,
              "Add an npub to your Organization, or change their label"),
    _identity(REMOVE_MEMBER_UUID, "remove_member", "write", "Remove a member", DELETES,
              "Take an npub out of your Organization"),
    _identity(SAVE_PROJECT_UUID, "save_project", "write", "Save a Project", CREATES,
              "Make a Project in your Organization, or change its brief, budget, circle and default terms"),
    _identity(ARCHIVE_PROJECT_UUID, "archive_project", "write", "Archive a Project", WRITES,
              "Close a Project to new tasks, or open it again"),
    _identity(GET_PROJECT_UUID, "get_project", "read", "Get a Project", READS,
              "A Project with what its tasks have committed and paid"),
    _identity(ESCROW_INVOICE_UUID, "escrow_invoice", "write", "Fund a job's escrow", WRITES_REMOTE,
              "The Lightning invoice that puts a claimed job's Balance into escrow at the agreed mint"),
    _identity(ESCROW_STATUS_UUID, "escrow_status", "read", "Read a job's escrow", READS,
              "Where a job's escrow stands, and what you may sign now"),
    _identity(ESCROW_PROPOSE_UUID, "escrow_propose", "write", "Propose an escrow split", WRITES,
              "Propose how a job's escrow divides between performer and purchaser"),
    _identity(ESCROW_COLLECT_UUID, "escrow_collect", "write", "Collect from escrow", WRITES_REMOTE,
              "Ready your share of a job's escrow to be paid to your payout address"),
    _identity(ESCROW_SIGN_UUID, "escrow_sign", "write", "Sign for escrow", WRITES_REMOTE,
              "Sign what a job's escrow is waiting for: funding it, a split, or your payout"),
    _identity(DRAFT_TASK_UUID, "draft_task", "write", "Draft a job from an idea", READS_REMOTE,
              "A clean draft of a job from a short idea: what you said, proposals, and what is still open"),
    _identity(BTC_PRICE_UUID, "btc_price", "free", "Bitcoin's price", READS_REMOTE,
              "What a bitcoin costs today and on this day in earlier years, as mempool.space reports it"),
    _identity(MINT_FACTS_UUID, "mint_facts", "free", "Facts about escrow mints", READS_REMOTE,
              "What a Cashu mint, cashumints.space, the Round Robin Auditor, its node and server, and a lock test say of it"),
    _identity(FIND_MINTS_UUID, "find_mints", "free", "Find escrow mints", READS_REMOTE,
              "Online Cashu mints that claim every NUT an escrow needs, each with its facts"),
    _identity(MINT_TEST_START_UUID, "mint_test_start", "restricted", "Start a live lock test", WRITES_REMOTE,
              "Lock a few of the Operator's own sats 2-of-3 at a mint, to see its locks and refunds work"),
    _identity(MINT_TEST_SIGN_UUID, "mint_test_sign", "restricted", "Sign the next step of a lock test",
              WRITES_REMOTE, "Carry a live lock test forward with its throwaway keys' signatures"),
    _identity(MINT_TEST_LIST_UUID, "mint_test_list", "restricted", "List lock tests", READS,
              "The Operator's live lock tests, newest first"),
]

#: What a patron may set about themselves here (taskbooth_set_my_property).
PATRON_PROPERTIES: dict[str, PropertySpec] = {
    "payout_address": PropertySpec(
        kind="text", default=None, label="Payout address",
        description="Optional. The Lightning address your rewards are paid to, like name@wallet.example.",
    ),
}

#: Where reputation ranks begin (taskbooth_reputation). Pages rank an npub's counts against these: under
#: rank_min_finished finished is New; then Proven, Trusted and Exemplary each need their share gone well,
#: and Trusted and Exemplary a number finished.
RANK_THRESHOLDS: tuple[tuple[str, int, int, int, str, str, str], ...] = (
    ("rank_min_finished", 3, 1, 100, "Finished before a rank", "commissions",
     ("How many commissions someone must finish in a role (client, artist, arbiter, inspector) before that role "
      "shows a rank at all. Below it, the role reads New.")),
    ("rank_proven_pct", 75, 0, 100, "Proven at", "%",
     ("The share of finished commissions that went well that makes a role Proven. Going well is, for a client, "
      "grading in time and paying; for an artist, delivering on time with no appeal lost; for an arbiter or "
      "inspector, answering in time.")),
    ("rank_trusted_pct", 90, 0, 100, "Trusted at", "%",
     "The share of finished commissions that went well that makes a role Trusted, with the count below."),
    ("rank_trusted_finished", 10, 1, 500, "Trusted after", "commissions",
     "How many commissions a role must finish to be Trusted, with the share above."),
    ("rank_exemplary_pct", 95, 0, 100, "Exemplary at", "%",
     "The share of finished commissions that went well that makes a role Exemplary, with the count below."),
    ("rank_exemplary_finished", 20, 1, 1000, "Exemplary after", "commissions",
     "How many commissions a role must finish to be Exemplary, with the share above."),
)

#: What the owner sets for this Operator (taskbooth_set_operator_property).
OPERATOR_PROPERTIES: dict[str, PropertySpec] = {
    "escrow_mints": PropertySpec(
        kind="text", default=None, label="Escrow mints",
        description="The Cashu mints offered for escrow: https addresses separated by spaces. Empty offers none. "
                    "testnut.cashu.space is a test mint whose sats are not real: use it only to try escrow out.",
        suggestions=("https://testnut.cashu.space",),
    ),
    **{name: PropertySpec(kind="number", default=default, label=label, description=about, minimum=least, maximum=most,
                          unit=unit)
       for name, default, least, most, label, unit, about in RANK_THRESHOLDS},
    "draft_model": llm_model_property(
        "Drafting model",
        "The model that drafts a job from a person's idea (taskbooth_draft_task). A small, cheap model is enough; "
        "what matters is that it never invents what the person did not say.",
        default="anthropic/claude-haiku-5.5",
        suggestions=("anthropic/claude-haiku-5.5", "google/gemini-3.1-flash-lite", "openai/gpt-oss-20b"),
    ),
    "draft_effort": PropertySpec(
        kind="choice", default="low", label="Drafting effort", choices=EFFORTS,
        description="How long the drafting model reasons before it answers. Low was as good and far faster.",
    ),
}

TOOL_REGISTRY: dict[str, ToolIdentity] = {ti.tool_id: ti for ti in _DOMAIN_TOOLS}

runtime = OperatorRuntime(
    tool_registry={**STANDARD_IDENTITIES, **TOOL_REGISTRY},
    operator_credential_template=CredentialTemplate(
        service="taskbooth-operator",
        version=1,
        description="Operator credentials for BTCPay Lightning payments",
        fields={
            "btcpay_host": FieldSpec(
                required=True, sensitive=True,
                description="The URL of your BTCPay Server instance (e.g. https://btcpay.example.com).",
            ),
            "btcpay_api_key": FieldSpec(
                required=True, sensitive=True,
                description="Your BTCPay Server API key. Generate one under Account > Manage Account > API Keys.",
            ),
            "btcpay_store_id": FieldSpec(
                required=True, sensitive=True,
                description="Your BTCPay Store ID. Find it under Stores > Settings > General.",
            ),
            "llm_api_key": FieldSpec(
                required=False, sensitive=True, lifecycle="dynamic",
                description=(
                    "Optional. The LLM route's API key (the fleet's OpenRouter account), so a person can "
                    "draft a job from a short idea. Without it, jobs are written by hand."
                ),
            ),
        },
    ),
    operator_credential_greeting=(
        "Hi — I'm Task Booth, an MCP service where work is posted with a signed "
        "rubric and paid in sats after it is graded. You (or your AI agent) "
        "requested a credential channel."
    ),
    service_name="Task Booth",
    credential_validator=validate_btcpay_creds,
    holder_auth_url=SERVICE_URL,
    patron_properties=PATRON_PROPERTIES,
    operator_properties=OPERATOR_PROPERTIES,
)

tool = register_standard_tools(
    mcp,
    "taskbooth",
    runtime,
    service_name="taskbooth",
    service_version=__version__,
)

mcp.add_provider(SkillCatalogProvider(catalog.skill_objects()))


@mcp.prompt(
    name="commission_referenced_asset",
    title="Commission work on a referenced asset",
    description="Commission work on a referenced asset and hand receipts to the owning system of record.",
)
def commission_referenced_asset_prompt() -> str:
    return catalog.get_skill("commission-referenced-asset")["body"]

_STORE: TaskStore | None = None


async def store() -> TaskStore:
    global _STORE
    if _STORE is None:
        created = TaskStore(await runtime.vault())
        await created.ensure_schema()
        _STORE = created
    return _STORE


async def payout_address_of(npub: str) -> str:
    """The Lightning address ``npub`` set as their payout_address, or ``""``."""
    values = await (await runtime.property_store()).values(npub)
    value = values.get("payout_address", ("", ""))[0]
    return value if isinstance(value, str) else ""


async def escrow_mints() -> tuple[str, ...]:
    """The mints the owner offers for escrow; an address that is not a public https mint is skipped."""
    value = await runtime.operator_property("escrow_mints")
    mints = []
    for word in (value or "").replace(",", " ").split() if isinstance(value, str) else []:
        try:
            mints.append(cashu.checked_mint_url(word))
        except ValueError:
            logger.warning("escrow_mints names an address that is not a public https mint; skipped")
    return tuple(mints)


def _mint_for(url: str) -> cashu.MintClient:
    return cashu.MintClient(url)


async def _invoice_for(address: str, sats: int) -> str:
    try:
        return await resolve_lightning_address(address, sats)
    except LnurlResolutionError as exc:
        raise ValueError(f"Your payout address could not make an invoice: {exc}") from None


async def _do(coro: Any) -> Any:
    """Run a store call; a task that is not the caller's is a refusal, so the fare is refunded."""
    try:
        return await coro
    except NotYours as exc:
        raise ValueError(str(exc)) from None


async def _move(npub: str, task_id: str, action: Action, **kwargs: Any) -> dict[str, Any]:
    db = await store()
    task = await _do(db.act(runtime.resolve_npub(npub), str(task_id), action, **kwargs))
    return {"ok": True, "task": task}


# ---------------------------------------------------------------------------
# Posting and reading
# ---------------------------------------------------------------------------


@tool
@runtime.paid_tool(POST_TASK_UUID)
async def post_task(
    title: str,
    rubric: dict[str, Any],
    audience: list[str],
    needed_by: int,
    description: str = "",
    earliest_start: int = 0,
    every_days: int = 0,
    tie_breaker: str = "",
    assessors: list[str] | None = None,
    org_id: str = "",
    project_id: str = "",
    signature: str = "",
    late: dict[str, Any] | None = None,
    deposit_pct: int = 0,
    cover: dict[str, Any] | None = None,
    milestones: list[dict[str, Any]] | None = None,
    site: str = "",
    pitch_id: str = "",
    refs: list[str] | None = None,
    npub: PatronNpub = "",
) -> dict[str, Any]:
    """Post a task for others (or yourself) to claim.

    Args:
        title: What needs doing, e.g. "Clean your room".
        rubric: The grades and what each earns:
            {"grades": [{"name": "Spotless", "sats": 2000, "criteria": "Nothing on the floor"},
                        {"name": "Not done", "sats": 0}], "appeal": "One appeal"}.
            The highest grade is the most you can owe.
        audience: The npubs who may see and claim it. Name your own to try it yourself.
        needed_by: When it must be done, in Unix seconds. Unclaimed past this, it reads as expired.
        description: More about the work.
        earliest_start: When work may begin, in Unix seconds. 0 for any time.
        every_days: Repeat every this many days (7 for weekly). 0 for a one-off.
        tie_breaker: The npub who decides an appeal. Omitted, it is you.
        assessors: Other npubs who may grade it for you.
        org_id: The Organization this is filed under (taskbooth_list_organizations). Give it with
            project_id, or neither. You must own or belong to it. A task with a cover page must be filed.
        project_id: The Project in that Organization it belongs to. An archived Project takes none.
        signature: Your signature on the offer, when your client makes one.
        late: What happens if it is done after needed_by. {"kind": "full"} pays in full (the default);
            {"kind": "discount", "pct_per_day": 10} takes 10% off the grade for each day late, never
            below zero; {"kind": "steps", "steps": [{"after_hours": 0, "pct_off": 10},
            {"after_hours": 72, "pct_off": 25}]} takes off the last step's percentage the work is more than
            after_hours late (both rising, up to 6 steps); {"kind": "cancel"} closes it as missed once
            needed_by passes undone.
        deposit_pct: The share of the top grade, 0 to 90 percent, paid to the performer when they
            claim it. The award later pays only what the grade earns beyond it. 0 asks for none.
        cover: A job's cover page, which puts it under the Standard Terms (taskbooth_standard_terms):
            {"spec_url": "https://…", "spec_hash": "<sha256 hex>", "deliverables": ["…"],
             "deemed_grade": "<a rubric grade>", "deemed_acceptance_days": 14,
             "ip_option": "assign" | "license" | "worker_keeps" | "custom", "ip_custom_text": "…",
             "confidential": false, "third_party_allowed": false,
             "governing_law": "…", "venue": "…",
             "arbiter_npub": "npub1…", "escrow": true, "escrow_mint": "https://…", "refund_days": 35,
             "fail_after_hours": 168, "inspector_npub": "npub1…",
             "appeal_hours": 168, "ruling_hours": 168, "pay_hours": 168}.
            Every field is optional. fail_after_hours is the failure point: work still undelivered that many
            hours past needed_by ends the job for failure to deliver (terms 14.7), and the performer may then
            claim cause (taskbooth_claim_cause). It comes after the last late step. A named arbiter signs the
            offer and decides any appeal or claim of cause. Escrow holds the Balance at a mint this Operator
            offers (taskbooth_get_operator_properties, escrow_mints); it needs an arbiter, a deemed grade and a
            failure point. appeal_hours is the time to appeal a grade or claim cause, ruling_hours the
            arbiter's time to decide, and pay_hours the client's time to pay; each is 1 hour to 90 days and
            7 days when left out. refund_days sets the refund date after the needed-by time, and is at least
            deemed_acceptance_days plus the failure point, appeal_hours and ruling_hours in whole days, so the
            purchaser cannot take the escrow back while an appeal is open.
        milestones: Dated part-payments of the top grade, up to 6:
            [{"name": "Halfway", "due_at": <Unix seconds>, "pct": 45}]. With deposit_pct they ask for
            at most 90%. Each is payable from its date, and the award pays only what is left.
        site: The site posting it, a short lowercase name such as "chipin". A site lists its own tasks
            and every task posted with no site (taskbooth_list_tasks). Omit for none.
        pitch_id: Post it from a pitch sent to you (taskbooth_list_pitches). It is then for the artist who
            sent it alone: give an empty audience, or only them. The pitch reads as accepted with this task.
        refs: Opaque reference URIs this task is about, such as folio://office/<id>/asset/<id>.
            Each must be a URI; this Operator stores them and does not interpret them. At most 20.
    """
    db = await store()
    task_id = await db.post(
        runtime.resolve_npub(npub), title=title, rubric=rubric, audience=audience, needed_by=needed_by,
        description=description, earliest_start=earliest_start, every_days=every_days,
        tie_breaker=tie_breaker, assessors=assessors, org_id=org_id, project_id=project_id,
        purchaser_signature=signature, late=late, deposit_pct=deposit_pct, cover=cover, milestones=milestones,
        site=site, escrow_mints=await escrow_mints(), pitch_id=pitch_id, refs=refs,
    )
    return {"ok": True, "task": await db.get(runtime.resolve_npub(npub), task_id)}


@tool
@runtime.paid_tool(EDIT_TASK_UUID)
async def edit_task(
    task_id: str,
    title: str | None = None,
    description: str | None = None,
    rubric: dict[str, Any] | None = None,
    audience: list[str] | None = None,
    needed_by: int | None = None,
    every_days: int | None = None,
    late: dict[str, Any] | None = None,
    deposit_pct: int | None = None,
    cover: dict[str, Any] | None = None,
    milestones: list[dict[str, Any]] | None = None,
    refs: list[str] | None = None,
    signature: str = "",
    npub: PatronNpub = "",
) -> dict[str, Any]:
    """Change a task you posted while nobody has claimed it. Give only what changes.

    Once someone claims it, its terms are what they agreed to and cannot change.
    Each value is checked as post_task checks it. Your signature on the old terms
    is cleared unless you sign the new ones.

    Args:
        task_id: The task.
        title, description, rubric, audience, needed_by, every_days, late, deposit_pct, cover, milestones, refs:
            As in post_task.
        signature: Your signature on the changed offer, when your client makes one.
    """
    given = {"title": title, "description": description, "rubric": rubric, "audience": audience,
             "needed_by": needed_by, "every_days": every_days, "late": late, "deposit_pct": deposit_pct,
             "cover": cover, "milestones": milestones, "refs": refs}
    changes = {k: v for k, v in given.items() if v is not None}
    db = await store()
    task = await _do(db.edit(runtime.resolve_npub(npub), str(task_id), changes, signature=signature,
                             escrow_mints=await escrow_mints()))
    return {"ok": True, "task": task}


@tool
@runtime.paid_tool(NUDGE_TASK_UUID)
async def nudge_task(task_id: str, kind: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Send the other side of a task a reminder they see the next time they look.

    "pay": the performer of an owed task asks the purchaser to pay.
    "due": the purchaser tells the performer the deadline is near (within two days) or past.
    One of each kind per task every 12 hours. It changes nothing else about the task.

    Args:
        task_id: The task.
        kind: "pay" or "due".
    """
    db = await store()
    task = await _do(db.nudge(runtime.resolve_npub(npub), str(task_id), str(kind)))
    return {"ok": True, "task": task}


@tool
@runtime.paid_tool(LIST_TASKS_UUID)
async def list_tasks(site: str = "", ref: str = "", limit: int = 0, offset: int = 0,
                     npub: PatronNpub = "") -> dict[str, Any]:
    """Every task you posted, perform, grade, or may claim, and every task filed in your Organizations'
    Projects; soonest needed first. Each task's org_id and project_id say where it is filed.

    Args:
        site: Only that site's tasks and those posted with no site. Omit for every task.
        ref: Only tasks that carry this reference URI. Omit for every task.
        limit: How many tasks to return. 0 returns every matching task from offset on.
        offset: How many matching tasks to skip before the page.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        raise ValueError("The limit is a whole number of tasks, 0 or more.")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError("The offset is a whole number of tasks, 0 or more.")
    tasks = await _do((await store()).tasks_of(runtime.resolve_npub(npub), site=site, ref=ref))
    page = tasks[offset:] if limit == 0 else tasks[offset:offset + limit]
    return {"ok": True, "tasks": page, "total": len(tasks), "limit": limit, "offset": offset}


@tool
@runtime.paid_tool(GET_TASK_UUID)
async def get_task(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """One task whole. Its payout is included for the purchaser and the performer once an invoice exists.

    Args:
        task_id: The task.
    """
    db = await store()
    task = await _do(db.get(runtime.resolve_npub(npub), str(task_id)))
    out: dict[str, Any] = {"ok": True, "task": task}
    if {"purchaser", "performer"} & set(task["your_roles"]):
        kept = await db.payout(task["task_id"])
        if kept:
            out["payout"] = payout.as_handed_over(kept)
    return out


@tool
@runtime.paid_tool(TASK_RECEIPTS_UUID)
async def task_receipts(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """The payments confirmed on a task: its deposit, each paid milestone, and the award.

    Each receipt is {kind: deposit|milestone|award, sats, payment_hash, paid_at, payer, payee,
    refs, cover_page_ip_option}. Anyone who may see the task (taskbooth_get_task) may read them.
    Unpaid invoices are left out.

    Args:
        task_id: The task.
    """
    db = await store()
    return {"ok": True, "receipts": await _do(db.receipts(runtime.resolve_npub(npub), str(task_id)))}


@tool
@runtime.paid_tool(TASK_HISTORY_UUID)
async def task_history(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Every move made on a task, oldest first: who made it, when, and what it changed.

    Args:
        task_id: The task.
    """
    db = await store()
    return {"ok": True, "events": await _do(db.events(runtime.resolve_npub(npub), str(task_id)))}


# ---------------------------------------------------------------------------
# The performer's moves
# ---------------------------------------------------------------------------


@tool
@runtime.paid_tool(CLAIM_TASK_UUID)
async def claim_task(task_id: str, signature: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """Take on a posted task. You must be in its audience.

    Args:
        task_id: The task.
        signature: Your countersignature on the offer, when your client makes one.
    """
    return await _move(npub, task_id, Action.CLAIM, performer_signature=signature)


@tool
@runtime.paid_tool(RELEASE_CLAIM_UUID)
async def release_claim(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Give a task you claimed back, or, as its purchaser, take back a claim that has gone stale.

    A job whose escrow holds sats is settled first, with taskbooth_escrow_propose.

    Args:
        task_id: The task.
    """
    me = runtime.resolve_npub(npub)
    task, _ = await _do((await store()).escrow_task(me, str(task_id)))
    record = task.get("escrow") or {}
    if record.get("state") == escrow.INVOICED:
        state = str((await _mint_for(record["mint"]).mint_quote_state(record["funding"]["quote"])).get("state", ""))
        if state.upper() != "UNPAID":
            raise ValueError("The escrow invoice was paid. Fund the escrow with taskbooth_escrow_sign, "
                             "then settle it with taskbooth_escrow_propose.")
    return await _move(npub, task_id, Action.RELEASE)


@tool
@runtime.paid_tool(MARK_DONE_UUID)
async def mark_done(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Say the work is finished. The purchaser then checks it and grades it.

    Args:
        task_id: The task you claimed.
    """
    return await _move(npub, task_id, Action.MARK_DONE)


@tool
@runtime.paid_tool(ACCEPT_ASSESSMENT_UUID)
async def accept_assessment(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Agree with the grade you were given. That makes it final, and its sats owed.

    Args:
        task_id: The task you performed.
    """
    return await _move(npub, task_id, Action.ACCEPT)


@tool
@runtime.paid_tool(APPEAL_ASSESSMENT_UUID)
async def appeal_assessment(task_id: str, reasons: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """Ask the rubric's tie-breaker to look at your grade. You may appeal once.

    On a job under the Standard Terms, appeal within 7 days of the grade (terms 4.6);
    after that the grade is accepted as it stands, and this is refused.

    Args:
        task_id: The task you performed.
        reasons: Why the grade should be different.
    """
    return await _move(npub, task_id, Action.APPEAL, reasons=reasons)


@tool
@runtime.paid_tool(CONFIRM_PAID_UUID)
async def confirm_paid(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Say the sats for a task you performed arrived in your wallet. The task is then paid.

    Args:
        task_id: The task you performed.
    """
    return await _move(npub, task_id, Action.CONFIRM_PAID)


# ---------------------------------------------------------------------------
# The purchaser's moves
# ---------------------------------------------------------------------------


@tool
@runtime.paid_tool(WITHDRAW_TASK_UUID)
async def withdraw_task(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Take back a task you posted that nobody has claimed. A repeating task stops repeating.

    Args:
        task_id: The task.
    """
    return await _move(npub, task_id, Action.WITHDRAW)


@tool
@runtime.paid_tool(ASSESS_TASK_UUID)
async def assess_task(task_id: str, grade: str, reasons: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """Give finished work a grade from its rubric. Check the work yourself first.

    The top grade is final at once. Any other waits for the performer to accept or appeal.

    Args:
        task_id: A task marked done that you may grade.
        grade: The name of a grade in the task's rubric.
        reasons: Why this grade.
    """
    return await _move(npub, task_id, Action.ASSESS, grade=grade, reasons=reasons)


@tool
@runtime.paid_tool(REJECT_TASK_UUID)
async def reject_task(task_id: str, reasons: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """Say the work was not done, or not accepted at all. Nothing is owed.

    For work that was done poorly, give it a low grade with taskbooth_assess_task instead.

    Args:
        task_id: A task marked done that you may grade.
        reasons: Why it is rejected.
    """
    return await _move(npub, task_id, Action.REJECT, reasons=reasons)


@tool
@runtime.paid_tool(DECIDE_APPEAL_UUID)
async def decide_appeal(task_id: str, grade: str, reasons: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """Settle an appeal as the rubric's tie-breaker. Your grade is final.

    Args:
        task_id: A task under appeal that names you as tie-breaker.
        grade: The name of a grade in the task's rubric.
        reasons: Why this grade.
    """
    return await _move(npub, task_id, Action.DECIDE_APPEAL, grade=grade, reasons=reasons)


@tool
@runtime.paid_tool(CLAIM_CAUSE_UUID)
async def claim_cause(task_id: str, reasons: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Claim cause for a failure to deliver, once, for the arbiter to rule on (terms 14.8).

    A job still undelivered at its failure point ends for failure to deliver. Within the
    appeal window on its cover page you may say why, such as the client not supplying what the spec promised. Without a
    claim, or without an arbiter, the failure stands without cause.

    Args:
        task_id: A job you claimed that failed to deliver.
        reasons: What the cause was.
    """
    return await _move(npub, task_id, Action.CLAIM_CAUSE, reasons=reasons)


@tool
@runtime.paid_tool(DECIDE_CAUSE_UUID)
async def decide_cause(task_id: str, ruling: str, reasons: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """Rule on a performer's claim of cause, as the job's arbiter (terms 14.8).

    Rejected, the failure is without cause: sign with the client to release the whole escrow
    to the client (terms 14.10). Upheld, you decide how any escrow is shared (terms 14.12).

    Args:
        task_id: A failed job that names you as arbiter, with a claim of cause.
        ruling: "upheld" or "rejected".
        reasons: Why.
    """
    return await _move(npub, task_id, Action.DECIDE_CAUSE, ruling=ruling, reasons=reasons)


@tool
@runtime.paid_tool(INSPECT_TASK_UUID)
async def inspect_task(task_id: str, verdict: str, reasons: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Give your opinion of a job's finished work, as its named inspector, signed with your own key (terms 8).

    The opinion is advisory: it grades nothing, decides no appeal and moves no escrow,
    but everyone on the job sees it and the arbiter may weigh it. One per job, and it
    stands as signed. The NIP-98 request you sign carries the opinion's statement_hash,
    taken from taskbooth_request_inspection_signature or computed the same way. Without
    your own key, use taskbooth_request_inspection_signature instead.

    Args:
        task_id: A delivered job that names you as inspector.
        verdict: "verified", "concerns" or "not_verified".
        reasons: What you found, in up to 2,000 characters.
    """
    from tollbooth.tools.signature import signed_request_record

    me = runtime.resolve_npub(npub)
    db = await store()
    task, verdict, reasons = await _do(db.inspection_task(me, str(task_id), verdict, reasons))
    record = signed_request_record(inspection_hash(task, verdict, reasons))
    if record is None or record["signer"] != me:
        raise ValueError(
            "This call is not signed with your own key over this opinion, so it cannot stand as your signature. "
            "Call taskbooth_request_inspection_signature to sign by replying to a DM instead."
        )
    task = await _do(db.inspect(me, str(task_id), verdict, reasons, record, operator_npub=runtime.operator_npub()))
    return {"ok": True, "task": task}


@tool
@runtime.paid_tool(REQUEST_INSPECTION_SIGNATURE_UUID)
async def request_inspection_signature(
    task_id: str, verdict: str, reasons: str, npub: PatronNpub = ""
) -> dict[str, Any]:
    """Have your opinion of a job's finished work sent to you as a Nostr DM, to sign by replying (terms 8).

    After calling this, STOP and wait until you have replied to the DM from your Nostr
    client. Then call taskbooth_receive_inspection_signature once, with the same verdict
    and reasons and the nonce and statement_hash returned here.

    Args:
        task_id: A delivered job that names you as inspector.
        verdict: "verified", "concerns" or "not_verified".
        reasons: What you found, in up to 2,000 characters.
    """
    me = runtime.resolve_npub(npub)
    db = await store()
    task, verdict, reasons = await _do(db.inspection_task(me, str(task_id), verdict, reasons))
    sent = await runtime.request_signature(me, inspection_statement(task, verdict, reasons))
    if not sent.get("success"):
        raise ValueError(sent.get("error") or "The signature request could not be sent.")
    return {"ok": True, "nonce": sent["nonce"], "statement_hash": sent["statement_hash"],
            "rendezvous_relay": sent.get("rendezvous_relay", ""), "message": sent.get("message", "")}


@tool
@runtime.paid_tool(RECEIVE_INSPECTION_SIGNATURE_UUID)
async def receive_inspection_signature(
    task_id: str, verdict: str, reasons: str, nonce: str, statement_hash: str, npub: PatronNpub = "",
) -> dict[str, Any]:
    """Collect your signed reply to the opinion DM and keep it as the inspector's opinion. Call once.

    Args:
        task_id: The job.
        verdict: The verdict you asked to sign.
        reasons: The reasons you asked to sign, exactly as sent.
        nonce: The nonce taskbooth_request_inspection_signature returned.
        statement_hash: The statement_hash it returned.
    """
    me = runtime.resolve_npub(npub)
    got = await runtime.receive_signature(me, str(nonce), str(statement_hash))
    if not got.get("success"):
        raise ValueError(got.get("error") or "No signed reply was found.")
    db = await store()
    task = await _do(db.inspect(me, str(task_id), verdict, reasons, got["signature"],
                                operator_npub=runtime.operator_npub()))
    return {"ok": True, "task": task}


@tool
@runtime.paid_tool(FILE_TASK_UUID)
async def file_task(task_id: str, org_id: str, project_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Move a task you posted into a Project, or from one Project to another, in any state.

    Where a task is filed is no term of it: its offer and signatures stand, and its terms may
    differ from the Project's defaults, which only start new tasks. You must be able to post
    in the Project (owner or member of its Organization), and it must not be archived.

    Args:
        task_id: A task you posted.
        org_id: The Organization (taskbooth_list_organizations).
        project_id: One of its Projects.
    """
    db = await store()
    task = await _do(db.file(runtime.resolve_npub(npub), str(task_id), org_id, project_id))
    return {"ok": True, "task": task}


@tool
@runtime.paid_tool(REPUTATION_UUID)
async def reputation(of_npub: str) -> dict[str, Any]:
    """What an npub has done on commissions, as client, artist, arbiter and inspector: counts only.

    Only jobs under the Standard Terms count. Nothing names a job, its title or its sats.
    ``ranks`` are the operator's thresholds for reading the counts as a rank.

    Args:
        of_npub: Whose reputation.
    """
    db = await store()
    counts = await _do(db.reputation(str(of_npub)))
    ranks = {name: int(await runtime.operator_property(name)) for name, *_ in RANK_THRESHOLDS}
    return {"ok": True, **counts, "ranks": ranks}


@tool
@runtime.paid_tool(DELEGATE_ASSESSOR_UUID)
async def delegate_assessor(
    task_id: str, assessor_npub: str, allowed: bool = True, npub: PatronNpub = ""
) -> dict[str, Any]:
    """Let another npub grade a task you posted, or stop letting them.

    Args:
        task_id: A task you posted.
        assessor_npub: Who may grade it for you.
        allowed: False to take the permission away.
    """
    db = await store()
    task = await _do(db.set_assessor(runtime.resolve_npub(npub), str(task_id), assessor_npub, bool(allowed)))
    return {"ok": True, "task": task}


# ---------------------------------------------------------------------------
# Payout
# ---------------------------------------------------------------------------


@tool
@runtime.paid_tool(REQUEST_PAYOUT_UUID)
async def request_payout(task_id: str, invoice: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """The Lightning invoice that pays an owed task, for exactly the sats its grade earns.

    The purchaser pays it from any wallet; the sats go straight to the performer.
    Asking again returns the same invoice until it expires, then a fresh one.
    The performer calls taskbooth_confirm_paid once the sats arrive.

    The invoice is fetched from the performer's payout_address when they have
    one. A performer without one makes an invoice for exactly the sats owed in
    their own wallet and passes it here as invoice.

    Args:
        task_id: An owed task you posted or performed.
        invoice: The performer's own BOLT11 invoice for exactly the sats owed. Only the performer passes one.
    """
    me = runtime.resolve_npub(npub)
    db = await store()
    task = await _do(db.get(me, str(task_id)))
    if not {"purchaser", "performer"} & set(task["your_roles"]):
        raise ValueError("Only the purchaser or the performer may ask for a task's payout invoice.")
    if task["state"] != State.OWED:
        raise ValueError(f"This task is {task['standing']}; an invoice is made only for a task that is owed.")
    if invoice:
        if "performer" not in task["your_roles"]:
            raise ValueError("Only the performer may hand in their own invoice.")
        return {"ok": True, "payout": await payout.invoice_from_performer(db, task, invoice, performer=me)}
    address = await payout_address_of(task["performer"])
    return {"ok": True, "payout": await payout.invoice_for(db, task, address, requested_by=me)}


@tool
@runtime.paid_tool(REQUEST_DEPOSIT_UUID)
async def request_deposit(task_id: str, invoice: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """The Lightning invoice that pays a claimed task's deposit, for exactly the deposit's sats.

    The purchaser pays it from any wallet; the sats go straight to the performer.
    Asking again returns the same invoice until it expires, then a fresh one.
    The performer calls taskbooth_confirm_deposit once the sats arrive.

    The invoice is fetched from the performer's payout_address when they have
    one. A performer without one makes an invoice for exactly the deposit in
    their own wallet and passes it here as invoice.

    Args:
        task_id: A claimed task, with a deposit, that you posted or performed.
        invoice: The performer's own BOLT11 invoice for exactly the deposit. Only the performer passes one.
    """
    me = runtime.resolve_npub(npub)
    return {"ok": True, "deposit": await _advance_invoice(me, task_id, None, invoice)}


async def _advance_invoice(me: str, task_id: str, which: int | None, invoice: str) -> dict[str, Any]:
    db = await store()
    task = await _do(db.advance_task(me, str(task_id), which))
    if invoice and me != task["performer"]:
        raise ValueError("Only the performer may hand in their own invoice.")
    address = "" if invoice else await payout_address_of(task["performer"])
    return await payout.advance_invoice(db, task, which, address=address, invoice=invoice, requested_by=me)


@tool
@runtime.paid_tool(CONFIRM_DEPOSIT_UUID)
async def confirm_deposit(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Say the deposit arrived. Only the performer, for a deposit invoiced here.

    Args:
        task_id: A claimed or done task you perform.
    """
    db = await store()
    task = await _do(db.confirm_advance(runtime.resolve_npub(npub), str(task_id)))
    return {"ok": True, "task": task}


@tool
@runtime.paid_tool(REQUEST_MILESTONE_UUID)
async def request_milestone(task_id: str, index: int, invoice: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """The Lightning invoice that pays one of a task's milestones, for exactly its sats, once it falls due.

    It works like taskbooth_request_deposit: the purchaser pays it from any wallet,
    the sats go straight to the performer, and asking again returns the same
    invoice until it expires. The performer calls taskbooth_confirm_milestone once
    the sats arrive.

    Args:
        task_id: A claimed or done task you posted or perform.
        index: Which milestone, counting from 0 in the task's milestones list.
        invoice: The performer's own BOLT11 invoice for exactly the milestone. Only the performer passes one.
    """
    me = runtime.resolve_npub(npub)
    return {"ok": True, "milestone": await _advance_invoice(me, task_id, index, invoice)}


@tool
@runtime.paid_tool(CONFIRM_MILESTONE_UUID)
async def confirm_milestone(task_id: str, index: int, npub: PatronNpub = "") -> dict[str, Any]:
    """Say a milestone's sats arrived. Only the performer, for a milestone invoiced here.

    Args:
        task_id: A claimed or done task you perform.
        index: Which milestone, counting from 0.
    """
    db = await store()
    task = await _do(db.confirm_advance(runtime.resolve_npub(npub), str(task_id), index))
    return {"ok": True, "task": task}


@tool
@runtime.paid_tool(OFFER_TERMS_UUID)
async def offer_terms(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """The offer both parties sign: the task's terms as one statement, its sha256, and the signatures so far.

    Args:
        task_id: The task.
    """
    db = await store()
    return {"ok": True, **await _do(db.offer(runtime.resolve_npub(npub), str(task_id)))}


@tool
@runtime.paid_tool(SIGN_OFFER_UUID)
async def sign_offer(task_id: str, statement_hash: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Sign a task's offer with your own Nostr key, as a NIP-98 signed request.

    The request you sign carries statement_hash, so the signed request itself is
    your signature. The purchaser signs while the task is open; the performer
    signs once they have claimed it. Without your own key, use
    taskbooth_request_offer_signature instead.

    Args:
        task_id: The task.
        statement_hash: The sha256 taskbooth_offer_terms returned for the offer you read.
    """
    from tollbooth.tools.signature import signed_request_record

    me = runtime.resolve_npub(npub)
    record = signed_request_record(str(statement_hash))
    if record is None or record["signer"] != me:
        raise ValueError(
            "This call is not signed with your own key, so it cannot stand as your signature. "
            "Call taskbooth_request_offer_signature to sign by replying to a DM instead."
        )
    db = await store()
    task = await _do(db.sign(me, str(task_id), record, operator_npub=runtime.operator_npub()))
    return {"ok": True, "task": task}


@tool
@runtime.paid_tool(REQUEST_OFFER_SIGNATURE_UUID)
async def request_offer_signature(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Have a task's offer sent to you as a Nostr DM, to sign by replying.

    After calling this, STOP and wait until you have replied to the DM from your
    Nostr client. Then call taskbooth_receive_offer_signature once, with the nonce
    and statement_hash returned here.

    Args:
        task_id: The task.
    """
    me = runtime.resolve_npub(npub)
    db = await store()
    offer = await _do(db.offer(me, str(task_id)))
    sent = await runtime.request_signature(me, offer["statement"])
    if not sent.get("success"):
        raise ValueError(sent.get("error") or "The signature request could not be sent.")
    return {"ok": True, "nonce": sent["nonce"], "statement_hash": sent["statement_hash"],
            "rendezvous_relay": sent.get("rendezvous_relay", ""), "message": sent.get("message", "")}


@tool
@runtime.paid_tool(RECEIVE_OFFER_SIGNATURE_UUID)
async def receive_offer_signature(
    task_id: str, nonce: str, statement_hash: str, npub: PatronNpub = "",
) -> dict[str, Any]:
    """Collect your signed reply to the offer DM and keep it as your signature. Call once.

    Args:
        task_id: The task.
        nonce: The nonce taskbooth_request_offer_signature returned.
        statement_hash: The statement_hash it returned.
    """
    me = runtime.resolve_npub(npub)
    got = await runtime.receive_signature(me, str(nonce), str(statement_hash))
    if not got.get("success"):
        raise ValueError(got.get("error") or "No signed reply was found.")
    db = await store()
    task = await _do(db.sign(me, str(task_id), got["signature"], operator_npub=runtime.operator_npub()))
    return {"ok": True, "task": task}


@tool
@runtime.paid_tool(ESCROW_INVOICE_UUID)
async def escrow_invoice(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """The Lightning invoice that puts a claimed job's Balance into escrow. Only the purchaser.

    The Balance is the top grade less the deposit and milestones. Pay the invoice
    from any wallet, then sign sign_digest with your Nostr key (BIP-340) and pass
    the signature to taskbooth_escrow_sign: the mint then locks the sats to the
    purchaser, performer and arbiter, any two of whom may move them, and after the
    refund date to the purchaser alone. Asking again returns the same invoice until
    it expires. Purchaser, performer and arbiter must all have signed the offer.

    Args:
        task_id: A claimed job whose cover page asks for escrow.
    """
    db = await store()
    me = runtime.resolve_npub(npub)
    return {"ok": True, "escrow": await _do(escrow.open_invoice(db, _mint_for, me, str(task_id), int(time.time())))}


@tool
@runtime.paid_tool(ESCROW_STATUS_UUID)
async def escrow_status(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Where a job's escrow stands, and in for_you what you may sign now, each with its sign_digest and parts.

    Sign a sign_digest with your own Nostr key as a BIP-340 Schnorr signature and
    pass it to taskbooth_escrow_sign. Before signing, a careful client rebuilds the
    message from parts (kind mint_quote: NUT-20; swap and melt: NUT-11 SIG_ALL, the
    melt ending in the quote id), checks the inputs are locked to its own key, and
    signs the sha256 of its own rebuild.

    Args:
        task_id: The job.
    """
    db = await store()
    me = runtime.resolve_npub(npub)
    return {"ok": True, **await _do(escrow.status(db, me, str(task_id), int(time.time())))}


@tool
@runtime.paid_tool(ESCROW_PROPOSE_UUID)
async def escrow_propose(task_id: str, to_performer: int = -1, npub: PatronNpub = "") -> dict[str, Any]:
    """Propose how a job's escrow divides between the performer and the purchaser.

    The purchaser, the performer or the arbiter may propose; a new proposal
    replaces an unsigned one. It takes effect once two of the three sign it, or the
    purchaser alone after the refund date when it gives the performer nothing. Each
    share is then paid to its owner's payout address with taskbooth_escrow_collect.
    The mint's fee to move the escrow comes out of the total first.

    Args:
        task_id: The job.
        to_performer: The performer's sats; the purchaser gets the rest. Omit (or -1) to propose the
            award of a job with a final grade.
    """
    db = await store()
    me = runtime.resolve_npub(npub)
    share = None if to_performer == -1 else to_performer
    return {"ok": True, **await _do(escrow.propose(db, me, str(task_id), share, int(time.time())))}


@tool
@runtime.paid_tool(ESCROW_COLLECT_UUID)
async def escrow_collect(task_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Ready your share of a job's escrow to be paid to your payout address.

    Fetches an invoice from your payout_address for your share less the mint's
    Lightning fee reserve, and returns the sign_digest to sign. Pass that
    signature to taskbooth_escrow_sign and the mint pays the invoice. Whatever of
    the reserve Lightning does not use stays here for you to collect later.

    Args:
        task_id: A job whose escrow has been split.
    """
    db = await store()
    me = runtime.resolve_npub(npub)
    address = await payout_address_of(me)
    return {"ok": True, **await _do(escrow.collect(db, _mint_for, _invoice_for, me, str(task_id), address,
                                                   int(time.time())))}


@tool
@runtime.paid_tool(ESCROW_SIGN_UUID)
async def escrow_sign(task_id: str, signature: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Sign what a job's escrow is waiting on from you, and carry it out once enough have signed.

    In order: your payout from taskbooth_escrow_collect, funding the escrow (the
    purchaser, once the invoice is paid), or a proposed split. The signature is
    BIP-340 Schnorr by your Nostr key over the sign_digest that
    taskbooth_escrow_status lists for you.

    Args:
        task_id: The job.
        signature: 128 hex characters.
    """
    db = await store()
    me = runtime.resolve_npub(npub)
    return {"ok": True, **await _do(escrow.sign(db, _mint_for, me, str(task_id), signature, int(time.time())))}


@tool
@runtime.paid_tool(STANDARD_TERMS_UUID)
async def standard_terms(version: str = "") -> dict[str, Any]:
    """The Task Booth Standard Terms: their text, and the sha256 a cover page and a signature name.

    Args:
        version: A version such as "v0". Empty for the current one.
    """
    return {"ok": True, "version": version or terms.CURRENT, "hash": terms.terms_hash(version),
            "text": terms.text(version), "versions": sorted(terms.VERSIONS)}


# ---------------------------------------------------------------------------
# Rubric templates
# ---------------------------------------------------------------------------


@tool
@runtime.paid_tool(SAVE_RUBRIC_TEMPLATE_UUID)
async def save_rubric_template(
    name: str, rubric: dict[str, Any], template_id: str = "", npub: PatronNpub = ""
) -> dict[str, Any]:
    """Keep a rubric to reuse on later tasks, or replace one you kept.

    Args:
        name: What to call it, e.g. "Bedroom chores".
        rubric: The grades and what each earns, as for taskbooth_post_task.
        template_id: A template of yours to replace. Omit to keep a new one.
    """
    db = await store()
    saved = await _do(db.save_template(runtime.resolve_npub(npub), name, rubric, str(template_id)))
    return {"ok": True, "template_id": saved}


@tool
@runtime.paid_tool(LIST_RUBRIC_TEMPLATES_UUID)
async def list_rubric_templates(npub: PatronNpub = "") -> dict[str, Any]:
    """The rubrics you have kept."""
    return {"ok": True, "templates": await (await store()).templates_of(runtime.resolve_npub(npub))}



# ---------------------------------------------------------------------------
# Artist profiles
# ---------------------------------------------------------------------------


@tool
@runtime.paid_tool(SAVE_ARTIST_PROFILE_UUID)
async def save_artist_profile(
    headline: str = "",
    disciplines: list[str] | None = None,
    about_work: str = "",
    rate_card: list[dict[str, Any]] | None = None,
    availability: dict[str, Any] | None = None,
    portfolio: list[dict[str, Any]] | None = None,
    listing: str = "private",
    viewers: list[str] | None = None,
    npub: PatronNpub = "",
) -> dict[str, Any]:
    """Keep the profile you show clients as an artist, replacing the one you had.

    Nothing lists it. listing "private" (the default) keeps it to yourself; "invite"
    lets the npubs in viewers, and any client you send a pitch to, read it with
    taskbooth_get_artist_profile. A viewer never sees who else may. Your name and picture come from your Nostr profile.

    Args:
        headline: One line, e.g. "Portraits in oil, from life or photographs".
        disciplines: Up to 8 short tags, e.g. ["portrait", "oil"].
        about_work: How you work, in a paragraph or two.
        rate_card: Up to 10 starting rates: {label, unit: hour|day|piece|project, sats, note}.
        availability: {status: open|limited|closed, next_open_at (Unix seconds, or 0), note}.
        portfolio: Up to 12 links to work you choose to show: {title, url (https://), note}.
        listing: "private" or "invite".
        viewers: The npubs who may read it while it is "invite" (up to 500).
    """
    profile = {"headline": headline, "disciplines": disciplines, "about_work": about_work, "rate_card": rate_card,
               "availability": availability, "portfolio": portfolio}
    db = await store()
    await db.save_artist_profile(runtime.resolve_npub(npub), profile, listing, viewers)
    return {"ok": True}


@tool
@runtime.paid_tool(GET_ARTIST_PROFILE_UUID)
async def get_artist_profile(of_npub: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """An artist's profile, if they let you read it, or your own.

    Your own comes whole, with its listing and viewers, or as null before you save one.
    Anyone else's comes without who may read it; one you may not read is refused in the
    same words as one that does not exist.

    Args:
        of_npub: Whose profile. Omit for your own.
    """
    caller = runtime.resolve_npub(npub)
    db = await store()
    return {"ok": True, "profile": await _do(db.artist_profile(caller, str(of_npub) or caller))}


# ---------------------------------------------------------------------------
# Pitches
# ---------------------------------------------------------------------------


@tool
@runtime.paid_tool(SEND_PITCH_UUID)
async def send_pitch(client_npub: str, proposal: dict[str, Any], message: str = "", expires_at: int = 0,
                     npub: PatronNpub = "") -> dict[str, Any]:
    """Offer one client a commission, as an artist. Only the two of you can read it.

    The client accepts by posting a commission from it (taskbooth_post_task with pitch_id),
    which is for you alone. At most 3 of your pitches stay open to one client, and never to yourself.

    Args:
        client_npub: Who it is for.
        proposal: What you offer, as a starting point for their commission:
            {"title": "…", "brief": "…", "deliverables": ["…"],
             "rubric": {"grades": [{"name": "Accepted", "sats": 900000}, {"name": "Not accepted", "sats": 0}]},
             "deposit_pct": 20, "needed_by": <Unix seconds, or 0>}. title and rubric are required.
        message: A note to them.
        expires_at: When it stops being open, in Unix seconds, within 90 days. 0 for 30 days.
    """
    artist = runtime.resolve_npub(npub)
    db = await store()
    pitch_id = await db.send_pitch(artist, client_npub, proposal, message, expires_at)
    return {"ok": True, "pitch": await db.pitch(artist, pitch_id)}


@tool
@runtime.paid_tool(LIST_PITCHES_UUID)
async def list_pitches(role: str = "", state: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """The pitches you sent or received, newest first.

    Args:
        role: "sent", "received", or "" for both.
        state: Only those sent, accepted, declined, withdrawn or expired. "" for all.
    """
    db = await store()
    return {"ok": True, "pitches": await db.pitches_of(runtime.resolve_npub(npub), role, state)}


@tool
@runtime.paid_tool(GET_PITCH_UUID)
async def get_pitch(pitch_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """One pitch you sent or received."""
    db = await store()
    return {"ok": True, "pitch": await _do(db.pitch(runtime.resolve_npub(npub), pitch_id))}


@tool
@runtime.paid_tool(REVISE_PITCH_UUID)
async def revise_pitch(pitch_id: str, proposal: dict[str, Any] | None = None, message: str | None = None,
                       expires_at: int | None = None, npub: PatronNpub = "") -> dict[str, Any]:
    """Change a pitch you sent while it is open. What you leave out stays as it was.

    Args:
        pitch_id: The pitch.
        proposal: The whole proposal, replacing it, in the shape taskbooth_send_pitch takes.
        message: The note, replacing it.
        expires_at: When it stops being open, within 90 days of now. 0 for 30 days from now.
    """
    db = await store()
    return {"ok": True, "pitch": await _do(db.revise_pitch(runtime.resolve_npub(npub), pitch_id, proposal, message,
                                                           expires_at))}


@tool
@runtime.paid_tool(WITHDRAW_PITCH_UUID)
async def withdraw_pitch(pitch_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Take back a pitch you sent while it is open."""
    db = await store()
    return {"ok": True, "pitch": await _do(db.withdraw_pitch(runtime.resolve_npub(npub), pitch_id))}


@tool
@runtime.paid_tool(DECLINE_PITCH_UUID)
async def decline_pitch(pitch_id: str, reason: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """Turn down a pitch sent to you. The artist sees your reason.

    Args:
        pitch_id: The pitch.
        reason: Why, in a line or two. Optional.
    """
    db = await store()
    return {"ok": True, "pitch": await _do(db.decline_pitch(runtime.resolve_npub(npub), pitch_id, reason))}


# ---------------------------------------------------------------------------
# Organizations and Projects
# ---------------------------------------------------------------------------


@tool
@runtime.paid_tool(SAVE_ORGANIZATION_UUID)
async def save_organization(name: str, about: str = "", org_id: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """Make an Organization to file tasks under, or change one you own.

    Its members see its Projects and every task filed in them, and may post
    tasks into them. Only you, its owner, change it, its members or its Projects.

    Args:
        name: What it is called, e.g. "The New Library".
        about: A sentence or two about it.
        org_id: One of yours to change. Omit to make a new one.
    """
    db = await store()
    saved = await _do(db.save_org(runtime.resolve_npub(npub), name, about, str(org_id)))
    return {"ok": True, "org_id": saved}


@tool
@runtime.paid_tool(LIST_ORGANIZATIONS_UUID)
async def list_organizations(npub: PatronNpub = "") -> dict[str, Any]:
    """The Organizations you own or belong to, each with your place in it: "owner" or "member"."""
    return {"ok": True, "organizations": await (await store()).orgs_of(runtime.resolve_npub(npub))}


@tool
@runtime.paid_tool(GET_ORGANIZATION_UUID)
async def get_organization(org_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """An Organization you own or belong to, with its members and its Projects.

    Args:
        org_id: The Organization.
    """
    db = await store()
    return {"ok": True, "organization": await _do(db.org(runtime.resolve_npub(npub), str(org_id)))}


@tool
@runtime.paid_tool(SAVE_MEMBER_UUID)
async def save_member(org_id: str, member: str, label: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """Add an npub to an Organization you own, or change their label.

    Args:
        org_id: Your Organization.
        member: The npub to add.
        label: What to call them, e.g. "Head librarian".
    """
    db = await store()
    await _do(db.save_member(runtime.resolve_npub(npub), str(org_id), member, label))
    return {"ok": True}


@tool
@runtime.paid_tool(REMOVE_MEMBER_UUID)
async def remove_member(org_id: str, member: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Take an npub out of an Organization you own. They stop seeing it and its tasks at once.

    Tasks they posted stay theirs.

    Args:
        org_id: Your Organization.
        member: The npub to take out.
    """
    db = await store()
    if not await _do(db.remove_member(runtime.resolve_npub(npub), str(org_id), str(member))):
        raise ValueError("That npub is not a member of the Organization.")
    return {"ok": True}


@tool
@runtime.paid_tool(SAVE_PROJECT_UUID)
async def save_project(
    org_id: str,
    name: str,
    brief: str = "",
    budget_sats: int = 0,
    circle: list[str] | None = None,
    defaults: dict[str, Any] | None = None,
    project_id: str = "",
    npub: PatronNpub = "",
) -> dict[str, Any]:
    """Make a Project in an Organization you own, or change one. Give every field when changing it.

    A Project suggests what a new task in it starts from; the site fills a new
    task's form from these, and nothing is applied to a task you did not post.

    Args:
        org_id: Your Organization.
        name: What the Project is called, e.g. "Portraits for the reading room".
        brief: What the Project is for.
        budget_sats: What it may spend in all, in sats. 0 for no budget.
        circle: The npubs invited to each new task in it.
        defaults: Default cover terms: {"deemed_acceptance_days": 14, "ip_option": "assign" | "license" |
            "worker_keeps" | "custom", "ip_custom_text": "…", "confidential": false,
            "third_party_allowed": false, "governing_law": "…", "venue": "…"}. Every field is optional.
        project_id: One of the Organization's Projects to change. Omit to make a new one.
    """
    db = await store()
    saved = await _do(db.save_project(runtime.resolve_npub(npub), str(org_id), name, brief, budget_sats,
                                      circle, defaults, str(project_id)))
    return {"ok": True, "project_id": saved}


@tool
@runtime.paid_tool(ARCHIVE_PROJECT_UUID)
async def archive_project(org_id: str, project_id: str, archived: bool = True, npub: PatronNpub = "") -> dict[str, Any]:
    """Close a Project in an Organization you own to new tasks, or open it again. Its tasks go on as they are.

    Args:
        org_id: Your Organization.
        project_id: The Project.
        archived: True to close it, false to open it again.
    """
    db = await store()
    await _do(db.archive_project(runtime.resolve_npub(npub), str(org_id), str(project_id), archived))
    return {"ok": True}


@tool
@runtime.paid_tool(GET_PROJECT_UUID)
async def get_project(project_id: str, npub: PatronNpub = "") -> dict[str, Any]:
    """A Project in an Organization you own or belong to, with what its tasks have committed and paid.

    totals.committed_sats: the top grade of each task still open or under way, what each graded task
    earned, and what was paid ahead on any that closed ungraded. totals.paid_sats: what the performers
    confirmed arrived. totals.by_standing counts its tasks by where they stand.

    Args:
        project_id: The Project.
    """
    db = await store()
    return {"ok": True, "project": await _do(db.project(runtime.resolve_npub(npub), str(project_id)))}


# ---------------------------------------------------------------------------
# Calendar feeds
# ---------------------------------------------------------------------------


@tool
@runtime.paid_tool(CALENDAR_PUBLISH_UUID)
async def calendar_publish(name: str, time_zone: str, site: str = "", npub: PatronNpub = "") -> dict[str, Any]:
    """Mint a calendar feed of your tasks that a phone or computer can subscribe to.

    Returns a token. The site you use serves the feed at an address built from
    it. The token is the feed's only lock: anyone who has the address can read
    your tasks' titles, details, due days and rewards. The feed names nobody
    and carries no npub. taskbooth_calendar_revoke stops it.

    Args:
        name: What the calendar is called in the calendar app, e.g. "Sam's chores".
        time_zone: Your IANA time zone, e.g. "America/New_York". It decides which day a task falls on.
        site: Only that site's tasks and those posted with no site, as taskbooth_list_tasks. Omit for every task.
    """
    db = await store()
    return {"ok": True, "feed": await db.publish_feed(runtime.resolve_npub(npub), name, time_zone, site=site)}


@tool
@runtime.paid_tool(CALENDAR_FETCH_UUID)
async def calendar_fetch(token: str) -> dict[str, Any]:
    """Read a calendar feed by its token, as iCalendar text.

    For the site that serves the feed's address: a calendar app speaks HTTP and
    has nowhere to carry an npub proof, so the token is the credential. The
    feed is built now, from the tasks as they stand.

    Args:
        token: The feed token from taskbooth_calendar_publish.
    """
    db = await store()
    found = await db.feed_for(token)
    if found is None:
        raise ValueError("That is not a calendar feed.")
    tasks = await db.tasks_of(found["owner"], site=found.get("site", ""))
    ics = feed.chores_ics(tasks, name=found["name"], zone=found["zone"], token=found["token"], at=int(time.time()))
    return {"ok": True, "ics": ics, "name": found["name"], "count": ics.count("BEGIN:VEVENT")}


@tool
@runtime.paid_tool(CALENDAR_LIST_UUID)
async def calendar_list(npub: PatronNpub = "") -> dict[str, Any]:
    """The calendar feeds you keep, with each one's token and how often it has been read."""
    return {"ok": True, "feeds": await (await store()).feeds_of(runtime.resolve_npub(npub))}


@tool
@runtime.paid_tool(CALENDAR_REVOKE_UUID)
async def calendar_revoke(token: str, npub: PatronNpub = "") -> dict[str, Any]:
    """Stop one of your calendar feeds. Its address opens nothing afterwards.

    Args:
        token: The feed token to stop.
    """
    db = await store()
    if not await db.revoke_feed(runtime.resolve_npub(npub), token):
        raise ValueError("No calendar feed with that token is yours.")
    return {"ok": True}



# ---------------------------------------------------------------------------
# Bitcoin's price
# ---------------------------------------------------------------------------


@tool
@runtime.paid_tool(BTC_PRICE_UUID)
async def btc_price(fiat: str = "USD", years: int = 4) -> dict[str, Any]:
    """What one bitcoin costs today, and on this day in each of the last few years.

    Read from mempool.space and passed on with the time each price was observed.
    A reading is reused for up to an hour. Divide by 100,000,000 for the price of one sat.

    Args:
        fiat: USD, EUR, GBP, CAD, CHF, AUD or JPY.
        years: How many earlier years to include, 0 to 10.
    """
    return {"ok": True, **await price.reading(fiat, years)}


# ---------------------------------------------------------------------------
# Choosing escrow mints
# ---------------------------------------------------------------------------


async def _with_tests(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tested = await (await store()).finished_mint_tests([f["url"] for f in found])
    out = []
    for f in found:
        record = tested.get(f["url"])
        test = {**minttest.summary(record), "verdict": minttest.verdict(record)} if record else None
        out.append({**f, "live_test": test})
    return out


@tool
@runtime.paid_tool(MINT_FACTS_UUID)
async def mint_facts(mints: list[str] | None = None) -> dict[str, Any]:
    """What is known about each Cashu mint, each fact with its source and the time it was observed.

    - mint: what the mint's own /v1/info claims (name, version, description, pubkey, contacts, terms
      link, message), and any escrow NUT (7, 8, 11, 12, 20) it lacks.
    - cashumints: whether cashumints.space sees it online, its uptime over 30 days, when it was
      first seen, and its review count with the date of the latest.
    - auditor: the Round Robin Auditor's swaps with it, how many failed, and clean_since, when its
      run of good swaps began.
    - located: where its web server is (ipinfo.io): city, country and network; front is true when the
      address is a shared front such as Cloudflare, which says nothing of the mint itself.
    - node: the Lightning node its invoices pay, named by an unpaid quote, and mempool.space's record of
      it: alias, capacity, channels, first seen, last announced, country, or announced false if private.
      Both are read once a day.
    - live_test: this Operator's latest live lock test there, if any: one signature refused, two
      taken, a refund after its date taken, and the sats returned.
    A source that did not answer reads as unreachable, which says nothing of the mint. This
    Operator judges nothing; you decide what record a mint needs. Facts are reused for ten minutes.

    Args:
        mints: https mint addresses, at most 60. Empty for the mints this Operator offers for escrow.
    """
    offered = list(await escrow_mints())
    urls = watch.checked_mints(mints) if mints else offered
    return {"ok": True, "offered": offered, "mints": await _with_tests(await watch.facts(urls))}


@tool
@runtime.paid_tool(FIND_MINTS_UUID)
async def find_mints() -> dict[str, Any]:
    """Online Cashu mints that cashumints.space lists as claiming every NUT an escrow needs, with their facts.

    Each mint carries the same facts as taskbooth_mint_facts. Choosing among them is yours; the
    Operator offers its own choice in the escrow_mints property.
    """
    urls = await watch.candidates()
    return {"ok": True, "offered": list(await escrow_mints()), "mints": await _with_tests(await watch.facts(urls))}


def _test_view(record: dict[str, Any]) -> dict[str, Any]:
    return {**minttest.summary(record), "verdict": minttest.verdict(record), "sign": minttest.to_sign(record)}


@tool
@runtime.paid_tool(MINT_TEST_START_UUID)
async def mint_test_start(mint: str, keys: list[str], sats: int = minttest.DEFAULT_SATS,
                          npub: PatronNpub = "") -> dict[str, Any]:
    """Start a live lock test at a mint, with a few of your own sats. The Operator only.

    Make three throwaway keys A, B and C and keep their private halves where you sign: this
    Operator never sees them. The answer is an invoice for sats; pay it, then sign each item in
    sign with the key its npub names (BIP-340 over sign_digest, after rebuilding the message from
    parts) and pass them to taskbooth_mint_test_sign. Half the sats are locked 2-of-3 with a refund
    date a month out, half with one already past. The test then checks the mint refuses B alone,
    takes B and C, takes A alone on the past refund date, and melts the sats back to your
    payout_address. A mint that lacks an escrow NUT stops the test before any sats are asked for.

    Args:
        mint: The mint's https address.
        keys: Three throwaway npubs: A, B and C.
        sats: 20 to 1000; the mint's fees come out of them.
    """
    record = await minttest.start(_mint_for, mint, keys, sats, at=int(time.time()), test_id=new_id())
    await (await store()).save_mint_test(record)
    return {"ok": True, "test": _test_view(record)}


@tool
@runtime.paid_tool(MINT_TEST_SIGN_UUID)
async def mint_test_sign(test_id: str, signatures: dict[str, str] | None = None,
                         npub: PatronNpub = "") -> dict[str, Any]:
    """Carry a live lock test forward with its keys' signatures, as {npub: signature}. The Operator only.

    Each call takes the signatures for the items the test last listed in sign, and carries that
    step out: funding once the invoice is paid, then the three spends. After the spends, call with
    no signatures to ready the return of the sats to your payout_address; sign that last item and
    call once more. Each answer lists what to sign next, or nothing once the test is finished.

    Args:
        test_id: From taskbooth_mint_test_start.
        signatures: {npub: 128 hex characters}, one per item to sign.
    """
    db = await store()
    record = await db.mint_test(str(test_id))
    address = await payout_address_of(runtime.operator_npub())
    record = await minttest.advance(_mint_for, _invoice_for, address, record, signatures or {}, at=int(time.time()))
    await db.save_mint_test(record)
    return {"ok": True, "test": _test_view(record)}


@tool
@runtime.paid_tool(MINT_TEST_LIST_UUID)
async def mint_test_list(npub: PatronNpub = "") -> dict[str, Any]:
    """Your live lock tests, newest first, each with its checks and what it waits to have signed. The Operator only."""
    return {"ok": True, "tests": [_test_view(r) for r in await (await store()).mint_tests()]}


# ---------------------------------------------------------------------------
# Drafting a job from an idea
# ---------------------------------------------------------------------------


@tool
@runtime.paid_tool(DRAFT_TASK_UUID)
async def draft_task(idea: str, kind: str = "commission", currency: str = "USD",
                     npub: PatronNpub = "") -> dict[str, Any]:
    """A clean draft of a job from a short idea, typed in a person's own words.

    The draft keeps what the person said apart from what it suggests, because it becomes
    terms two parties sign:

    - ``said``: the idea rewritten clearly. title, brief (markdown), deliverables
      (commission), needed_by (YYYY-MM-DD, only when the idea gave a time) and
      repeat_days (chore: 0, 1 or 7). Fill a form from these.
    - ``proposed``: suggestions for what the idea left open. grades (name, amount in
      ``currency``, sats, criteria, best first), and for a commission deposit_pct,
      milestones (name, pct, after_days), deemed_days and ip_option. Offer each as a
      proposal the person applies by choice; never fill them in silently.
    - ``questions`` and ``assumptions``: what the person must settle before posting.

    Nothing is stored, and nothing is posted: post the job with taskbooth_post_task.

    Args:
        idea: What the person needs, in their own words; up to 2,000 characters.
        kind: "commission" (work for a professional, with a cover page) or "chore" (a job at home for a child).
        currency: The person's currency for proposed amounts: USD, EUR, GBP, CAD, CHF, AUD or JPY.
    """
    text = draft.checked_idea(idea)
    kind = draft.checked_kind(kind)
    fiat = price.checked_fiat(currency)
    key = (await runtime.load_credentials(["llm_api_key"])).get("llm_api_key")
    if not key:
        raise ValueError("This Task Booth has not set up drafting yet, so write the job by hand. No fare was charged.")
    model = str(await runtime.operator_property("draft_model"))
    effort = str(await runtime.operator_property("draft_effort"))
    on = dt.datetime.now(dt.UTC).date()
    try:
        answer = await ask(key, system=draft.SYSTEM[kind], user=draft.user_turn(text, today=on, currency=fiat),
                           max_tokens=draft.MAX_TOKENS, model=model, effort=effort, cache_system=True,
                           timeout_s=draft.TIMEOUT_S, purpose="draft_task")
    except (httpx.HTTPError, OSError) as exc:
        raise ValueError("The AI did not answer in time. No fare was charged; try again.") from exc
    made = draft.from_answer(answer, kind=kind, idea=text, today=on)
    quote = await price.reading(fiat, 0)
    draft.with_sats(made, quote["price"])
    return {"ok": True, "kind": kind, **made.as_dict(), "currency": fiat, "price": quote["price"],
            "price_observed_at": quote["observed_at"], "price_source": quote["source"],
            "model": str(answer.get("model") or model)}


if __name__ == "__main__":
    mcp.run()
