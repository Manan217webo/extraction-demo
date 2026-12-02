"""Table (repeating-row) data entry, from the EDC layout through to the save body.

Covers the scenarios raised in the 26-Nov-2026 eSource meeting: every cell goes
to its own EDC field, partly filled and edited tables send only what changed,
cleared cells are sent as blanks, a dynamic (free-entry) table is read and sent
for every row on the page, and a fixed table never drops a row unseen.
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

import mapping  # noqa: E402
import visit_forms  # noqa: E402


@pytest.fixture(autouse=True)
def send_new_rows(monkeypatch):
    """Most tests here describe sending new rows (EDC_NEW_ROWS=send); the
    default, holding them back, has its own tests at the end."""
    monkeypatch.setenv("EDC_NEW_ROWS", "send")


def _cell(fid, name, row, col, control="text", value="", seq=4):
    return {"field_id": fid, "field_name": name, "fieldName": name, "control_type": control,
            "field_col": col, "field_row": row, "table_row_number": row, "field_seq": seq,
            "nParentSectionDtlID": 1, "value": value}


def _meds_crf(rows=3, declared=None, values=None, dynamic=None):
    """A free-entry table (S No., Medication, Dose) with `rows` rows of cells.
    `dynamic` sets the EDC's own flag; left out, a free-entry table is dynamic."""
    values = values or {}
    attributes = {"control_name": "Table", "rows": str(declared or rows), "columns": "3"}
    if dynamic is not None:
        attributes["dynamic"] = dynamic
    fields = [{"field_id": 1, "field_name": "Concomitant medications", "control_type": "table",
               "field_col": 1, "field_row": 1, "field_seq": 4,
               "vAttributes": json.dumps(attributes)}]
    fid = 100
    for row in range(1, rows + 1):
        for col, name in enumerate(("S No.", "Medication", "Dose"), start=1):
            fid += 1
            fields.append(_cell(fid, name, row, col, value=values.get((row, name), "")))
    return {"crfId": 50, "crfName": "CONMEDS", "crf_seq": 1, "fields": fields}


def _visit(*crfs):
    return {"protocolNo": "P1", "screeningNo": "S1", "visitName": "Visit 2", "crfs": list(crfs)}


def _read(section_id, group_id, instance, field_id, value):
    return {"section_id": section_id, "group_id": group_id, "instance": instance,
            "field_id": field_id, "value": value, "confidence": 0.95, "page": 1,
            "rect": [0.1, 0.1, 0.2, 0.2]}


def _ids(definition):
    section = definition["sections"][0]
    group = section["group"]
    by_label = {f["label"]: f["field_id"] for f in group["fields"]}
    return section["section_id"], group["group_id"], by_label


def _save(definition, form):
    """({field_id: value} for fields the EDC has, warnings). New rows: _new_cells."""
    body, warnings = visit_forms.build_save(definition, form, {})
    body.pop("_delta", None)
    sent = {}
    for crf in body["crfs"]:
        for field in crf["fields"]:
            if not field.get("new_row"):
                sent[field["field_id"]] = field["value"]
    return sent, warnings


def _new_cells(definition, form):
    body, _ = visit_forms.build_save(definition, form, {})
    delta = body.pop("_delta")
    cells = [f for crf in body["crfs"] for f in crf["fields"] if f.get("new_row")]
    return cells, delta


def _cell_id(crf, row, name):
    return next(f["field_id"] for f in crf["fields"]
                if f.get("table_row_number") == row and f["field_name"] == name)


# --------------------------------------------------------------------------- layout


def test_a_fixed_table_offers_every_row_with_cells_and_no_more():
    crf = _meds_crf(rows=2, declared=5, dynamic=False)
    group = visit_forms.build_structured_crf(crf)["section"]["group"]
    assert group["max_instances"] == 2 and not group["dynamic"]
    assert group["declared_rows"] == 5


def test_rows_the_edc_returns_beyond_its_declared_count_are_not_hidden():
    crf = _meds_crf(rows=4, declared=2, dynamic=False)
    group = visit_forms.build_structured_crf(crf)["section"]["group"]
    assert group["max_instances"] == 4


def test_a_free_entry_table_is_dynamic_and_read_for_every_row():
    crf = _meds_crf(rows=1)
    group = visit_forms.build_structured_crf(crf)["section"]["group"]
    assert group["dynamic"] and group["edc_rows"] == 1
    assert group["max_instances"] == visit_forms.DYNAMIC_MAX_ROWS


