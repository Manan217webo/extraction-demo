"""Mapping — assemble extracted values into the JSON Cronos accepts.

Two things happen here.  Values arrive from the model as strings and are coerced
to the type the CRF field declares, recording an issue rather than discarding
anything when a value will not fit.  And each value is anchored to a rectangle on
the original page, so the reviewer can see in the PDF exactly what was read.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional

import anchors
import checks
import cronos

LOW_CONFIDENCE = 0.6

# ------------------------------------------------------------- type matching
#
# A value that doesn't fit what the EDC field takes is kept as read, but its
# confidence is capped so the reviewer looks at it: a decimal where the EDC
# wants a whole number, more decimals than it takes, a number with stray
# characters ("120/80" in a systolic field, "7O" for 70), text longer than
# the field allows, a date or option it can't hold.
TYPE_CONFIDENCE = 0.4
TYPE_ISSUES = {"not_a_number", "decimal_not_allowed", "too_many_decimals", "type_mismatch",
               "too_long", "unrecognised_date", "unrecognised_time", "not_an_allowed_option"}
# A loose option match ("Abnormal, CS" → "Abnormal, clinically significant") is
# probably right, but worth a look.
LOOSE_CONFIDENCE = 0.55

# What a number may carry besides its digits: a unit or a sign written after it.
_UNIT_TAIL = re.compile(r"[\s°%a-zA-Zµ/.()]*")

# Until the EDC states a field's precision, clinical sense decides it from the
# field's name (or its table row's): counts and pressures are whole numbers, a
# temperature takes one decimal.
_WHOLE_NUMBER_NAMES = re.compile(
    r"\b(pulse|heart\s*rate|respirat\w*|systolic|diastolic|spo2|sp02|oxygen\s+saturation|"
    r"saturation|age|s\.?\s?no|serial)\b", re.I)
_ONE_DECIMAL_NAMES = re.compile(r"\btemp(erature)?\b", re.I)


def expected_decimals(field: dict[str, Any], context: str = "") -> Optional[int]:
    """How many decimal places the EDC field takes, or None when it doesn't say
    and the name gives no clue. `context` is the table row's name, if any."""
    if field.get("decimals") is not None:
        try:
            return max(0, int(field["decimals"]))
        except (TypeError, ValueError):
            return None
    if field.get("type") != "number":
        return None
    name = f"{context} {field.get('label') or ''}"
    if _WHOLE_NUMBER_NAMES.search(name):
        return 0
    if _ONE_DECIMAL_NAMES.search(name):
        return 1
    return None


def cap_for_type(confidence: Optional[float], issues: list[str]) -> Optional[float]:
    if confidence is None:
        return None
    if set(issues) & TYPE_ISSUES:
        return min(confidence, TYPE_CONFIDENCE)
    if "option_matched_loosely" in issues:
        return min(confidence, LOOSE_CONFIDENCE)
    return confidence

# How the parser writes tick boxes. `[no]` is an EMPTY box, not the answer "No".
_TICKED = re.compile(r"\[\s*(?:x|X|yes)\s*\]")
_UNTICKED = re.compile(r"\[\s*(?:|no)\s*\]")

# Canonical display: "30-Aug-2026". English month names, so a Windows machine
# whose locale is not English still writes and reads the same string.
_MONTHS_EN = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
_MONTH_NUM = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_NUMERIC_DATES = (
    "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y",
    "%d.%m.%Y", "%Y/%m/%d",
)
_NAMED_DATE = re.compile(
    r"^(\d{1,2})[\s\-]+([A-Za-z]+)\.?,?[\s\-]+(\d{2,4})$"
)
_NAMED_DATE_US = re.compile(
    r"^([A-Za-z]+)\.?\s+(\d{1,2}),?\s+(\d{4})$"
)
TIME_FORMATS = ["%H:%M", "%H:%M:%S", "%I:%M %p", "%I:%M%p", "%H%M"]

_NUMBER = re.compile(r"-?\d+(?:[.,]\d+)?")


