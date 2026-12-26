"""Edge-case tests: boundary/exception input, timezones, priority
ordering, and structured-output schema validation.

These complement test_deadline_sentinel.py. Several tests are
regressions for bugs found in this pass (sorting on rounded
hours_left, non-strict-JSON row values, BOM input rejected, CLI
exit 0 despite a row error, silent naive reference time).
"""
import contextlib
import copy
import io
import json
import math
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from deadline_sentinel import (
    Opportunity, build_brief, classify, deadline_brief, main,
    parse_deadline, parse_opportunities,
)

NOW = datetime(2026, 12, 14, 2, 30, tzinfo=timezone.utc)
ROOT = Path(__file__).parent


def at(hours):
    return (NOW + timedelta(hours=hours)).isoformat()


def item(**over):
    base = {"name": "a", "prize_usd": 100, "deadline_iso": at(48)}
    base.update(over)
    return base


# --- schema validator -----------------------------------------------------

BRIEF_KEYS = {"schema_version", "generated_at", "total", "actionable",
              "critical", "rows", "warnings", "errors", "provider"}
ROW_KEYS = {"name", "prize_usd", "deadline_iso", "entry_fee_usd",
            "kyc_upfront", "requires_x_post", "hours_left", "urgency",
            "blockers", "actionable", "ev_proxy", "warnings", "errors"}
URGENCIES = {"critical", "urgent", "soon", "later", "closed", "unknown"}


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) \
        and math.isfinite(v)


def assert_issue(issue):
    assert isinstance(issue, dict)
    assert isinstance(issue["code"], str) and issue["code"]
    assert isinstance(issue["message"], str) and issue["message"]
    assert set(issue) <= {"code", "message", "index", "fields"}
    if "index" in issue:
        assert isinstance(issue["index"], int)
    if "fields" in issue:
        assert all(isinstance(f, str) for f in issue["fields"])


def assert_brief_schema(brief):
    """Validate the structured-output contract and its invariants."""
    assert set(brief) in (BRIEF_KEYS, BRIEF_KEYS | {"agent"})
    assert brief["schema_version"] == 2
    generated = datetime.fromisoformat(brief["generated_at"])
    assert generated.tzinfo is not None
    assert brief["total"] == len(brief["rows"])
    assert brief["actionable"] == sum(r["actionable"] for r in brief["rows"])
    # critical = actionable critical rows, in row (priority) order
    assert brief["critical"] == [r["name"] for r in brief["rows"]
                                  if r["urgency"] == "critical"
                                  and r["actionable"]]
    assert set(brief["provider"]) == {"name", "called"}
    assert isinstance(brief["provider"]["name"], str)
    assert isinstance(brief["provider"]["called"], bool)
    for issue in brief["warnings"] + brief["errors"]:
        assert_issue(issue)
    for row in brief["rows"]:
        assert set(row) == ROW_KEYS
        assert isinstance(row["name"], str)
        assert _is_number(row["prize_usd"]) and row["prize_usd"] >= 0
        assert row["deadline_iso"] is None or isinstance(row["deadline_iso"], str)
        assert _is_number(row["entry_fee_usd"]) and row["entry_fee_usd"] >= 0
        assert isinstance(row["kyc_upfront"], bool)
        assert isinstance(row["requires_x_post"], bool)
        assert row["urgency"] in URGENCIES
        assert all(isinstance(b, str) for b in row["blockers"])
        assert isinstance(row["actionable"], bool)
        assert _is_number(row["ev_proxy"])
        for issue in row["warnings"] + row["errors"]:
            assert_issue(issue)
        # hours_left is null exactly for unknown deadlines
        assert (row["hours_left"] is None) == (row["urgency"] == "unknown")
        if row["hours_left"] is not None:
            assert _is_number(row["hours_left"])
        if row["actionable"]:
            assert row["hours_left"] > 0
            assert not row["blockers"] and not row["errors"]
            assert row["ev_proxy"] == row["prize_usd"]
            assert row["urgency"] in {"critical", "urgent", "soon", "later"}
        else:
            assert row["ev_proxy"] == 0
        if row["urgency"] == "closed":
            assert row["hours_left"] <= 0 and not row["actionable"]
    # Strict JSON: no NaN/Infinity tokens, round-trips unchanged.
    text = json.dumps(brief, allow_nan=False)
    assert json.loads(text, parse_constant=_reject_constant) == brief