def test_a_table_with_named_rows_is_fixed_unless_the_edc_says_otherwise():
    visits = json.loads((ROOT / "edc_fixtures" / "visits.json").read_text())["visits"]
    vitals = copy.deepcopy(next(c for v in visits for c in v["crfs"] if c["crfName"] == "VITAL SIGNS"))
    assert not visit_forms.build_structured_crf(vitals)["section"]["group"]["dynamic"]
    table = next(f for f in vitals["fields"] if f.get("control_type") == "table")
    table["vAttributes"] = json.dumps({"control_name": "Dynamic Table"})
    assert visit_forms.build_structured_crf(vitals)["section"]["group"]["dynamic"]


def test_the_edc_flag_wins_over_the_default():
    assert not visit_forms.build_structured_crf(_meds_crf(dynamic="false"))["section"]["group"]["dynamic"]
    assert visit_forms.build_structured_crf(_meds_crf(dynamic=True))["section"]["group"]["dynamic"]


def test_the_reader_is_told_to_read_every_row_of_a_dynamic_table():
    import fields
    definition = visit_forms.build_definition(_visit(_meds_crf(rows=1)), [])
    messages = fields.form_prompt("", definition, {})
    assert "Read EVERY filled row" in json.dumps(messages)
    fixed = visit_forms.build_definition(_visit(_meds_crf(rows=1, dynamic=False)), [])
    assert "Read EVERY filled row" not in json.dumps(fields.form_prompt("", fixed, {}))


# --------------------------------------------------------------------------- entry → save


def test_each_cell_goes_to_its_own_edc_field():
    crf = _meds_crf(rows=3)
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    reads = [
        _read(sid, gid, 1, ids["S No."], "1"), _read(sid, gid, 1, ids["Medication"], "Paracetamol"),
        _read(sid, gid, 1, ids["Dose"], "500 mg"),
        _read(sid, gid, 2, ids["S No."], "2"), _read(sid, gid, 2, ids["Medication"], "Ibuprofen"),
        _read(sid, gid, 2, ids["Dose"], "200 mg"),
    ]
    form = mapping.build_form(definition, reads, None)
    sent, warnings = _save(definition, form)
    assert sent == {
        _cell_id(crf, 1, "S No."): "1", _cell_id(crf, 1, "Medication"): "Paracetamol",
        _cell_id(crf, 1, "Dose"): "500 mg",
        _cell_id(crf, 2, "S No."): "2", _cell_id(crf, 2, "Medication"): "Ibuprofen",
        _cell_id(crf, 2, "Dose"): "200 mg",
    }
    assert warnings == []


def test_a_row_filled_lower_down_keeps_its_printed_position():
    crf = _meds_crf(rows=3)
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    form = mapping.build_form(definition, [_read(sid, gid, 3, ids["Medication"], "Aspirin")], None)
    assert len(form["sections"][0]["groups"][0]["instances"]) == 3  # empty rows still shown
    sent, _ = _save(definition, form)
    assert sent == {_cell_id(crf, 3, "Medication"): "Aspirin"}


def test_only_changed_cells_are_sent_when_the_edc_already_has_the_table():
    crf = _meds_crf(rows=2, values={(1, "Medication"): "Paracetamol", (1, "Dose"): "500 mg"})
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    reads = [_read(sid, gid, 1, ids["Medication"], "Paracetamol"),
             _read(sid, gid, 1, ids["Dose"], "650 mg")]
    sent, _ = _save(definition, mapping.build_form(definition, reads, None))
    assert sent == {_cell_id(crf, 1, "Dose"): "650 mg"}


def test_a_reviewer_typing_into_an_empty_row_is_sent():
    crf = _meds_crf(rows=2)
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    form = mapping.build_form(definition, [], None)
    cell = next(f for f in form["sections"][0]["groups"][0]["instances"][1]["fields"]
                if f["field_id"] == ids["Medication"])
    cell.update(value="Metformin", status="manual")
    sent, _ = _save(definition, form)
    assert sent == {_cell_id(crf, 2, "Medication"): "Metformin"}


def test_a_cleared_cell_is_sent_as_blank():
    crf = _meds_crf(rows=1, values={(1, "Dose"): "500 mg"})
    definition = visit_forms.build_definition(_visit(crf), [])
    _, _, ids = _ids(definition)
    form = mapping.build_form(definition, [], None)
    cell = next(f for f in form["sections"][0]["groups"][0]["instances"][0]["fields"]
                if f["field_id"] == ids["Dose"])
    cell.update(value=None, status="edited")
    sent, _ = _save(definition, form)
    assert sent == {_cell_id(crf, 1, "Dose"): ""}