# ------------------------------------------------------------- partial dates
#
# A site often knows only part of a date ("on Crocin since 1990"). The usual
# CRF convention, used here: UN for an unknown day, UNK for an unknown month,
# so "UN-Jan-1990" or "UN-UNK-1990". The Cronos EDC stores date fields as text
# and takes these as written (checked on cronosedc.dev, December 2026). The
# year must be known, and a known day with an unknown month is not a date.
_UNKNOWN = {"un", "uk", "unk", "nk", "xx", "x", "-", "--", "?", "??", "na"}
# A part is a word, one or two digits, or dashes/question marks standing for
# "unknown"; parts are separated by spaces, slashes, dots or dashes.
_PART = r"(?:-{1,2}|\?{1,2}|[A-Za-z]{1,9}|\d{1,2})"
_PARTIAL = re.compile(
    rf"^(?:(?P<a>{_PART})[\s/.\-]+)?"
    rf"(?:(?P<b>{_PART})[\s/.\-]+)?"
    r"(?P<y>\d{4})$")


def _month(token: str) -> Optional[int]:
    token = token.strip().lower()
    if token.isdigit():
        number = int(token)
        return number if 1 <= number <= 12 else None
    return _MONTH_NUM.get(token[:3]) if len(token) >= 3 else None


def partial_date(text: Any) -> Optional[str]:
    """A date with an unknown day (and maybe month) in the UN/UNK form, or None
    when the text isn't one. Full dates are left to parse_date."""
    raw = re.sub(r"\s+", " ", str(text or "").strip())
    match = _PARTIAL.match(raw.replace("_", "-"))
    if not match:
        return None
    year = int(match.group("y"))
    if not 1850 <= year <= 2200:
        return None
    first, second = match.group("a"), match.group("b")
    if first is not None and second is None:
        # Two parts: a month (or an unknown) and the year — "Jan 1990", "UNK-1990".
        day, month = None, first
    else:
        day, month = first, second
    day_unknown = day is None or day.strip().lower() in _UNKNOWN
    month_unknown = month is None or month.strip().lower() in _UNKNOWN
    if not day_unknown:
        return None  # a known day: a full date, or not a date at all
    if month_unknown:
        return f"UN-UNK-{year}"
    number = _month(month)
    if number is None:
        return None
    return f"UN-{_MONTHS_EN[number - 1]}-{year}"


def parse_date(text: str) -> Optional[datetime]:
    """Read a date written in any of the forms the page or the model use."""
    raw = str(text or "").strip()
    if not raw:
        return None
    iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[T\s].*)?$", raw)
    if iso:
        try:
            return datetime(int(iso.group(1)), int(iso.group(2)), int(iso.group(3)))
        except ValueError:
            return None
    for fmt in _NUMERIC_DATES:
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    named = _NAMED_DATE.match(raw)
    if named:
        day, month_name, year = int(named.group(1)), named.group(2).lower(), named.group(3)
        month = _MONTH_NUM.get(month_name.rstrip("."))
        year_n = int(year) + (2000 if len(year) == 2 else 0)
        if month:
            try:
                return datetime(year_n, month, day)
            except ValueError:
                return None
    named_us = _NAMED_DATE_US.match(raw)
    if named_us:
        month = _MONTH_NUM.get(named_us.group(1).lower().rstrip("."))
        if month:
            try:
                return datetime(int(named_us.group(3)), month, int(named_us.group(2)))
            except ValueError:
                return None
    return None


def format_date(value: Any) -> str:
    """`dd-mmm-yyyy`, English months, zero-padded day — e.g. 30-Aug-2026."""
    parsed = value if isinstance(value, datetime) else parse_date(str(value or ""))
    if parsed is None:
        return "" if value is None else str(value)
    return f"{parsed.day:02d}-{_MONTHS_EN[parsed.month - 1]}-{parsed.year}"


# --------------------------------------------------------------------------- coercion