def _reject_constant(value):
    raise AssertionError(f"non-strict JSON constant in output: {value}")


# --- boundary / exception input: parse_opportunities ----------------------

@pytest.mark.parametrize("data", [None, 0, 3.5, "x", True, {"opportunities": {}},
                                  {"opportunities": None}, {"rows": []}])
def test_top_level_non_list_shapes(data):
    opps, _, errors = parse_opportunities(data)
    assert opps == [] and [e["code"] for e in errors] == ["invalid_input"]


def test_empty_inputs_are_valid():
    assert parse_opportunities([]) == ([], [], [])
    assert parse_opportunities({"opportunities": []}) == ([], [], [])
    brief = build_brief([], NOW)
    assert brief["total"] == brief["actionable"] == 0
    assert brief["rows"] == brief["critical"] == []
    assert_brief_schema(brief)


@pytest.mark.parametrize("bad_item", [None, 42, "x", [item()], True])
def test_non_object_items_skipped(bad_item):
    opps, _, errors = parse_opportunities([bad_item, item()])
    assert [o.name for o in opps] == ["a"]
    assert errors[0]["code"] == "invalid_item" and errors[0]["index"] == 0


@pytest.mark.parametrize("prize,ok", [
    (0, True), (0.0, True), ("100", True), (" 1e3 ", True), (".5", True),
    ("+5", True), (-0.01, False), (None, False), (True, False),
    (float("nan"), False), (float("inf"), False), ("nan", False),
    ("inf", False), ("1,000", False), ("$5", False), ("", False),
    ([100], False), ({"v": 100}, False),
])
def test_prize_value_matrix(prize, ok):
    opps, _, errors = parse_opportunities([item(prize_usd=prize)])
    assert bool(opps) is ok
    if not ok:
        assert errors[0]["code"] == "invalid_prize_usd"


@pytest.mark.parametrize("fee,ok", [(0, True), (2, True), ("1.5", True),
                                    (-1, False), (None, False), (False, False),
                                    ("free", False)])
def test_fee_value_matrix(fee, ok):
    opps, _, errors = parse_opportunities([item(entry_fee_usd=fee)])
    assert bool(opps) is ok
    if not ok:
        assert errors[0]["code"] == "invalid_entry_fee_usd"


@pytest.mark.parametrize("flag", [0, 1, "true", "false", None, []])
def test_flags_must_be_real_booleans(flag):
    opps, _, errors = parse_opportunities([item(kyc_upfront=flag)])
    assert opps == [] and errors[0]["code"] == "invalid_flag"


@pytest.mark.parametrize("name", ["", "   ", None, 123, ["a"]])
def test_invalid_names(name):
    opps, _, errors = parse_opportunities([item(name=name)])
    assert opps == [] and errors[0]["code"] == "invalid_name"


def test_name_whitespace_stripped_and_duplicates_kept():
    opps, _, errors = parse_opportunities(
        [item(name="  dup  "), item(name="dup")])
    assert [o.name for o in opps] == ["dup", "dup"] and not errors


@pytest.mark.parametrize("deadline", [None, 12345, ["2026-12-20"], {"d": 1},
                                      "", "garbage"])
def test_bad_deadline_kept_as_unknown_row_not_skipped(deadline):
    # Design: unparseable deadline -> row kept, urgency unknown.
    opps, _, errors = parse_opportunities([item(deadline_iso=deadline)])
    assert len(opps) == 1 and not errors
    brief = build_brief(opps, NOW)
    row = brief["rows"][0]
    assert row["urgency"] == "unknown" and row["hours_left"] is None
    assert row["errors"][0]["code"] == "invalid_deadline"
    assert_brief_schema(brief)


def test_parse_does_not_mutate_input():
    data = [item(extra=1), {"name": "broken"}]
    snapshot = copy.deepcopy(data)
    parse_opportunities(data)
    assert data == snapshot


