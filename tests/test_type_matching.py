"""A value that doesn't fit the EDC field's type is kept as read, flagged, and
given low confidence: a decimal where a whole number is expected, too many
decimal places, stray characters in a number, text too long for the field."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import mapping  # noqa: E402
import visit_forms  # noqa: E402


def number(value, **field):
    return mapping._coerce(value, {"type": "number", "label": "Result", **field})


# --------------------------------------------------------------------------- rules


@pytest.mark.parametrize("value,decimals,issue", [
    ("72", 0, None),
    ("72.5", 0, "decimal_not_allowed"),
    ("36.8", 1, None),
    ("36.85", 1, "too_many_decimals"),
    ("36.85", None, None),          # no precision known: any decimals are fine
])
def test_decimal_places_against_what_the_edc_takes(value, decimals, issue):
    _, issues = number(value, **({"decimals": decimals} if decimals is not None else {}))
    assert issues == ([issue] if issue else [])


@pytest.mark.parametrize("value,flagged", [
    ("88", False), ("88 bpm", False), ("36.8 °C", False), ("70 kg", False),
    ("98 %", False), ("45 beats/min", False), ("-3", False), ("+2", False),
    ("120/80", True),   # two readings in one field
    ("7O", True),       # a 0 read as the letter O
    ("12l", True),      # a 1 read as l
    ("<5", True),       # "below 5" is not the number 5
    ("~5", True),
])
def test_stray_characters_in_a_number(value, flagged):
    _, issues = number(value)
    assert ("type_mismatch" in issues) is flagged


def test_text_longer_than_the_field_allows():
    assert mapping._coerce("abcdef", {"type": "text", "max_length": "5"})[1] == ["too_long"]
    assert mapping._coerce("abcde", {"type": "text", "max_length": "5"})[1] == []


@pytest.mark.parametrize("label,context,expected", [
    ("Result", "Pulse rate (beats/min)", 0),
    ("Result", "Respiratory rate", 0),
    ("Result", "Seated Systolic Blood Pressure (mmHg)", 0),
    ("Result", "Body temperature", 1),
    ("Weight", "", None),
    ("Age", "", 0),
])
def test_precision_from_clinical_sense_when_the_edc_is_silent(label, context, expected):
    assert mapping.expected_decimals({"type": "number", "label": label}, context) == expected


def test_the_edc_attribute_wins_over_clinical_sense():
    assert mapping.expected_decimals({"type": "number", "label": "Pulse", "decimals": 1}) == 1


@pytest.mark.parametrize("attributes,decimals", [
    ({"decimals": "2"}, 2), ({"decimal_places": 0}, 0), ({"data-type": "integer"}, 0),
    ({"step": "1"}, 0), ({"step": "0.01"}, 2), ({"format": "##.#"}, 1), ({"ControlSize": "12"}, None),
])
def test_precision_read_from_the_edc_field_attributes(attributes, decimals):
    built = visit_forms._structured_field(
        {"field_id": 5, "field_name": "Weight", "control_type": "number",
         "vAttributes": json.dumps(attributes)}, "WEIGHT")
    assert built.get("decimals") == decimals


# --------------------------------------------------------------------------- confidence


def _form(rows, row_names=("Pulse rate (beats/min)", "Body temperature")):
    definition = {"form_id": "F", "sections": [{
        "section_id": "VS", "name": "Vitals", "fields": [
            {"field_id": "WT", "label": "Weight", "type": "number"},
            {"field_id": "NOTE", "label": "Note", "type": "text", "max_length": "10"},
            {"field_id": "GEN", "label": "General", "type": "select", "options": ["Normal", "Abnormal"]}],
        "group": {"group_id": "T", "label": "Parameter", "row_label": "Parameter",
                  "max_instances": len(row_names), "positional_rows": True,
                  "row_names": list(row_names),
                  "fields": [{"field_id": "RES", "label": "Result", "type": "number"}]}}]}
    reads = []
    for (group, instance, field_id, value) in rows:
        reads.append({"section_id": "VS", "group_id": group, "instance": instance,
                      "field_id": field_id, "value": value, "confidence": 0.95, "page": 1,
                      "rect": {"x": 0.1, "y": 0.1, "w": 0.1, "h": 0.02}})
    return mapping.build_form(definition, reads, None)


def _field(form, field_id, instance=None):
    section = form["sections"][0]
    if instance is None:
        return next(f for f in section["fields"] if f["field_id"] == field_id)
    group = section["groups"][0]
    return next(f for f in group["instances"][instance - 1]["fields"] if f["field_id"] == field_id)


def test_a_decimal_pulse_loses_confidence_and_is_flagged():
    form = _form([("T", 1, "RES", "72.5"), ("T", 2, "RES", "36.8")])
    pulse, temperature = _field(form, "RES", 1), _field(form, "RES", 2)
    assert "decimal_not_allowed" in pulse["issues"] and "low_confidence" in pulse["issues"]
    assert pulse["confidence"] == mapping.TYPE_CONFIDENCE and pulse["value"] == "72.5"
    assert temperature["issues"] == [] and temperature["confidence"] == 0.95


def test_a_temperature_with_two_decimals_is_flagged():
    temperature = _field(_form([("T", 2, "RES", "36.85")]), "RES", 2)
    assert "too_many_decimals" in temperature["issues"]
    assert temperature["confidence"] == mapping.TYPE_CONFIDENCE


def test_mismatches_outside_tables_lose_confidence_too():
    form = _form([(None, 1, "WT", "7O"), (None, 1, "NOTE", "much too long a note"),
                  (None, 1, "GEN", "Abnormal, CS")])
    assert _field(form, "WT")["confidence"] == mapping.TYPE_CONFIDENCE
    assert _field(form, "NOTE")["confidence"] == mapping.TYPE_CONFIDENCE
    general = _field(form, "GEN")  # "Abnormal, CS" read against Normal / Abnormal
    assert general["value"] == "Abnormal"
    assert general["confidence"] == mapping.LOOSE_CONFIDENCE
    off_list = _field(_form([(None, 1, "GEN", "Not done")]), "GEN")
    assert off_list["confidence"] == mapping.TYPE_CONFIDENCE


def test_a_clean_value_keeps_its_confidence():
    assert _field(_form([(None, 1, "WT", "70.4")]), "WT")["confidence"] == 0.95


def test_revalidation_keeps_the_flag_and_the_cap():
    payload = {"form": _form([("T", 1, "RES", "72.5")])}
    mapping.revalidate(payload)
    pulse = _field(payload["form"], "RES", 1)
    assert "decimal_not_allowed" in pulse["issues"] and pulse["confidence"] == mapping.TYPE_CONFIDENCE


def test_a_reviewer_typing_a_decimal_pulse_still_sees_the_flag():
    payload = {"form": _form([("T", 1, "RES", "72")])}
    pulse = _field(payload["form"], "RES", 1)
    pulse.update(value="72.5", status="edited")
    mapping.revalidate(payload)
    assert "decimal_not_allowed" in pulse["issues"] and pulse["confidence"] is None


# --------------------------------------------------------------------------- partial dates


@pytest.mark.parametrize("written,stored", [
    ("UN-Jan-1990", "UN-Jan-1990"), ("UNK-JAN-1990", "UN-Jan-1990"), ("UK/Jan/1990", "UN-Jan-1990"),
    ("--/01/1990", "UN-Jan-1990"), ("--Jan-1990", "UN-Jan-1990"), ("Jan 1990", "UN-Jan-1990"),
    ("01/1990", "UN-Jan-1990"), ("?? Mar 2019", "UN-Mar-2019"),
    ("1990", "UN-UNK-1990"), ("UNK-UNK-1990", "UN-UNK-1990"), ("UN UNK 1990", "UN-UNK-1990"),
])
def test_a_partial_date_is_accepted_in_the_un_unk_form(written, stored):
    assert mapping._coerce(written, {"type": "date"}) == (stored, ["partial_date"])


@pytest.mark.parametrize("written", ["15/UNK/1990", "Jan", "UN-Foo-1990", "15 Jan", "13/1990"])
def test_what_is_not_a_partial_date_stays_unrecognised(written):
    assert mapping._coerce(written, {"type": "date"})[1] == ["unrecognised_date"]


def test_a_partial_date_does_not_block_the_save_or_lose_confidence():
    import visit_forms
    assert "partial_date" not in visit_forms.BLOCKING_ISSUES
    assert "partial_date" not in mapping.TYPE_ISSUES
    assert mapping.cap_for_type(0.9, ["partial_date"]) == 0.9


def test_a_full_date_is_still_a_full_date():
    assert mapping._coerce("15-Jan-1990", {"type": "date"}) == ("15-Jan-1990", [])