def _coerce(value: Any, field: dict[str, Any]) -> tuple[Any, list[str]]:
    """Return (typed value, issues). A value that will not fit is kept, not dropped."""
    if value is None or value == "":
        return None, []
    text = str(value).strip()
    kind = field.get("type", "text")
    issues: list[str] = []

    if kind == "number":
        match = _NUMBER.search(text.replace(",", "."))
        if not match:
            return text, ["not_a_number"]
        number = float(match.group(0))
        low, high = field.get("min"), field.get("max")
        if low is not None and number < low:
            issues.append("below_expected_range")
        if high is not None and number > high:
            issues.append("above_expected_range")
        # Anything but the number and a unit after it ("120/80", "7O") means
        # the read isn't a plain number of the kind the EDC stores.
        written = text.replace(",", ".")
        before, after = written[:match.start()].strip(), written[match.end():]
        # "<5" or "~5" is not the number 5; "7O" or "12l" is a digit misread
        # as a letter. Neither is what the EDC's number field would store.
        if before not in ("", "+") or not _UNIT_TAIL.fullmatch(after) \
                or re.search(r"\d", after) or re.match(r"[OolIBZS]+(?![a-z])", after):
            issues.append("type_mismatch")
        decimals = field.get("decimals")
        if decimals is not None and "." in match.group(0):
            places = len(match.group(0).split(".", 1)[1])
            if int(decimals) == 0:
                issues.append("decimal_not_allowed")
            elif places > int(decimals):
                issues.append("too_many_decimals")
        # Kept as the characters that were written, not as a float. A pulse of
        # "088" is transcribed as 088: turning it into 88 changed the record on
        # every round trip, and the EDC received something the page never said.
        # The number above is only for the range check.
        return match.group(0), issues

    if kind == "date":
        parsed = parse_date(text)
        if parsed:
            return format_date(parsed), issues
        partial = partial_date(text)
        if partial:
            return partial, ["partial_date"]
        return text, ["unrecognised_date"]

    if kind == "time":
        for fmt in TIME_FORMATS:
            try:
                return datetime.strptime(text, fmt).strftime("%H:%M"), issues
            except ValueError:
                continue
        return text, ["unrecognised_time"]

    if kind in {"select", "radio"}:
        options = field.get("options") or []
        # A radio or select the EDC declared without any options — its
        # `data-csv` is missing — cannot reject a value: there is no list to be
        # outside of. The value is kept as read, unflagged. Without this, every
        # such field showed "outside the allowed options" against a correct
        # reading (a °F unit read off a ticked box, for instance).
        if not options:
            return text, issues
        for option in options:
            if option.lower() == text.lower():
                return option, issues
        # "Abnormal, CS" against "Abnormal, clinically significant" — the reader
        # ran two columns together and the option is a prefix of what it wrote.
        # The other direction is not allowed: a single letter is not a reading
        # of anything. "N" used to resolve to "Normal", and "N" is exactly what
        # a model produces for a bare tick or for "No" — a fabricated finding.
        for option in options:
            if len(text) >= 3 and text.lower().startswith(option.lower()):
                return option, ["option_matched_loosely"]
        return text, ["not_an_allowed_option"]

    limit = field.get("max_length")
    try:
        if limit is not None and len(text) > int(limit):
            issues.append("too_long")
    except (TypeError, ValueError):
        pass
    return text, issues


# --------------------------------------------------------------------------- field build


def _unticked_only(evidence: Optional[str]) -> bool:
    """True when the quoted evidence shows tick boxes and none of them is ticked.

    Readers reliably turn "[ ] CS [ ] NCS" into "No" — inventing an answer out of
    an empty pair of boxes. On a CRF that is a fabricated observation, so it is
    rejected here rather than trusted to the prompt.
    """
    if not evidence:
        return False
    return bool(_UNTICKED.search(evidence)) and not _TICKED.search(evidence)


