import contextlib
import io
import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import deadline_sentinel
from deadline_sentinel import (
    Opportunity, build_brief, classify, deadline_brief, main,
    parse_deadline, parse_opportunities,
)

NOW = datetime(2026, 12, 14, 2, 30, tzinfo=timezone.utc)


def at(hours):
    return (NOW + timedelta(hours=hours)).isoformat()


# --- original behaviour -------------------------------------------------

def test_critical_window():
    r = classify(Opportunity("A", 100, "2026-12-14T20:00:00+00:00"), NOW)
    assert r["urgency"] == "critical" and r["actionable"]


def test_closed():
    r = classify(Opportunity("B", 100, "2026-12-13T20:00:00+00:00"), NOW)
    assert r["urgency"] == "closed" and not r["actionable"]


def test_fee_blocker():
    r = classify(Opportunity("C", 500000, "2026-12-20T00:00:00+00:00",
                             entry_fee_usd=19), NOW)
    assert not r["actionable"] and r["ev_proxy"] == 0
    assert any("entry fee" in b for b in r["blockers"])


def test_kyc_and_x_blockers():
    r = classify(Opportunity("D", 100, "2026-12-20T00:00:00+00:00",
                             kyc_upfront=True, requires_x_post=True), NOW)
    assert len(r["blockers"]) == 2


def test_brief_sorts_actionable_first():
    brief = build_brief([
        Opportunity("blocked", 9999, "2026-12-15T00:00:00+00:00",
                    entry_fee_usd=50),
        Opportunity("open", 100, "2026-12-25T00:00:00+00:00"),
    ], NOW)
    assert brief["rows"][0]["name"] == "open"
    assert brief["actionable"] == 1


def test_micro_fee_allowed():
    r = classify(Opportunity("E", 100, "2026-12-20T00:00:00+00:00",
                             entry_fee_usd=2), NOW)
    assert r["actionable"]


# --- boundary semantics: 0 / 24 / 72 / 336h and the $2 fee line ---------

def test_exactly_zero_hours_is_closed_not_actionable():
    r = classify(Opportunity("zero", 100, at(0)), NOW)
    assert r["hours_left"] == 0
    assert r["urgency"] == "closed" and not r["actionable"]
    assert r["ev_proxy"] == 0


def test_urgency_boundaries_are_inclusive_upper():
    cases = [
        (0.5, "critical"), (24, "critical"), (24.5, "urgent"),
        (72, "urgent"), (72.5, "soon"), (336, "soon"), (336.5, "later"),
        (-0.5, "closed"),
    ]
    for hours, expected in cases:
        r = classify(Opportunity("x", 100, at(hours)), NOW)
        assert r["urgency"] == expected, (hours, r)
        assert r["actionable"] is (hours > 0)


def test_fee_boundary_two_dollars():
    assert classify(Opportunity("a", 100, at(48), entry_fee_usd=2), NOW)["actionable"]
    assert classify(Opportunity("b", 100, at(48), entry_fee_usd=1.99), NOW)["actionable"]
    over = classify(Opportunity("c", 100, at(48), entry_fee_usd=2.01), NOW)
    assert not over["actionable"] and over["blockers"]


# --- robust time parsing --------------------------------------------------

def test_naive_deadline_assumed_utc_with_warning():
    r = classify(Opportunity("naive", 100, "2026-12-15T02:30:00"), NOW)
    assert r["hours_left"] == 24 and r["urgency"] == "critical"
    assert r["actionable"]
    assert [w["code"] for w in r["warnings"]] == ["naive_deadline_assumed_utc"]
    assert r["errors"] == []


def test_z_suffix_and_offset_deadlines():
    z = classify(Opportunity("z", 100, "2026-12-15T02:30:00Z"), NOW)
    assert z["hours_left"] == 24 and not z["warnings"]
    offset = classify(Opportunity("o", 100, "2026-12-15T10:30:00+08:00"), NOW)
    assert offset["hours_left"] == 24


def test_invalid_deadline_does_not_crash():
    for bad in ["not-a-date", "", "2026-13-40T99:99:00+00:00", None, 12345]:
        r = classify(Opportunity("bad", 100, bad), NOW)
        assert r["urgency"] == "unknown"
        assert r["hours_left"] is None
        assert not r["actionable"] and r["ev_proxy"] == 0
        assert r["errors"] and r["errors"][0]["code"] == "invalid_deadline"


def test_naive_now_assumed_utc():
    r = classify(Opportunity("a", 100, at(24)), NOW.replace(tzinfo=None))
    assert r["hours_left"] == 24
    assert any(w["code"] == "naive_now_assumed_utc" for w in r["warnings"])


def test_parse_deadline_date_only():
    dt, warnings, errors = parse_deadline("2026-12-20")
    assert dt == datetime(2026, 12, 20, tzinfo=timezone.utc)
    assert warnings and not errors


# --- missing / extra / invalid fields -------------------------------------

