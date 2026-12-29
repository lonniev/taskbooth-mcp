---
name: commission-referenced-asset
description: Commission work on a referenced asset and hand receipts to the owning system of record.
---

# Commission work on a referenced asset

Task Booth stores opaque reference URIs on a task and does not interpret them.
The system that owns the asset remains the system of record.

## Commission the work

- Read the asset in the owning system. For a FolioSteward asset, call `foliosteward_get_asset`.
- Post the job with `taskbooth_post_task`, passing `refs` as the asset's URI
  (for example `folio://office/<id>/asset/<id>`). Each ref must be a URI.
- Find later work on that asset with `taskbooth_list_tasks` and its `ref` filter.
  Page with `limit` and `offset`. Read one task with `taskbooth_get_task`.
- While nobody has claimed it, change the refs with `taskbooth_edit_task`.

## Pay and collect receipts

- The performer claims with `taskbooth_claim_task`, does the work, and calls `taskbooth_mark_done`.
- The purchaser grades with `taskbooth_assess_task`. A deposit or milestone is
  invoiced with `taskbooth_request_deposit` or `taskbooth_request_milestone` and
  confirmed with `taskbooth_confirm_deposit` or `taskbooth_confirm_milestone`.
- The award is invoiced with `taskbooth_request_payout` and confirmed with `taskbooth_confirm_paid`.
- Call `taskbooth_task_receipts` for the confirmed payments. Each receipt names
  `kind` (`deposit`, `milestone` or `award`), `sats`, `payment_hash`, `paid_at`,
  `payer`, `payee`, `refs`, and `cover_page_ip_option`.

## Hand the receipts to the owning system

- Give each receipt to the system that owns the URI in `refs`. Task Booth does
  not write into that system.
- For a FolioSteward asset, keep the folio's work order in step with
  `foliosteward_save_work_order` (read the open ones with `foliosteward_list_work_orders`),
  naming the same asset. FolioSteward has no payment-recording tool; the receipts
  themselves are the payment record to keep with that work order.
