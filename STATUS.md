# Status

## 2026-12-27 — edge-case test pass (145 tests)

- Added `test_deadline_sentinel_edges.py` (121 tests): boundary /
  exception input matrices, timezone representations (half/45-minute
  offsets, date-line, DST absolute time, leap day), priority
  ordering, and a structured-output schema validator (exact key
  sets, types, invariants, strict JSON) applied to briefs, tool/CLI
  output, and the golden `examples/sample-output.json`.
- Bugs found and fixed: sorting used the rounded `hours_left` (a
  sooner row could lose to a bigger prize); display rounding could
  contradict urgency/actionable at boundaries (now 4dp, exact value
  drives classification and sort); directly-constructed invalid
  `Opportunity` values (NaN/Infinity/datetime deadline/string flag)
  leaked into rows as non-strict JSON or crashes — rows are now
  sanitised to schema types with per-row errors; BOM-prefixed input
  was rejected; CLI exited 0 despite a per-row error (now 2);
  `build_brief` silently assumed UTC for a naive reference time
  (now a top-level warning); closed rows sort most-recently-closed
  first, after still-future blocked rows.
- 145/145 tests pass locally (pytest, Python 3.12). Sample output
  regenerated for the 4dp `hours_left`. License unchanged.
- Still pending: same items as below (real model-backed run, PR,
  BUIDL submission); push still waiting on permissions.

## 2026-12-26 — robustness pass

- Robust time parsing: naive deadlines assumed UTC with a warning,
  `Z`/offset/date-only accepted, invalid deadlines yield
  `urgency: "unknown"` + per-row error instead of crashing.
- Missing required fields skip the item with a structured error;
  unknown extra fields are ignored with a warning; invalid values
  (negative prize/fee, non-boolean flags, …) are reported, not raised.
- `hours_left == 0` is now consistently `closed`/not actionable;
  boundaries 0/24/72/336h and the exact-$2 fee line are unit-tested.
- Output is a single JSON document (`schema_version: 2`) with
  `warnings`/`errors`/`provider` metadata. Provider is `"N/A"` with
  `"called": false` unless an agent run actually happened — the old
  hard-coded echo label is gone. No provider was called in this pass;
  `examples/sample-output.json` is a deterministic `--no-agent` capture.
- 24/24 tests pass locally (pytest, Python 3.12); CI added for
  Python 3.11/3.12. `CONTRIBUTING.md` and
  `examples/invalid-opportunities.json` added.
- Still pending: real model-backed run + re-recorded video (needs a
  free provider key or Cortensor Portal access), PR to
  cortensor/community-projects (`apps/deadline-sentinel/`), DoraHacks
  BUIDL submission.

## 2026-12-18

- Working example + 6/6 tests pass (re-verified 2026-12-18) +
  echo-provider agent run verified; sample output was captured in
  `examples/sample-output.txt` (superseded by the deterministic
  `examples/sample-output.json` above).
- Demo video: `docs/demo/deadline-sentinel-demo.mp4` (89s, echo
  provider, honestly labelled).