def test_label_column_is_never_sent():
    visits = json.loads((ROOT / "edc_fixtures" / "visits.json").read_text())["visits"]
    vitals = copy.deepcopy(next(c for v in visits for c in v["crfs"] if c["crfName"] == "VITAL SIGNS"))
    definition = visit_forms.build_definition(_visit(vitals), [])
    form = mapping.build_form(definition, [], None)
    for instance in form["sections"][0]["groups"][0]["instances"]:
        for field in instance["fields"]:
            if field.get("type") == "label":
                field.update(value="Changed", status="edited")
    sent, _ = _save(definition, form)
    assert sent == {}


# --------------------------------------------------------------------------- overflow


def test_rows_read_beyond_a_fixed_table_are_reported():
    crf = _meds_crf(rows=2, dynamic=False)
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    reads = [_read(sid, gid, n, ids["Medication"], f"Drug {n}") for n in (1, 2, 3, 4)]
    form = mapping.build_form(definition, reads, None)
    assert len(form["sections"][0]["groups"][0]["instances"]) == 2
    assert form["table_overflow"] == [{"section": "CONMEDS", "table": "Concomitant medications",
                                       "rows_available": 2, "rows_read": 4}]


def test_no_overflow_notice_when_everything_fits():
    crf = _meds_crf(rows=2)
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    form = mapping.build_form(definition, [_read(sid, gid, 2, ids["Dose"], "5 mg")], None)
    assert "table_overflow" not in form


def test_a_value_in_a_row_a_fixed_table_lacks_warns_instead_of_vanishing():
    crf = _meds_crf(rows=1, dynamic=False)
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    form = mapping.build_form(definition, [], None)
    group = form["sections"][0]["groups"][0]
    extra = copy.deepcopy(group["instances"][0])
    extra.update(instance=2, source_instance=2)
    for field in extra["fields"]:
        if field["field_id"] == ids["Medication"]:
            field.update(value="Atorvastatin", status="manual")
    group["instances"].append(extra)
    sent, warnings = _save(definition, form)
    assert sent == {}
    assert any("row 2" in w and "Medication" in w for w in warnings)


def test_a_cell_missing_from_an_existing_row_is_not_reported_as_a_missing_row():
    """Vital signs print "Unit" on the temperature row only. A value in another
    row's Unit has no cell to go to, but that row is in the EDC: no warning."""
    fields = [{"field_id": 1, "field_name": "Vitals", "control_type": "table", "field_col": 1,
               "field_row": 1, "field_seq": 4}]
    fields += [_cell(11, "Pulse", 1, 1, control="label"), _cell(12, "Result", 1, 2),
               _cell(21, "Temperature", 2, 1, control="label"), _cell(22, "Result", 2, 2),
               _cell(23, "Unit", 2, 3)]
    crf = {"crfId": 60, "crfName": "VITAL SIGNS", "crf_seq": 1, "fields": fields}
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    reads = [_read(sid, gid, 1, ids["Unit"], "C"), _read(sid, gid, 2, ids["Unit"], "C"),
             _read(sid, gid, 1, ids["Result"], "72")]
    sent, warnings = _save(definition, mapping.build_form(definition, reads, None))
    assert sent == {12: "72", 23: "C"}
    assert warnings == []


# --------------------------------------------------------------------------- dynamic rows


def test_every_row_on_the_page_is_shown_for_a_dynamic_table():
    crf = _meds_crf(rows=2)
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    reads = [_read(sid, gid, n, ids["Medication"], f"Drug {n}") for n in (1, 2, 3, 4, 5)]
    form = mapping.build_form(definition, reads, None)
    rows = form["sections"][0]["groups"][0]["instances"]
    assert len(rows) == 5 and "table_overflow" not in form
    assert [f["value"] for r in rows for f in r["fields"] if f["field_id"] == ids["Medication"]] == \
        [f"Drug {n}" for n in range(1, 6)]


