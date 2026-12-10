- tollbooth-dpyc 0.138.0 → 0.139.0. OpenTimestamps ledger notarization is
  removed: the standard tools `notarize_ledger`, `get_notarization_proof` and
  `list_notarizations` are no longer registered, the modules `tollbooth.ots`
  and `tollbooth.tools.notarization` are gone, and `OperatorRuntime` rejects
  `ots_enabled` and `ots_calendars`. The empty `ots` extra is gone with them.
  No table change.
