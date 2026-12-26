# Contributing

Thanks for helping improve DeadlineSentinel.

## Setup

The deterministic core (`classify`, `build_brief`, `parse_opportunities`)
is pure Python 3.11+ standard library and needs no credentials. The
OpenMinion SDK is optional: without it the CLI still emits the brief
and reports `"provider": {"name": "N/A", "called": false}`.

```bash
python3 -m venv .venv
.venv/bin/pip install pytest          # tests only
.venv/bin/python -m pytest -q
.venv/bin/python deadline_sentinel.py --input examples/opportunities.json --no-agent
```

Install `requirements.txt` instead if you also want the OpenMinion
agent run.

## Ground rules

- **Never crash on bad input.** Naive/invalid deadlines, missing or
  extra fields, and malformed JSON must surface as structured
  `warnings`/`errors` in the single JSON output, not exceptions.
- **Keep the output one JSON document.** No trailing prose on stdout;
  diagnostics belong in `warnings`/`errors`.
- **Honest provider metadata.** Only report a provider name when a
  real agent run happened; otherwise report `"N/A"` with
  `"called": false`. Never hard-label a provider.
- **Boundary semantics are contract:** `hours_left <= 0` is `closed`
  (exactly 0 = no time left), `(0, 24]` critical, `(24, 72]` urgent,
  `(72, 336]` soon, `> 336` later; an entry fee of exactly $2 is
  allowed, anything above is a blocker. Changing these needs a test
  update and a note in the PR.
- Add or update tests for every behaviour change, including boundary
  cases. Do not commit credentials, `.venv/`, or `.openminion/` state.