# --- boundary / exception input: direct Opportunity construction ----------

def test_direct_invalid_opportunity_sanitised_to_schema():
    # Regression: NaN/Infinity/datetime values used to leak into rows,
    # producing non-strict JSON or crashing json.dumps entirely.
    brief = build_brief([
        Opportunity("nan-prize", float("nan"), at(48)),
        Opportunity("inf-fee", 100, at(48), entry_fee_usd=float("inf")),
        Opportunity("dt-deadline", 100, NOW),
        Opportunity(123, 100, at(48)),
        Opportunity("string-flag", 100, at(48), kyc_upfront="false"),
        Opportunity("string-numbers", "100", at(48), entry_fee_usd="1.5"),
    ], NOW)
    assert_brief_schema(brief)
    by_name = {r["name"]: r for r in brief["rows"]}
    assert by_name["nan-prize"]["prize_usd"] == 0.0
    assert by_name["inf-fee"]["entry_fee_usd"] == 0.0
    assert by_name["dt-deadline"]["deadline_iso"] is None
    assert by_name[""]["errors"][0]["code"] == "invalid_name"
    # "false" the string must not become a KYC blocker.
    assert by_name["string-flag"]["blockers"] == []
    assert by_name["string-flag"]["kyc_upfront"] is False
    assert by_name["string-flag"]["errors"][0]["code"] == "invalid_flag"
    assert by_name["string-numbers"]["prize_usd"] == 100.0
    assert by_name["string-numbers"]["actionable"]


def test_zero_prize_and_fee_over_prize_still_actionable():
    r = classify(Opportunity("free", 0, at(48), entry_fee_usd=2), NOW)
    assert r["actionable"] and r["ev_proxy"] == 0


def test_blocker_order_fee_kyc_x():
    r = classify(Opportunity("all", 100, at(48), entry_fee_usd=3,
                             kyc_upfront=True, requires_x_post=True), NOW)
    assert len(r["blockers"]) == 3
    assert "entry fee" in r["blockers"][0]
    assert "KYC" in r["blockers"][1] and "X post" in r["blockers"][2]


# --- boundary / exception input: deadline_brief tool ----------------------

@pytest.mark.parametrize("payload", ["", "   ", "{", "123", "null", '"x"',
                                     "true", "[1,2]"])
def test_tool_scalar_or_broken_json_single_document(payload):
    brief = json.loads(deadline_brief(payload))
    assert_brief_schema(brief)
    assert brief["errors"]  # something was reported, nothing raised


@pytest.mark.parametrize("payload", [None, 42, ["x"], {"a": 1}])
def test_tool_non_string_input(payload):
    brief = json.loads(deadline_brief(payload))
    assert brief["errors"][0]["code"] == "invalid_json"
    assert_brief_schema(brief)


def test_tool_bom_prefixed_json_accepted():
    # Regression: BOM (common from Windows editors) was invalid_json.
    payload = "\ufeff" + json.dumps([item()])
    brief = json.loads(deadline_brief(payload))
    assert brief["total"] == 1 and not brief["errors"]


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_tool_non_finite_json_numbers_rejected(constant):
    payload = ('[{"name":"a","prize_usd":%s,"deadline_iso":"%s"}]'
               % (constant, at(48)))
    brief = json.loads(deadline_brief(payload))
    assert brief["total"] == 0
    assert brief["errors"][0]["code"] == "invalid_prize_usd"
    assert_brief_schema(brief)


def test_tool_unicode_and_control_chars_roundtrip():
    name = "比赛 🎯\nline2\t\"quoted\""
    brief = json.loads(deadline_brief(json.dumps([item(name=name)])))
    assert brief["rows"][0]["name"] == name.strip()
    assert_brief_schema(brief)


# --- timezones --------------------------------------------------------------

