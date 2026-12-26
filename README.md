# DeadlineSentinel — Cortensor Hackathon #5 (OpenMinion 0.1 SDK)

An agent that triages hackathon/bounty deadlines: urgency windows,
fee/KYC/X-post red-line blockers, and a prioritised action brief.
Built by OYOLO for Cortensor Hackathon #5 ($1,150 pool in $COR;
DoraHacks deadline 2026-12-19 15:59 CST; docs:
https://docs-v2.cortensor.network/ecosystem/hackathon-5/).

## Run (working example)

```bash
./run.sh        # venv + openminion==0.1.26 + echo config + example run
# or manually:
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
export OPENMINION_HOME=$PWD OPENMINION_DATA_ROOT=$PWD/.openminion
.venv/bin/openminion config init --provider echo   # credential-free demo
.venv/bin/python deadline_sentinel.py --input examples/opportunities.json
.venv/bin/python -m pytest -q                      # 145 tests
# deterministic core only (no SDK, no provider called):
python3 deadline_sentinel.py --input examples/opportunities.json --no-agent
```

Sample input: `examples/opportunities.json`; deterministic captured
output: `examples/sample-output.json` (generated with `--no-agent
--now 2026-12-18T02:22:04+00:00`, so no provider was called and the
output says so). `examples/invalid-opportunities.json` demonstrates
naive/invalid deadlines and missing/extra fields. For a real
model-backed run configure a provider first, e.g.
`openminion setup --provider openrouter` (free-tier key) or
`--provider cortensor-portal`, then re-run the same command — no code
change needed; pass `--provider-name <name>` so the output records
which provider actually ran. **Honest status: a real-model run is a
one-command provider swap, not yet recorded (see STATUS.md); the
earlier echo/demo capture is described there, and current output
never hard-labels a provider that was not called.**

## Output contract

Stdout is always exactly one JSON document (`schema_version: 2`) with
`rows`, top-level `warnings`/`errors`, and `provider` metadata
(`{"name": "N/A", "called": false}` unless an agent run really
happened). Bad input never crashes the brief: naive deadlines are
assumed UTC with a warning, unparseable deadlines get
`urgency: "unknown"` plus a per-row error, items missing required
fields are skipped with a structured error, and unknown extra fields
are ignored with a warning. A UTF-8 BOM on the input is accepted.
Row fields are sanitised to schema types (finite numbers, booleans,
string-or-null deadline), so the output is strict JSON. Exit code is
0, or 2 when any input error was reported — top-level or per-row
(the JSON is still printed).

Urgency windows: `hours_left <= 0` closed (exactly 0 = no time left
to act, not actionable), `(0, 24]` critical, `(24, 72]` urgent,
`(72, 336]` soon, `> 336` later. An entry fee of exactly $2 is
allowed; above $2 is a blocker. Rows sort by exact (unrounded) time
left: actionable first (soonest first), then non-actionable rows
still in the future, then closed (most recently closed first), then
unknown deadlines; prize (desc) and name break exact ties.
`hours_left` is rounded to 4 decimals for display only.

## OpenMinion SDK workflow

See `docs/SDK_WORKFLOW.md`. In short: `from openminion import Agent,
tool`; `@tool(min_scope="READ_ONLY", idempotent=True)` registers
`deadline_brief` so the default action policy runs it without a
confirmation prompt; `Agent(instructions=..., tools=[deadline_brief],
session_id="deadline-sentinel-demo")` context manager;
`agent.run(prompt)` → `result.text` / `result.session_id`, session
persisted under `.openminion/state/`. Deterministic classification is
pure Python (`classify`, `build_brief`) so it is unit-testable offline.

## Building Blocks Tested

See `docs/BUILDING_BLOCKS_TESTED.md` (config/providers, tools +
permissions, sessions, diagnostics, plus two rough edges found).

## What We Learned

See `docs/WHAT_WE_LEARNED.md`.

## Demo video

`docs/demo/deadline-sentinel-demo.mp4` (89s): walkthrough of the
example run and test suite, honestly labelled echo/demo provider.
Re-record with a real provider before final submission if possible
(script in `docs/demo/VIDEO-SCRIPT.md`).

## Contributing

See `CONTRIBUTING.md`. CI (`.github/workflows/ci.yml`) runs the test
suite on Python 3.11/3.12 plus a single-JSON CLI smoke test.

## License

MIT (see LICENSE).
