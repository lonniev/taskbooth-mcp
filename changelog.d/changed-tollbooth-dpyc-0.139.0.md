- tollbooth-dpyc 0.138.0 → 0.139.0. Ledger notarization is removed: the
  standard tools `notarize_ledger`, `get_notarization_proof` and
  `list_notarizations` are no longer registered, `tollbooth.ots` and
  `tollbooth.tools.notarization` are gone, `OperatorRuntime` rejects
  `ots_enabled` and `ots_calendars`, and the empty `ots` extra is gone.
  Schema preparation is version 7 and no longer creates the `anchors` table.
  Existing tables are not dropped.