@pytest.mark.parametrize("deadline", [
    "2026-12-15T02:30:00Z",
    "2026-12-15T02:30:00z",
    "2026-12-15T02:30:00+00:00",
    "2026-12-15T10:30:00+08:00",
    "2026-12-14T21:30:00-05:00",
    "2026-12-15T08:00:00+05:30",    # half-hour offset
    "2026-12-15T16:15:00+13:45",    # Chatham-style 45-min offset
    "2026-12-15 02:30:00+00:00",    # space separator
    "2026-12-15T02:30+00:00",       # no seconds
])
def test_same_instant_many_representations(deadline):
    r = classify(Opportunity("tz", 100, deadline), NOW)
    assert r["hours_left"] == 24 and r["urgency"] == "critical"
    assert not r["warnings"] and not r["errors"]


def test_now_in_other_timezone():
    now_cst = datetime.fromisoformat("2026-12-14T10:30:00+08:00")
    r = classify(Opportunity("tz", 100, "2026-12-15T02:30:00Z"), now_cst)
    assert r["hours_left"] == 24


def test_dateline_crossing_offsets():
    # Deadline wall-clock is "earlier" than now but a day ahead in UTC.
    r = classify(Opportunity("dl", 100, "2026-12-14T01:30:00-12:00"), NOW)
    assert r["hours_left"] == 11 and r["urgency"] == "critical"


def test_dst_transition_uses_absolute_time():
    # US spring-forward 2026-03-08: 01:30-08:00 -> 03:30-07:00 is 1h
    # of absolute time, not the 2h the wall clocks suggest.
    now = datetime.fromisoformat("2026-03-08T01:30:00-08:00")
    r = classify(Opportunity("dst", 100, "2026-03-08T03:30:00-07:00"), now)
    assert r["hours_left"] == 1


@pytest.mark.parametrize("deadline,ok", [
    ("2028-02-29T00:00:00Z", True),    # leap day
    ("2026-02-29T00:00:00Z", False),   # not a leap year
    ("2026-12-20T00:00:00+14:00", True),
    ("2026-12-20T00:00:00+24:00", False),
    ("2026-12-20T23:59:60Z", False),   # leap second not ISO-parsed
    ("2026-12-20T00:00:00.500Z", True),
    (" 2026-12-20T00:00:00Z ", True),  # surrounding whitespace
])
def test_deadline_parse_edges(deadline, ok):
    dt, _, errors = parse_deadline(deadline)
    assert (dt is not None) is ok
    assert bool(errors) is not ok


def test_fractional_seconds_boundary():
    # 24h + 1s is urgent, and display rounding must not hide that.
    deadline = (NOW + timedelta(hours=24, seconds=1)).isoformat()
    r = classify(Opportunity("frac", 100, deadline), NOW)
    assert r["urgency"] == "urgent" and r["hours_left"] > 24


def test_naive_now_build_brief_warns_once_at_top_level():
    # Regression: build_brief silently assumed UTC for a naive now.
    brief = build_brief([Opportunity("a", 100, at(24)),
                         Opportunity("b", 100, at(48))],
                        NOW.replace(tzinfo=None))
    assert [w["code"] for w in brief["warnings"]] == ["naive_now_assumed_utc"]
    assert all(not r["warnings"] for r in brief["rows"])
    assert brief["generated_at"].endswith("+00:00")
    assert_brief_schema(brief)


def test_generated_at_preserves_now_offset():
    now_cst = datetime.fromisoformat("2026-12-14T10:30:00+08:00")
    brief = build_brief([], now_cst)
    assert brief["generated_at"] == "2026-12-14T10:30:00+08:00"


# --- priority ordering --------------------------------------------------------

def names(brief):
    return [r["name"] for r in brief["rows"]]


def test_sort_uses_exact_hours_not_rounded_display():
    # Regression: both display 24.0h at 1dp; the sooner row used to
    # lose to the bigger prize.
    brief = build_brief([
        Opportunity("later-big", 10000, at(24.04)),
        Opportunity("sooner-small", 1, at(24.01)),
    ], NOW)
    assert names(brief) == ["sooner-small", "later-big"]


def test_sort_categories_actionable_blocked_closed_unknown():
    brief = build_brief([
        Opportunity("unknown", 99999, "garbage"),
        Opportunity("closed", 99999, at(-1)),
        Opportunity("blocked-future", 1, at(1), kyc_upfront=True),
        Opportunity("open-later", 1, at(200)),
    ], NOW)
    assert names(brief) == ["open-later", "blocked-future",
                            "closed", "unknown"]