def test_missing_and_extra_fields():
    opps, warnings, errors = parse_opportunities([
        {"name": "ok", "prize_usd": 100, "deadline_iso": at(48),
         "surprise": True, "url": "https://example.invalid"},
        {"name": "no-prize", "deadline_iso": at(48)},
        {"prize_usd": 100, "deadline_iso": at(48)},
        "not-an-object",
    ])
    assert [o.name for o in opps] == ["ok"]
    assert warnings[0]["code"] == "unknown_fields_ignored"
    assert warnings[0]["fields"] == ["surprise", "url"]
    codes = [(e["index"], e["code"]) for e in errors]
    assert codes == [(1, "missing_fields"), (2, "missing_fields"),
                     (3, "invalid_item")]


def test_invalid_field_values_are_reported_not_raised():
    opps, _, errors = parse_opportunities([
        {"name": "  ", "prize_usd": 100, "deadline_iso": at(48)},
        {"name": "neg", "prize_usd": -5, "deadline_iso": at(48)},
        {"name": "fee", "prize_usd": 100, "deadline_iso": at(48),
         "entry_fee_usd": "free"},
        {"name": "flag", "prize_usd": 100, "deadline_iso": at(48),
         "kyc_upfront": "yes"},
        {"name": "bool-prize", "prize_usd": True, "deadline_iso": at(48)},
    ])
    assert opps == []
    assert [e["code"] for e in errors] == [
        "invalid_name", "invalid_prize_usd", "invalid_entry_fee_usd",
        "invalid_flag", "invalid_prize_usd"]


def test_top_level_shapes():
    opps, _, errors = parse_opportunities(
        {"opportunities": [{"name": "a", "prize_usd": 1,
                            "deadline_iso": at(48)}]})
    assert len(opps) == 1 and not errors
    opps, _, errors = parse_opportunities({"nope": []})
    assert opps == [] and errors[0]["code"] == "invalid_input"
    opps, _, errors = parse_opportunities(None)
    assert opps == [] and errors[0]["code"] == "invalid_input"


# --- structured single-JSON output / provider metadata --------------------

def test_brief_schema_and_provider_na_by_default():
    brief = build_brief([Opportunity("a", 100, at(48))], NOW)
    assert brief["schema_version"] == 2
    assert brief["warnings"] == [] and brief["errors"] == []
    # No provider was called: must say N/A, never a hard-coded label.
    assert brief["provider"] == {"name": "N/A", "called": False}
    json.dumps(brief)  # fully JSON-serialisable


def test_deadline_brief_tool_always_single_json():
    out = deadline_brief(json.dumps([
        {"name": "a", "prize_usd": 100, "deadline_iso": at(48), "extra": 1},
        {"name": "broken"},
    ]))
    brief = json.loads(out)  # parses as exactly one JSON document
    assert brief["total"] == 1
    assert brief["provider"] == {"name": "N/A", "called": False}
    assert brief["warnings"][0]["code"] == "unknown_fields_ignored"
    assert brief["errors"][0]["code"] == "missing_fields"


def test_deadline_brief_invalid_json():
    brief = json.loads(deadline_brief("{not json"))
    assert brief["total"] == 0 and brief["rows"] == []
    assert brief["errors"][0]["code"] == "invalid_json"
    assert brief["provider"]["name"] == "N/A"


def test_unknown_deadline_sorts_last_and_prize_breaks_ties():
    brief = build_brief([
        Opportunity("unknown", 99999, "garbage"),
        Opportunity("small", 10, at(48)),
        Opportunity("big", 1000, at(48)),
        Opportunity("soon", 1, at(1)),
    ], NOW)
    assert [r["name"] for r in brief["rows"]] == [
        "soon", "big", "small", "unknown"]


def _run_main(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = main(argv)
    return code, buf.getvalue()


def test_main_no_agent_single_json_provider_na():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "in.json"
        path.write_text(json.dumps(
            [{"name": "a", "prize_usd": 100, "deadline_iso": at(48)}]))
        code, out = _run_main(["--input", str(path), "--no-agent",
                               "--now", NOW.isoformat()])
    assert code == 0
    brief = json.loads(out)  # one JSON document, no trailing text
    assert brief["provider"] == {"name": "N/A", "called": False}
    assert "agent" not in brief
    assert brief["rows"][0]["urgency"] == "urgent"


def test_main_bad_input_still_single_json_exit_2():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "in.json"
        path.write_text("{broken")
        code, out = _run_main(["--input", str(path), "--no-agent"])
        code2, out2 = _run_main(["--input", str(Path(tmp) / "missing.json"),
                                 "--no-agent"])
    assert code == 2 and json.loads(out)["errors"][0]["code"] == "invalid_json"
    assert code2 == 2
    assert json.loads(out2)["errors"][0]["code"] == "input_unreadable"


def test_main_agent_unavailable_is_warning_not_fake_provider():
    # Without the SDK (or with it failing) the provider must stay N/A.
    original = deadline_sentinel.Agent
    deadline_sentinel.Agent = None
    try:
        code, out = _run_main(["--now", NOW.isoformat()])
    finally:
        deadline_sentinel.Agent = original
    assert code == 0
    brief = json.loads(out)
    assert brief["provider"] == {"name": "N/A", "called": False}
    assert any(w["code"] == "sdk_unavailable" for w in brief["warnings"])