def test_rows_the_edc_lacks_are_sent_as_new_rows():
    crf = _meds_crf(rows=2)
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    reads = [_read(sid, gid, 1, ids["Medication"], "Paracetamol"),
             _read(sid, gid, 3, ids["Medication"], "Aspirin"),
             _read(sid, gid, 3, ids["Dose"], "75 mg"),
             _read(sid, gid, 4, ids["Medication"], "Metformin")]
    form = mapping.build_form(definition, reads, None)
    sent, warnings = _save(definition, form)
    assert sent == {_cell_id(crf, 1, "Medication"): "Paracetamol"} and warnings == []
    cells, delta = _new_cells(definition, form)
    assert [(c["table_row_number"], c["field_name"], c["value"]) for c in cells] == [
        (3, "Medication", "Aspirin"), (3, "Dose", "75 mg"), (4, "Medication", "Metformin")]
    for cell in cells:
        # The EDC's model: the column's own id, a new detail record (0), the row number.
        assert cell["field_id"] == _cell_id(crf, 1, cell["field_name"])
        assert cell["nStudyCRFEntryDtlID"] == 0
        assert cell["nParentSectionDtlID"] == 1 and cell["field_seq"] == 4
        assert cell["field_col"] == (2 if cell["field_name"] == "Medication" else 3)
    new = [c for c in delta["changes"] if c.get("new_row")]
    assert {c["label"] for c in new} == {"Medication (new row 3)", "Dose (new row 3)",
                                         "Medication (new row 4)"}


def test_a_blank_row_keeps_its_place_and_empty_cells_are_not_sent():
    crf = _meds_crf(rows=1)
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    form = mapping.build_form(definition, [_read(sid, gid, 4, ids["Dose"], "5 mg")], None)
    assert len(form["sections"][0]["groups"][0]["instances"]) == 4
    cells, _ = _new_cells(definition, form)
    assert [(c["table_row_number"], c["field_name"]) for c in cells] == [(4, "Dose")]


def test_new_row_numbers_follow_the_edc_last_row():
    crf = _meds_crf(rows=2)
    for field in crf["fields"]:  # the EDC numbers its rows 5 and 6
        if field.get("table_row_number"):
            field["table_row_number"] += 4
            field["field_row"] += 4
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    form = mapping.build_form(definition, [_read(sid, gid, 3, ids["Medication"], "Aspirin")], None)
    cells, _ = _new_cells(definition, form)
    assert [c["table_row_number"] for c in cells] == [7]


def test_a_reviewer_row_added_on_screen_is_sent_as_a_new_row():
    crf = _meds_crf(rows=1)
    definition = visit_forms.build_definition(_visit(crf), [])
    _, _, ids = _ids(definition)
    form = mapping.build_form(definition, [], None)
    group = form["sections"][0]["groups"][0]
    added = copy.deepcopy(group["instances"][0])
    added.update(instance=2, source_instance=2)
    for field in added["fields"]:
        field.update(value="Insulin" if field["field_id"] == ids["Medication"] else None,
                     status="manual")
    group["instances"].append(added)
    cells, _ = _new_cells(definition, form)
    assert [(c["table_row_number"], c["value"]) for c in cells] == [(2, "Insulin")]


def test_the_sample_edc_creates_the_new_rows(tmp_path):
    import asyncio
    import edc
    crf = _meds_crf(rows=1)
    fixture = {"visits": [{"protocolNo": "P1", "screeningNo": "S1", "visitName": "Visit 2",
                           "crfs": [crf]}]}
    path = tmp_path / "visits.json"
    path.write_text(json.dumps(fixture))
    definition = visit_forms.build_definition(_visit(copy.deepcopy(crf)), [])
    sid, gid, ids = _ids(definition)
    form = mapping.build_form(definition, [_read(sid, gid, 2, ids["Medication"], "Aspirin")], None)
    body, _ = visit_forms.build_save(definition, form, {})
    body.pop("_delta")
    asyncio.run(edc._fixture_save(path, body))
    saved = json.loads(path.read_text())["visits"][0]["crfs"][0]["fields"]
    row2 = [f for f in saved if f.get("table_row_number") == 2]
    assert [(f["field_name"], f["value"]) for f in row2] == [("Medication", "Aspirin")]
    assert row2[0]["field_id"] not in {f["field_id"] for f in crf["fields"]}


def test_the_cronos_add_row_flag_makes_a_table_dynamic():
    """What cronosedc.dev sends on the concomitant medications table."""
    crf = _meds_crf(rows=1)
    table = crf["fields"][0]
    table["vAttributes"] = json.dumps({"control_name": "Table", "data-add-row": "Y",
                                       "columns": "3", "rows": 1})
    assert visit_forms.build_structured_crf(crf)["section"]["group"]["dynamic"]
    table["vAttributes"] = json.dumps({"control_name": "Table", "data-add-row": "N"})
    assert not visit_forms.build_structured_crf(crf)["section"]["group"]["dynamic"]



# --------------------------------------------------------------------------- the live EDC today


