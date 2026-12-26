"""DeadlineSentinel: an OpenMinion 0.1 SDK agent for Cortensor Hackathon #5.

Workflow: given a list of hackathon/bounty deadlines, classify urgency,
flag fee/KYC red lines, and emit a prioritised action brief. The agent
runtime (sessions, tools, permissions) is OpenMinion; the deterministic
classification lives in pure functions so it is unit-testable offline.

Robustness contract
-------------------
* Bad input never crashes the brief. Naive deadlines are assumed to be
  UTC (with a warning); unparseable deadlines yield ``urgency="unknown"``
  and a per-row error. Missing required fields skip the item with a
  structured error; unknown extra fields are ignored with a warning.
* ``hours_left == 0`` means the deadline is exactly now: there is no
  time left to act, so the row is ``closed`` and not actionable.
  Urgency windows are ``(0, 24]`` critical, ``(24, 72]`` urgent,
  ``(72, 336]`` soon, ``> 336`` later, ``<= 0`` closed.
* Output is always a single JSON document with ``warnings``, ``errors``
  and ``provider`` metadata. The provider is reported as ``"N/A"``
  unless a real agent run actually happened; it is never hard-labelled.
  Row fields are sanitised to schema types (finite numbers, booleans,
  string-or-null deadline) so the document is strict JSON even when an
  ``Opportunity`` was constructed directly with invalid values.
* Row order is by exact (unrounded) time left: actionable rows first
  (soonest first), then non-actionable rows whose deadline is still in
  the future, then closed rows (most recently closed first), then unknown
  deadlines; prize (desc) and name break exact ties. ``hours_left`` is rounded to 4 decimals
  for display only; urgency/actionable use the exact value.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, asdict
from datetime import datetime, timezone

try:
    from openminion import Agent, tool
except Exception:  # pragma: no cover - SDK optional for unit tests
    Agent = None  # type: ignore

    def tool(*dargs, **dkwargs):  # type: ignore
        def deco(fn):
            return fn
        return deco


SCHEMA_VERSION = 2
MICRO_FEE_LIMIT_USD = 2.0
REQUIRED_FIELDS = ("name", "prize_usd", "deadline_iso")
OPTIONAL_FIELDS = ("entry_fee_usd", "kyc_upfront", "requires_x_post")
KNOWN_FIELDS = frozenset(REQUIRED_FIELDS + OPTIONAL_FIELDS)


@dataclass
class Opportunity:
    name: str
    prize_usd: float
    deadline_iso: str  # ISO-8601, ideally with offset
    entry_fee_usd: float = 0.0
    kyc_upfront: bool = False
    requires_x_post: bool = False


def _issue(code: str, message: str, **extra) -> dict:
    return {"code": code, "message": message, **extra}


def parse_deadline(value, field: str = "deadline_iso") -> tuple[datetime | None, list[dict], list[dict]]:
    """Parse an ISO-8601 deadline. Returns (dt, warnings, errors).

    Accepts a trailing ``Z`` and date-only values. A naive value (no
    offset) is assumed to be UTC and reported as a warning rather than
    crashing on the naive/aware subtraction. Anything unparseable
    returns ``None`` plus an error. ``field="now"`` labels issues as
    reference-time problems instead of deadline problems.
    """
    invalid_code = "invalid_now" if field == "now" else "invalid_deadline"
    naive_code = ("naive_now_assumed_utc" if field == "now"
                  else "naive_deadline_assumed_utc")
    warnings: list[dict] = []
    errors: list[dict] = []
    if not isinstance(value, str) or not value.strip():
        errors.append(_issue(invalid_code,
                             f"{field} must be a non-empty ISO-8601 string, got {value!r}"))
        return None, warnings, errors
    text = value.strip()
    candidate = text[:-1] + "+00:00" if text[-1:] in ("Z", "z") else text
    try:
        deadline = datetime.fromisoformat(candidate)
    except ValueError:
        errors.append(_issue(invalid_code,
                             f"{field} is not valid ISO-8601: {value!r}"))
        return None, warnings, errors
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
        warnings.append(_issue(naive_code,
                               f"{field} {value!r} has no offset; assumed UTC"))
    return deadline, warnings, errors


def _as_number(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def parse_opportunities(data) -> tuple[list[Opportunity], list[dict], list[dict]]:
    """Validate raw decoded JSON into Opportunity objects.

    Returns (opportunities, warnings, errors). Items with missing or
    invalid required fields are skipped and reported in ``errors``
    (with their index); unknown extra fields are ignored with a
    warning. A top-level object with an ``opportunities`` list is
    accepted as well as a bare list.
    """
    warnings: list[dict] = []
    errors: list[dict] = []
    if isinstance(data, dict) and isinstance(data.get("opportunities"), list):
        data = data["opportunities"]
    if not isinstance(data, list):
        errors.append(_issue("invalid_input",
                             "input must be a JSON list of opportunity objects "
                             "(or an object with an 'opportunities' list)"))
        return [], warnings, errors

    opps: list[Opportunity] = []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            errors.append(_issue("invalid_item",
                                 f"item must be an object, got {type(item).__name__}",
                                 index=index))
            continue
        extra = sorted(set(item) - KNOWN_FIELDS)
        if extra:
            warnings.append(_issue("unknown_fields_ignored",
                                   f"ignoring unknown field(s): {', '.join(extra)}",
                                   index=index, fields=extra))
        missing = [f for f in REQUIRED_FIELDS if f not in item]
        if missing:
            errors.append(_issue("missing_fields",
                                 f"missing required field(s): {', '.join(missing)}",
                                 index=index, fields=missing))
            continue
        name = item["name"]
        if not isinstance(name, str) or not name.strip():
            errors.append(_issue("invalid_name", "name must be a non-empty string",
                                 index=index))
            continue
        prize = _as_number(item["prize_usd"])
        if prize is None or prize < 0:
            errors.append(_issue("invalid_prize_usd",
                                 f"prize_usd must be a non-negative number, got {item['prize_usd']!r}",
                                 index=index))
            continue
        fee = _as_number(item.get("entry_fee_usd", 0.0))
        if fee is None or fee < 0:
            errors.append(_issue("invalid_entry_fee_usd",
                                 f"entry_fee_usd must be a non-negative number, got {item.get('entry_fee_usd')!r}",
                                 index=index))
            continue
        flags = {}
        bad_flag = False
        for field in ("kyc_upfront", "requires_x_post"):
            value = item.get(field, False)
            if isinstance(value, bool):
                flags[field] = value
            else:
                errors.append(_issue("invalid_flag",
                                     f"{field} must be a boolean, got {value!r}",
                                     index=index))
                bad_flag = True
        if bad_flag:
            continue
        opps.append(Opportunity(name=name.strip(), prize_usd=prize,
                                deadline_iso=item["deadline_iso"],
                                entry_fee_usd=fee, **flags))
    return opps, warnings, errors


def classify(opp: Opportunity, now: datetime) -> dict:
    """Classify one opportunity into a schema-typed row dict.

    Invalid field values (possible when ``Opportunity`` is constructed
    directly, bypassing ``parse_opportunities``) are reported in the
    row's ``errors`` and sanitised in the output fields, so a row is
    always strict-JSON serialisable with stable types.
    """
    warnings: list[dict] = []
    errors: list[dict] = []
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
        warnings.append(_issue("naive_now_assumed_utc",
                               "reference time has no offset; assumed UTC"))

    if isinstance(opp.name, str) and opp.name.strip():
        name = opp.name.strip()
    else:
        errors.append(_issue("invalid_name",
                             f"name must be a non-empty string, got {opp.name!r}"))
        name = opp.name.strip() if isinstance(opp.name, str) else ""

    flags = {}
    for field in ("kyc_upfront", "requires_x_post"):
        value = getattr(opp, field)
        if isinstance(value, bool):
            flags[field] = value
        else:
            errors.append(_issue("invalid_flag",
                                 f"{field} must be a boolean, got {value!r}"))
            flags[field] = False

    blockers = []
    fee = _as_number(opp.entry_fee_usd)
    if fee is None or fee < 0:
        errors.append(_issue("invalid_entry_fee_usd",
                             f"entry_fee_usd must be a non-negative number, got {opp.entry_fee_usd!r}"))
        fee = 0.0
    elif fee > MICRO_FEE_LIMIT_USD:
        blockers.append(f"entry fee ${fee:g} exceeds $2 micro-cost line")
    if flags["kyc_upfront"]:
        blockers.append("upfront KYC required")
    if flags["requires_x_post"]:
        blockers.append("requires X post (route to creator-ops)")

    deadline, dl_warnings, dl_errors = parse_deadline(opp.deadline_iso)
    warnings.extend(dl_warnings)
    errors.extend(dl_errors)

    if deadline is None:
        hours_left = None
        urgency = "unknown"
    else:
        hours_left = (deadline - now).total_seconds() / 3600
        if hours_left <= 0:  # exactly 0: no time left to act
            urgency = "closed"
        elif hours_left <= 24:
            urgency = "critical"
        elif hours_left <= 72:
            urgency = "urgent"
        elif hours_left <= 24 * 14:  # 336h
            urgency = "soon"
        else:
            urgency = "later"

    prize = _as_number(opp.prize_usd)
    if prize is None or prize < 0:
        errors.append(_issue("invalid_prize_usd",
                             f"prize_usd must be a non-negative number, got {opp.prize_usd!r}"))
        prize = 0.0

    actionable = (not blockers and not errors
                  and hours_left is not None and hours_left > 0)
    # Display rounding only (4dp); urgency/actionable/sort use exact.
    display_hours = None
    if hours_left is not None:
        display_hours = round(hours_left, 4)
        if display_hours == 0:
            display_hours = 0.0  # avoid -0.0
    return {
        "name": name,
        "prize_usd": prize,
        "deadline_iso": (opp.deadline_iso.strip()
                         if isinstance(opp.deadline_iso, str) else None),
        "entry_fee_usd": fee,
        "kyc_upfront": flags["kyc_upfront"],
        "requires_x_post": flags["requires_x_post"],
        "hours_left": display_hours,
        "urgency": urgency,
        "blockers": blockers,
        "actionable": actionable,
        # Expected-value proxy: prize only counts when actually actionable.
        "ev_proxy": prize if actionable else 0.0,
        "warnings": warnings,
        "errors": errors,
    }


def _row_sort_key(row: dict, now: datetime):
    """Priority order on exact time left, never the rounded display.

    Categories: actionable, then non-actionable but still in the
    future (a blocker might clear), then closed, then unknown
    deadline. Within a future category: soonest first; closed rows
    are most-recently-closed first. Prize desc, then name, break ties.
    """
    deadline, _, _ = parse_deadline(row["deadline_iso"])
    hours = ((deadline - now).total_seconds() / 3600
             if deadline is not None else None)
    if row["actionable"]:
        category = 0
    elif hours is not None and hours > 0:
        category = 1
    elif hours is not None:
        category = 2  # closed
    else:
        category = 3  # unknown deadline last
    return (
        category,
        # Closed: closest to now first, so invert the (negative) hours.
        -hours if category == 2 else (hours if hours is not None else 0.0),
        -(_as_number(row["prize_usd"]) or 0.0),
        row["name"],
    )


def _issue_list(value) -> list[dict]:
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, dict):
        return [value]
    return []


def _provider_meta(provider) -> dict:
    # "N/A" unless a real agent/provider run actually happened; a
    # malformed value must not break the output schema.
    if isinstance(provider, dict):
        name = provider.get("name")
        return {"name": name if isinstance(name, str) and name else "N/A",
                "called": provider.get("called") is True}
    return {"name": "N/A", "called": False}


def build_brief(opps: list[Opportunity], now: datetime | None = None,
                warnings: list[dict] | None = None,
                errors: list[dict] | None = None,
                provider: dict | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    brief_warnings = _issue_list(warnings)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
        brief_warnings.append(_issue(
            "naive_now_assumed_utc",
            "reference time has no offset; assumed UTC"))
    rows = [classify(o, now) for o in opps]
    rows.sort(key=lambda row: _row_sort_key(row, now))
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now.isoformat(),
        "total": len(rows),
        "actionable": sum(1 for r in rows if r["actionable"]),
        "critical": [r["name"] for r in rows
                     if r["urgency"] == "critical" and r["actionable"]],
        "rows": rows,
        "warnings": brief_warnings,
        "errors": _issue_list(errors),
        "provider": _provider_meta(provider),
    }

@tool(min_scope="READ_ONLY", idempotent=True)
def deadline_brief(opportunities_json: str) -> str:
    """Classify hackathon deadlines and return a prioritised JSON brief.

    Always returns one JSON document; invalid JSON or items are
    reported in its ``errors``/``warnings`` instead of raising.
    """
    if isinstance(opportunities_json, str):
        opportunities_json = opportunities_json.lstrip("\ufeff")
    try:
        data = json.loads(opportunities_json)
    except (json.JSONDecodeError, TypeError) as exc:
        brief = build_brief([], errors=[_issue("invalid_json", str(exc))])
        return json.dumps(brief, indent=2)
    opps, warnings, errors = parse_opportunities(data)
    return json.dumps(build_brief(opps, warnings=warnings, errors=errors),
                      indent=2)


SAMPLE = [
    Opportunity("Cortensor Hackathon #5", 1150, "2026-12-19T15:59:00+08:00"),
    Opportunity("Stellar Hacks: Full Orbit", 10000, "2026-12-30T04:59:00+08:00"),
    Opportunity("Dark Factory", 3500, "2026-12-22T01:00:00+08:00"),
    Opportunity("Paid-subscription prompt battle", 500000,
                "2026-12-17T04:00:00+08:00", entry_fee_usd=19,
                requires_x_post=True),
]


def main(argv: list[str] | None = None) -> int:
    """Print exactly one JSON document. Returns 0, or 2 on any input
    error (top-level or per-row)."""
    import argparse, pathlib
    ap = argparse.ArgumentParser(description="DeadlineSentinel brief")
    ap.add_argument("--input", help="JSON file: list of opportunity objects")
    ap.add_argument("--now", help="reference time, ISO-8601 (default: now, UTC)")
    ap.add_argument("--no-agent", action="store_true",
                    help="deterministic brief only, skip the OpenMinion agent run")
    ap.add_argument("--provider-name",
                    help="name of the configured provider, recorded in the "
                         "output only if an agent run actually happens")
    args = ap.parse_args(argv)

    warnings: list[dict] = []
    errors: list[dict] = []
    opps = SAMPLE
    if args.input:
        try:
            data = json.loads(pathlib.Path(args.input).read_text(encoding="utf-8-sig"))
        except OSError as exc:
            data, opps = None, []
            errors.append(_issue("input_unreadable", str(exc)))
        except json.JSONDecodeError as exc:
            data, opps = None, []
            errors.append(_issue("invalid_json", str(exc)))
        if data is not None:
            opps, parse_warnings, parse_errors = parse_opportunities(data)
            warnings.extend(parse_warnings)
            errors.extend(parse_errors)

    now = None
    if args.now:
        now, now_warnings, now_errors = parse_deadline(args.now, field="now")
        warnings.extend(now_warnings)
        errors.extend(now_errors)

    provider = {"name": "N/A", "called": False}
    agent_info = None
    if not args.no_agent and not errors:
        if Agent is None:
            warnings.append(_issue("sdk_unavailable",
                                   "openminion SDK not installed; agent not called"))
        else:
            try:
                with Agent(
                    instructions="You are DeadlineSentinel. Use the deadline_brief "
                                 "tool and summarise what to do first.",
                    tools=[deadline_brief],
                    session_id="deadline-sentinel-demo",
                ) as agent:
                    result = agent.run(
                        "Brief me on these deadlines: "
                        + json.dumps([asdict(o) for o in opps]))
                # Only now has a provider really been called. Its name is
                # whatever the operator declared, else still "N/A" —
                # never guess or hard-label it.
                provider = {"name": args.provider_name or "N/A", "called": True}
                agent_info = {"text": result.text,
                              "session_id": result.session_id}
            except Exception as exc:  # provider not configured etc.
                warnings.append(_issue(
                    "agent_run_unavailable",
                    f"{type(exc).__name__}: {exc}"))

    brief = build_brief(opps, now=now, warnings=warnings, errors=errors,
                        provider=provider)
    if agent_info is not None:
        brief["agent"] = agent_info
    print(json.dumps(brief, indent=2))
    # Row-level errors (e.g. an unparseable deadline kept as an
    # "unknown" row) are input errors too, not a clean exit.
    row_errors = any(r["errors"] for r in brief["rows"])
    return 2 if errors or row_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