def test_sort_soonest_beats_biggest_prize():
    brief = build_brief([
        Opportunity("later-huge", 10**9, at(100)),
        Opportunity("soon-tiny", 1, at(2)),
    ], NOW)
    assert names(brief) == ["soon-tiny", "later-huge"]


def test_sort_ties_prize_desc_then_name_asc():
    brief = build_brief([
        Opportunity("b-name", 100, at(48)),
        Opportunity("a-name", 100, at(48)),
        Opportunity("big-prize", 200, at(48)),
    ], NOW)
    assert names(brief) == ["big-prize", "a-name", "b-name"]


def test_sort_same_instant_different_timezones_tie_on_prize():
    brief = build_brief([
        Opportunity("utc-small", 10, "2026-12-16T02:30:00Z"),
        Opportunity("cst-big", 20, "2026-12-16T10:30:00+08:00"),
    ], NOW)
    assert names(brief) == ["cst-big", "utc-small"]
    assert brief["rows"][0]["hours_left"] == brief["rows"][1]["hours_left"]


def test_sort_closed_most_recently_closed_first():
    brief = build_brief([
        Opportunity("closed-long-ago", 100, at(-500)),
        Opportunity("closed-just-now", 1, at(-0.5)),
        Opportunity("closed-yesterday", 50, at(-24)),
    ], NOW)
    assert names(brief) == ["closed-just-now", "closed-yesterday",
                            "closed-long-ago"]


def test_sort_unknown_last_ordered_by_prize_then_name():
    brief = build_brief([
        Opportunity("unknown-small", 1, "garbage"),
        Opportunity("unknown-big", 1000, "also-garbage"),
        Opportunity("open", 1, at(500)),
    ], NOW)
    assert names(brief) == ["open", "unknown-big", "unknown-small"]


def test_critical_list_actionable_only_in_priority_order():
    brief = build_brief([
        Opportunity("crit-later", 100, at(20)),
        Opportunity("crit-blocked", 100, at(1), entry_fee_usd=50),
        Opportunity("crit-sooner", 100, at(2)),
        Opportunity("urgent-not-critical", 100, at(30)),
    ], NOW)
    assert brief["critical"] == ["crit-sooner", "crit-later"]


def test_sort_does_not_mutate_input_order():
    opps = [Opportunity("later", 1, at(100)), Opportunity("soon", 1, at(1))]
    build_brief(opps, NOW)
    assert [o.name for o in opps] == ["later", "soon"]


def test_hours_left_display_never_contradicts_urgency():
    # Just past each boundary the displayed value must show it.
    for hours, urgency in [(0.04, "critical"), (24.04, "urgent"),
                           (72.04, "soon"), (336.04, "later")]:
        r = classify(Opportunity("x", 100, at(hours)), NOW)
        assert r["urgency"] == urgency
        assert r["hours_left"] == pytest.approx(hours, abs=0.001)
        assert r["actionable"]
    r = classify(Opportunity("x", 100, at(-0.04)), NOW)
    assert r["urgency"] == "closed" and r["hours_left"] < 0


# --- structured output schema -------------------------------------------------

def test_schema_mixed_brief():
    brief = build_brief([
        Opportunity("open", 100, at(10)),
        Opportunity("blocked", 100, at(10), kyc_upfront=True),
        Opportunity("closed", 100, at(-10)),
        Opportunity("unknown", 100, "garbage"),
        Opportunity("naive", 100, "2026-12-20T00:00:00"),
    ], NOW, warnings=[{"code": "w", "message": "m"}],
        errors=[{"code": "e", "message": "m", "index": 3}])
    assert_brief_schema(brief)


def test_schema_provider_normalisation():
    assert build_brief([], NOW)["provider"] == {"name": "N/A", "called": False}
    assert build_brief([], NOW, provider={"name": "X"})["provider"] == \
        {"name": "X", "called": False}
    assert build_brief([], NOW, provider="X")["provider"] == \
        {"name": "N/A", "called": False}
    assert build_brief([], NOW, provider={"name": "X", "called": True})[
        "provider"] == {"name": "X", "called": True}
    # A truthy non-bool must not claim a provider was called.
    assert build_brief([], NOW, provider={"name": "X", "called": "yes"})[
        "provider"]["called"] is False