def test_by_default_new_rows_are_held_back_and_the_rest_is_still_sent(monkeypatch):
    """cronosedc.dev refuses a whole save that carries a field_id-null cell, so
    until it can add rows they are not sent — and the reviewer is told which."""
    monkeypatch.delenv("EDC_NEW_ROWS", raising=False)
    crf = _meds_crf(rows=1)
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    reads = [_read(sid, gid, 1, ids["Medication"], "Crocin"),
             _read(sid, gid, 2, ids["Medication"], "Dolo"),
             _read(sid, gid, 3, ids["Medication"], "Paracetamol")]
    form = mapping.build_form(definition, reads, None)
    assert len(form["sections"][0]["groups"][0]["instances"]) == 3  # all shown for review
    sent, warnings = _save(definition, form)
    assert sent == {_cell_id(crf, 1, "Medication"): "Crocin"}
    cells, delta = _new_cells(definition, form)
    assert cells == [] and not [c for c in delta["changes"] if c.get("new_row")]
    assert any("Rows 2, 3 of “Concomitant medications” on CONMEDS were not sent" in w
               for w in warnings)


def test_no_save_body_ever_carries_a_null_field_id(monkeypatch):
    monkeypatch.delenv("EDC_NEW_ROWS", raising=False)
    crf = _meds_crf(rows=1)
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    form = mapping.build_form(definition, [_read(sid, gid, n, ids["Dose"], f"{n} mg")
                                           for n in (1, 2, 3, 4)], None)
    body, _ = visit_forms.build_save(definition, form, {})
    assert all(f.get("field_id") is not None for c in body["crfs"] for f in c["fields"])


def test_the_edc_max_rows_caps_a_dynamic_table():
    crf = _meds_crf(rows=1)
    crf["fields"][0]["vAttributes"] = json.dumps({"data-add-row": "Y", "maxrows": "5"})
    assert visit_forms.build_structured_crf(crf)["section"]["group"]["max_instances"] == 5
    crf["fields"][0]["vAttributes"] = json.dumps({"data-add-row": "Y"})
    assert visit_forms.build_structured_crf(crf)["section"]["group"]["max_instances"] == \
        visit_forms.DYNAMIC_MAX_ROWS



# --------------------------------------------------------------------------- audit columns


def test_reason_and_performed_by_travel_on_every_changed_field():
    crf = _meds_crf(rows=1, values={(1, "Dose"): "500 mg"})
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    reads = [_read(sid, gid, 1, ids["Medication"], "Crocin"),   # first entry
             _read(sid, gid, 1, ids["Dose"], "650 mg")]         # replaces "500 mg"
    form = mapping.build_form(definition, reads, None)
    dose_key = form["sections"][0]["groups"][0]["instances"][0]["fields"][2]["key"]
    body, _ = visit_forms.build_save(definition, form, {}, performed_by=4512)
    fields = {f["field_name"]: f for f in body["crfs"][0]["fields"]}
    assert fields["Medication"]["vRemarks"] == ""                         # first entry
    assert fields["Dose"]["vRemarks"] == visit_forms.UPDATE_REMARK         # an update
    assert all(f["iModifyBy"] == 4512 for f in fields.values())

    body, _ = visit_forms.build_save(definition, form, {}, reasons={dose_key: "Transcription error"},
                                     rescan_reason="Rescanned: page was cropped")
    fields = {f["field_name"]: f for f in body["crfs"][0]["fields"]}
    assert fields["Dose"]["vRemarks"] == "Transcription error"            # the reviewer's reason wins
    body, _ = visit_forms.build_save(definition, form, {}, rescan_reason="Rescanned: page was cropped")
    fields = {f["field_name"]: f for f in body["crfs"][0]["fields"]}
    assert fields["Dose"]["vRemarks"] == "Rescanned: page was cropped"    # else the rescan's remarks


def test_the_performed_by_key_can_be_renamed(monkeypatch):
    monkeypatch.setenv("EDC_PERFORMED_BY_FIELD", "iPerformedBy")
    crf = _meds_crf(rows=1)
    definition = visit_forms.build_definition(_visit(crf), [])
    sid, gid, ids = _ids(definition)
    form = mapping.build_form(definition, [_read(sid, gid, 1, ids["Medication"], "Crocin")], None)
    body, _ = visit_forms.build_save(definition, form, {}, performed_by=0)
    field = body["crfs"][0]["fields"][0]
    assert field["iPerformedBy"] == 0 and "iModifyBy" not in field