def _reading(row: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """How the value was read: a correction on the page, and a second read."""
    row = row or {}
    reading: dict[str, Any] = {}
    if row.get("corrected"):
        reading["corrected"] = True
        reading["struck_value"] = row.get("struck_value")
        if row.get("struck_unsure"):
            reading["struck_unsure"] = True
    if row.get("reads"):
        reading["reads"] = row["reads"]
        reading["agreed"] = bool(row.get("agreed"))
        if not row.get("agreed"):
            reading["second_value"] = row.get("second_value")
            if row.get("chosen_read"):
                reading["chosen_read"] = row["chosen_read"]
        if row.get("one_read"):
            reading["one_read"] = True
    return reading or None


def _reading_issues(reading: Optional[dict[str, Any]]) -> list[str]:
    if not reading:
        return []
    issues = []
    if reading.get("corrected"):
        issues.append("corrected_on_page")
    if reading.get("one_read"):
        issues.append("one_read_only")
    elif reading.get("reads", 1) > 1 and not reading.get("agreed"):
        issues.append("reads_disagree")
    return issues


def _build_field(field: dict[str, Any], row: Optional[dict[str, Any]],
                 index: Optional[anchors.PageIndex], key: str,
                 region: Optional[list] = None, context: str = "") -> dict[str, Any]:
    decimals = expected_decimals(field, context)
    if decimals is not None and field.get("decimals") is None:
        field = {**field, "decimals": decimals}
    raw = (row or {}).get("value")
    if (field.get("type") in {"select", "radio"}
            and _unticked_only((row or {}).get("evidence"))):
        raw = None
    value, issues = _coerce(raw, field)
    if raw is None and (row or {}).get("value") is not None:
        issues.append("no_option_ticked")
    confidence = cap_for_type((row or {}).get("confidence"), issues)

    source: dict[str, Any] = {"evidence": (row or {}).get("evidence"),
                              "locator": (row or {}).get("locator"),
                              "page": (row or {}).get("page"),
                              "anchored": False, "rects": [], "match": "none"}
    if row and value is not None and index:
        found = index.anchor(row.get("evidence"), raw, row.get("page"),
                             locator=row.get("locator"), region=region)
        if found:
            source.update(
                anchored=True,
                page=found["page"],
                rects=found["rects"],
                match="exact" if found["exact"] else "partial",
                matched_text=found["matched_text"],
            )
    if (row and value is not None and not source["anchored"]
            and row.get("rect") and row.get("page")):
        # The read looked at the page and said where the value is.
        source.update(anchored=True, page=row["page"], rects=[row["rect"]], match="read")
    if value is not None and not source["anchored"]:
        issues.append("not_located_on_page")
        # The parser could not place it, but we do know which block it belongs
        # to. Naming that page beats repeating a page the model may have taken
        # from the wrong CRF, and lets the locator go and look for it.
        if region:
            source["page"] = region[0][0]
    if value is not None and confidence is not None and confidence < LOW_CONFIDENCE:
        issues.append("low_confidence")
    reading = _reading(row)
    issues.extend(_reading_issues(reading))

    built = {
        "key": key,
        "field_id": field["field_id"],
        "label": field["label"],
        # Names the row rather than holding entered data; the row's own values
        # carry it into their boxes, so it is not boxed separately.
        "row_name": bool(field.get("row_name")),
        "type": field.get("type", "text"),
        "value": value,
        "raw_value": raw,
        "status": "extracted" if value is not None else "empty",
        "confidence": round(confidence, 3) if confidence is not None else None,
        "issues": issues,
        "source": source,
    }
    if reading:
        built["reading"] = reading
    for key in ("unit", "options", "required", "min", "max", "derived", "decimals", "max_length"):
        if field.get(key) is not None:
            built[key] = field[key]
    return built


def _address(row: dict[str, Any]) -> tuple:
    return (row.get("section_id"), row.get("group_id"), row.get("instance", 1),
            row.get("field_id"))


# --------------------------------------------------------------------------- header


def build_header(rows: list[dict[str, Any]],
                 index: Optional[anchors.PageIndex]) -> dict[str, Any]:
    """The confirm-first block: grouped fields, each with its own evidence."""
    by_id = {row["field_id"]: row for row in rows}
    groups = []
    for group in cronos.HEADER_GROUPS:
        built = []
        for field in group["fields"]:
            item = _build_field(field, by_id.get(field["field_id"]), index,
                                f"header.{group['group_id']}.{field['field_id']}")
            if field["field_id"] == "visit_name" and item.get("value") not in (None, ""):
                item["value"] = cronos.display_visit_name(item["value"])
            built.append(item)
        groups.append({"group_id": group["group_id"], "name": group["name"], "fields": built})
    return {"groups": groups, "summary": summarise(groups)}


def header_values(groups: list[dict[str, Any]]) -> dict[str, Any]:
    """Flatten a confirmed header back to field_id -> value."""
    return {
        field["field_id"]: field.get("value")
        for group in groups for field in group.get("fields") or []
        if field.get("value") not in (None, "")
    }


# --------------------------------------------------------------------------- form


def build_form(form: dict[str, Any], rows: list[dict[str, Any]],
               index: Optional[anchors.PageIndex]) -> dict[str, Any]:
    """Nested Cronos JSON — sections, plain fields, and repeating group instances."""
    by_address = {_address(row): row for row in rows}
    # Each CRF is a titled block on the sheet. Confining a section's search to
    # its own block stops a value being lifted from the CRF below it, where the
    # same question is often asked again.
    regions = (
        index.section_regions([s.get("name") or "" for s in form.get("sections") or []])
        if index else {}
    )

    sections = []
    overflow: list[dict[str, Any]] = []
    for section in form.get("sections") or []:
        section_id = section["section_id"]
        region = regions.get(section.get("name") or "")
        built_fields = [
            _build_field(field, by_address.get((section_id, None, 1, field["field_id"])), index,
                         f"{section_id}.{field['field_id']}", region)
            for field in section.get("fields") or []
        ]

        built_groups = []
        group = section.get("group")
        if group:
            group_id = group["group_id"]
            instances = sorted({
                row["instance"] for row in rows
                if row.get("section_id") == section_id and row.get("group_id") == group_id
            })
            # Rows filled on the page beyond the rows the EDC table has. They
            # can't be shown or saved, so say so rather than drop them unseen.
            limit = group.get("max_instances")
            beyond = [
                instance for instance in instances
                if limit and instance > limit
                and any(row.get("value") not in (None, "") for row in rows
                        if row.get("section_id") == section_id
                        and row.get("group_id") == group_id and row["instance"] == instance)
            ]
            if beyond:
                entry = {"section": section.get("name"), "table": group.get("label"),
                         "rows_available": limit, "rows_read": max(beyond)}
                if group.get("dynamic"):
                    import visit_forms  # it imports this module
                    entry["message"] = visit_forms.row_limit_message(
                        section.get("name") or group.get("label"), limit, beyond,
                        edc_limit=bool(group.get("edc_max_rows")))
                overflow.append(entry)
            if group.get("positional_rows"):
                # These numbers are printed rows: past the limit is past the limit,
                # even when blank rows before it leave fewer in all.
                instances = [n for n in instances if not limit or n <= limit]
            else:
                instances = instances[: limit or len(instances)]
            if group.get("positional_rows") and group.get("dynamic"):
                # A dynamic table: the rows the EDC has, plus every further row
                # filled in on the page (sent as new rows when saved). Rows keep
                # their printed position, so a blank row in between stays.
                filled = [
                    instance for instance in instances
                    if any(row.get("value") not in (None, "") for row in rows
                           if row.get("section_id") == section_id
                           and row.get("group_id") == group_id and row["instance"] == instance)
                ]
                kept = list(range(1, max([group.get("edc_rows") or 0, *filled, 1]) + 1))
            elif group.get("positional_rows"):
                # Every row Cronos defines is shown, filled or not. The form on
                # the right is the CRF as the EDC holds it; a row the scan did
                # not answer is an empty row for a reviewer to fill, not a row
                # that never existed. Rows are numbered by their printed
                # position, so nothing is renumbered and nothing is dropped.
                kept = list(range(1, (group.get("max_instances") or len(instances) or 0) + 1))
            else:
                # A free-form group has no fixed row count: instances are
                # renumbered from 1 after dropping any the model opened but
                # never filled, so the row a reviewer sees and the key a red
                # box is filed under always agree.
                kept = [
                    instance for instance in instances
                    if any(by_address.get((section_id, group_id, instance, field["field_id"]),
                                          {}).get("value") is not None
                           for field in group.get("fields") or [])
                ]
            built_instances = []
            row_names = group.get("row_names") or []
            for number, instance in enumerate(kept, start=1):
                built_instances.append({
                    "instance": number,
                    # The number the model reported, before unfilled rows were
                    # dropped. A positional store writes rows back by this, so
                    # renumbering for display must not lose it.
                    "source_instance": instance,
                    "fields": [
                        _build_field(
                            field,
                            by_address.get((section_id, group_id, instance, field["field_id"])),
                            index,
                            f"{section_id}.{group_id}.{number}.{field['field_id']}",
                            region,
                            # The row's name ("Pulse rate") says what a "Result" holds.
                            context=row_names[instance - 1]
                            if 0 < instance <= len(row_names) else "",
                        )
                        for field in group.get("fields") or []
                    ],
                })
            built_groups.append({
                "group_id": group_id,
                "label": group["label"],
                "row_label": group["row_label"],
                "row_names": group.get("row_names") or [],
                "max_instances": group.get("max_instances"),
                "edc_max_rows": group.get("edc_max_rows"),
                "dynamic": bool(group.get("dynamic")),
                "edc_rows": group.get("edc_rows"),
                "field_definitions": group.get("fields") or [],
                "instances": built_instances,
            })

        sections.append({
            "section_id": section_id,
            "name": section["name"],
            "description": section.get("description"),
            "fields": built_fields,
            "groups": built_groups,
        })

    built = {
        "form_id": form.get("form_id"),
        "form_name": form.get("form_name"),
        "form_version": form.get("form_version"),
        "form_description": form.get("form_description"),
        "visit": form.get("visit"),
        "sections": sections,
    }
    if overflow:
        built["table_overflow"] = overflow
    # Keep the EDC visit triple on the client payload so a save after a Redis
    # miss can re-load the visit without asking the reviewer again.
    if form.get("edc"):
        built["edc"] = {
            "protocolNo": form["edc"].get("protocolNo"),
            "screeningNo": form["edc"].get("screeningNo"),
            "visitName": form["edc"].get("visitName"),
        }
    return built


# --------------------------------------------------------------------------- views


def iter_built(container: dict[str, Any]):
    """Yield (path, field) for every built field in a header or form payload."""
    for group in container.get("groups") or []:  # header shape
        if "fields" in group and "instances" not in group:
            for field in group["fields"]:
                yield {"group": group.get("name"), "instance": None}, field
    for section in container.get("sections") or []:
        for field in section.get("fields") or []:
            yield {"group": section["name"], "instance": None}, field
        for group in section.get("groups") or []:
            for instance in group.get("instances") or []:
                for field in instance["fields"]:
                    yield ({"group": f"{section['name']} — {group['label']}",
                            "instance": instance["instance"]}, field)


def highlights(*containers: dict[str, Any]) -> list[dict[str, Any]]:
    """Flat list of red boxes for the page viewer, keyed back to their field."""
    out = []
    for container in containers:
        for path, field in iter_built(container):
            if field.get("row_name"):
                continue
            source = field.get("source") or {}
            # Values the parser could not place are carried with no rectangle:
            # the viewer draws nothing for them, and the locator is given the
            # chance to find what the layout could not.
            if not source.get("anchored") and (
                field.get("value") in (None, "") or not source.get("page")
            ):
                continue
            out.append({
                "key": field["key"],
                "field_id": field["field_id"],
                "label": field["label"],
                "group": path["group"],
                "instance": path["instance"],
                "value": field["value"],
                "raw": field.get("raw_value"),
                "locator": source.get("locator"),
                "evidence": source.get("evidence"),
                "confidence": field.get("confidence"),
                "match": source.get("match"),
                "page": source.get("page"),
                "rects": source.get("rects") or [],
                "issues": field.get("issues") or [],
            })
    return out


def summarise(*containers: Any) -> dict[str, Any]:
    total = filled = anchored = low = flagged = 0
    for container in containers:
        items = (container if isinstance(container, list)
                 else list(iter_built(container)))
        for entry in items:
            field = entry[1] if isinstance(entry, tuple) else entry
            if isinstance(field, dict) and "fields" in field:  # a header group
                for inner in field["fields"]:
                    total += 1
                    filled += inner["value"] is not None
                    anchored += bool((inner.get("source") or {}).get("anchored"))
                    low += "low_confidence" in (inner.get("issues") or [])
                    flagged += bool(inner.get("issues"))
                continue
            total += 1
            filled += field["value"] is not None
            anchored += bool((field.get("source") or {}).get("anchored"))
            low += "low_confidence" in (field.get("issues") or [])
            flagged += bool(field.get("issues"))
    return {"fields": total, "filled": filled, "empty": total - filled,
            "anchored": anchored, "low_confidence": low, "flagged": flagged}


# --------------------------------------------------------------------------- export

_UI_ONLY_FIELD_KEYS = ("options", "min", "max", "required", "derived", "decimals", "max_length")


def for_export(payload: dict[str, Any], slim: bool = False) -> dict[str, Any]:
    """The payload without the definition metadata the browser needed to draw inputs.

    `slim` additionally drops the page geometry, which is what the viewer draws red
    boxes from but is only noise once the payload is printed.
    """
    import copy

    clean = copy.deepcopy(payload)
    if slim:
        clean.pop("highlights", None)

    def strip(field: dict[str, Any]) -> None:
        for key in _UI_ONLY_FIELD_KEYS:
            field.pop(key, None)
        if not slim:
            return
        source = field.get("source") or {}
        source.pop("rects", None)
        source.pop("matched_text", None)
        if field.get("raw_value") == field.get("value"):
            field.pop("raw_value", None)
        if not field.get("issues"):
            field.pop("issues", None)
        if field.get("value") is None:
            field.pop("source", None)
            field.pop("confidence", None)

    for group in (clean.get("header") or {}).get("groups") or []:
        for field in group.get("fields") or []:
            strip(field)

    for section in (clean.get("form") or {}).get("sections") or []:
        for field in section.get("fields") or []:
            strip(field)
        for group in section.get("groups") or []:
            group.pop("field_definitions", None)
            for instance in group.get("instances") or []:
                for field in instance.get("fields") or []:
                    strip(field)
    return clean


# --------------------------------------------------------------------------- revalidate

_EDIT_STATUSES = {"edited", "manual"}


def revalidate(payload: dict[str, Any]) -> dict[str, Any]:
    """Re-coerce and re-check every value in a payload returned by the browser.

    The reviewer can change anything on the mapping screen, so what arrives back is
    not necessarily what we produced. Types, ranges and allowed options are checked
    again here rather than trusting the client, and the summary is recounted. An
    edited value keeps the evidence it was originally read from, but is no longer
    claimed to sit at that spot on the page.
    """
    for container in (payload.get("header") or {}, payload.get("form") or {}):
        for _, field in iter_built(container):
            value, issues = _coerce(field.get("value"), field)
            field["value"] = value
            edited = field.get("status") in _EDIT_STATUSES

            source = field.get("source") or {}
            if edited:
                source["anchored"] = False
                source["rects"] = []
                source["match"] = "edited"
                field["confidence"] = None
            field["source"] = source

            # A reviewer who changed the value has made the call the flags ask for.
            if not edited:
                issues.extend(_reading_issues(field.get("reading")))

            if value is None:
                field["status"] = "manual" if edited else "empty"
                field["issues"] = issues
                continue

            field["status"] = field.get("status") if edited else "extracted"
            if not source.get("anchored") and not edited:
                issues.append("not_located_on_page")
            confidence = cap_for_type(field.get("confidence"), issues)
            field["confidence"] = confidence
            if confidence is not None and confidence < LOW_CONFIDENCE:
                issues.append("low_confidence")
            if field.get("required") and value in (None, ""):
                issues.append("required_field_empty")
            field["issues"] = issues

    checks.apply(payload)
    payload["highlights"] = highlights(payload.get("header") or {}, payload.get("form") or {})
    payload["summary"] = summarise(
        (payload.get("header") or {}).get("groups") or [], payload.get("form") or {}
    )
    return payload