def test_schema_warnings_errors_passthrough_types():
    brief = build_brief([], NOW, warnings="abc", errors={"code": "e",
                                                          "message": "m"})
    assert brief["warnings"] == []          # not ['a', 'b', 'c']
    assert brief["errors"] == [{"code": "e", "message": "m"}]
    assert_brief_schema(brief)


def test_sample_output_matches_golden_generation():
    data = json.loads((ROOT / "examples" / "opportunities.json").read_text())
    opps, warnings, errors = parse_opportunities(data)
    brief = build_brief(opps, datetime.fromisoformat(
        "2026-12-18T02:22:04+00:00"), warnings=warnings, errors=errors)
    golden = json.loads((ROOT / "examples" / "sample-output.json").read_text())
    assert brief == golden
    assert_brief_schema(golden)


def test_invalid_example_file_schema():
    data = json.loads(
        (ROOT / "examples" / "invalid-opportunities.json").read_text())
    opps, warnings, errors = parse_opportunities(data)
    brief = build_brief(opps, NOW, warnings=warnings, errors=errors)
    assert_brief_schema(brief)
    assert brief["warnings"] and brief["errors"]


# --- CLI (main) edges -----------------------------------------------------------

def run_main(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = main(argv)
    return code, json.loads(buf.getvalue())


def write_tmp(tmp, content, name="in.json"):
    path = Path(tmp) / name
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)
    return str(path)


def test_main_bom_input_file_accepted():
    with tempfile.TemporaryDirectory() as tmp:
        payload = b"\xef\xbb\xbf" + json.dumps([item()]).encode()
        code, brief = run_main(["--input", write_tmp(tmp, payload),
                                "--no-agent", "--now", NOW.isoformat()])
    assert code == 0 and brief["total"] == 1
    assert_brief_schema(brief)


def test_main_row_error_is_exit_2():
    # Regression: an unparseable deadline row used to exit 0.
    with tempfile.TemporaryDirectory() as tmp:
        path = write_tmp(tmp, json.dumps([item(deadline_iso="garbage")]))
        code, brief = run_main(["--input", path, "--no-agent",
                                "--now", NOW.isoformat()])
    assert code == 2
    assert brief["errors"] == []
    assert brief["rows"][0]["errors"][0]["code"] == "invalid_deadline"
    assert_brief_schema(brief)


def test_main_naive_and_invalid_now():
    with tempfile.TemporaryDirectory() as tmp:
        path = write_tmp(tmp, json.dumps([item()]))
        code, brief = run_main(["--input", path, "--no-agent",
                                "--now", "2026-12-14T02:30:00"])
        assert code == 0
        assert [w["code"] for w in brief["warnings"]] == \
            ["naive_now_assumed_utc"]
        code, brief = run_main(["--input", path, "--no-agent",
                                "--now", "not-a-time"])
        assert code == 2
        assert brief["errors"][0]["code"] == "invalid_now"
        assert_brief_schema(brief)


def test_main_provider_name_without_agent_stays_na():
    with tempfile.TemporaryDirectory() as tmp:
        path = write_tmp(tmp, json.dumps([item()]))
        code, brief = run_main(["--input", path, "--no-agent",
                                "--now", NOW.isoformat(),
                                "--provider-name", "some-provider"])
    assert code == 0
    assert brief["provider"] == {"name": "N/A", "called": False}


def test_main_directory_and_empty_list_input():
    with tempfile.TemporaryDirectory() as tmp:
        code, brief = run_main(["--input", tmp, "--no-agent"])
        assert code == 2
        assert brief["errors"][0]["code"] == "input_unreadable"
        assert_brief_schema(brief)
        path = write_tmp(tmp, "[]")
        code, brief = run_main(["--input", path, "--no-agent",
                                "--now", NOW.isoformat()])
        assert code == 0 and brief["total"] == 0
        assert_brief_schema(brief)
