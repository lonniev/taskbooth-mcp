- A task may carry `refs`: opaque reference URIs such as `folio://office/<id>/asset/<id>`. `taskbooth_post_task` and `taskbooth_edit_task` take them, `taskbooth_get_task` returns them, and `taskbooth_list_tasks` keeps those that match a `ref`, still paging with `limit` and `offset`. Each ref must be a URI; Task Booth stores it and does not interpret it.

- `taskbooth_task_receipts` lists the payments confirmed on a task — deposit, milestones and award — each with kind, sats, payment hash, paid-at time, payer, payee, the task's refs, and the cover page's IP option. Anyone who may see the task may read them.

- The composition skill `commission-referenced-asset` is served as the resource `skill://commission-referenced-asset/SKILL.md` and as the prompt `commission_referenced_asset`. It explains commissioning work on a referenced asset and handing receipts to the owning system of record.
