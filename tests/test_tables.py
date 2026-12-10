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


# --------------------------------------------------------------------------- crossed-out rows


def _struck(sid, gid, row, fid, text):
    return {**_read(sid, gid, row, fid, None), "corrected": True, "struck_value": text}


def _crossed(reads, **crf):
    """(fields sent, changes) for a two-row table given reads(sid, gid, ids)."""
    crf = _meds_crf(**{"rows": 2, "dynamic": True, "values": {(2, "Medication"): "Dolo"}, **crf})
    definition = visit_forms.build_definition(_visit(crf), [])
    form = mapping.build_form(definition, reads(*_ids(definition)), None)
    # The round trip through the browser must not lose the strike-through.
    payload = mapping.revalidate({"form": json.loads(json.dumps(form))})
    body, _ = visit_forms.build_save(definition, payload["form"], {})
    return [f for c in body["crfs"] for f in c["fields"]], body["_delta"]["changes"]


def _whole_row(sid, gid, ids, row=2):
    return [_struck(sid, gid, row, ids["S No."], "02"),
            _struck(sid, gid, row, ids["Medication"], "Dolo"),
            _struck(sid, gid, row, ids["Dose"], "650 mg")]


def test_a_crossed_out_row_is_sent_inactive_and_the_rest_as_before():
    sent, changes = _crossed(lambda s, g, i: [
        _read(s, g, 1, i["Medication"], "Crocin"), *_whole_row(s, g, i)])
    active = [f for f in sent if f["table_row_number"] == 1]
    assert [f["value"] for f in active] == ["Crocin"] and "row_status" not in active[0]
    crossed = [f for f in sent if f["table_row_number"] == 2]
    assert len(crossed) == 3 and all(f["row_status"] == "N" for f in crossed)
    assert {f["field_name"]: f["value"] for f in crossed} == {
        "S No.": "", "Medication": "Dolo", "Dose": ""}   # the EDC's own values, untouched
    assert [c["new"] for c in changes if c["fieldName"] == "row_status"] == ["N"]


def test_a_serial_number_left_uncrossed_keeps_the_row_active():
    sent, _ = _crossed(lambda s, g, i: [_read(s, g, 2, i["S No."], "2"), *_whole_row(s, g, i)[1:]])
    assert all("row_status" not in f for f in sent)
    assert [f["value"] for f in sent if f["field_name"] == "Medication"] == [""]  # blanked


def test_one_uncrossed_entry_blanks_the_rest_instead():
    sent, _ = _crossed(lambda s, g, i: [*_whole_row(s, g, i)[:2], _read(s, g, 2, i["Dose"], "1")])
    assert all("row_status" not in f for f in sent)
    assert {f["field_name"]: f["value"] for f in sent} == {"Medication": "", "Dose": "1"}


@pytest.mark.parametrize("reads", [
    # some cells struck, one live
    lambda s, g, i: [_struck(s, g, 2, i["Medication"], "Dolo"), _read(s, g, 2, i["Dose"], "5 mg")],
    # struck, with a correction beside it
    lambda s, g, i: [{**_struck(s, g, 2, i["Medication"], "Dolo"), "value": "Crocin"},
                     _struck(s, g, 2, i["Dose"], "5 mg")],
    # dashes, as an entry or misreported as a strike-through
    lambda s, g, i: [_read(s, g, 2, i["Medication"], "-----")],
    lambda s, g, i: [_struck(s, g, 2, i["Medication"], "-----")],
    # a blank row
    lambda s, g, i: [],
    # one cell struck, another read as "NA" (stored as blank)
    lambda s, g, i: [{**_struck(s, g, 2, i["Medication"], "Dolo")},
                     {**_read(s, g, 2, i["Dose"], None), "evidence": "NA"}],
    # one cell struck, but the EDC holds Medication and the read saw nothing there
    lambda s, g, i: [_struck(s, g, 2, i["Dose"], "650 mg")],
    # the struck text is the word "null"
    lambda s, g, i: [_struck(s, g, 2, i["Medication"], "null")],
])
def test_any_other_row_never_carries_a_row_status(reads):
    sent, _ = _crossed(reads)
    assert all("row_status" not in f for f in sent)


def test_a_fixed_table_never_carries_a_row_status():
    assert _crossed(_whole_row, dynamic=False) == ([], [])


def test_a_crossed_out_row_the_edc_does_not_have_is_not_sent():
    assert _crossed(lambda s, g, i: _whole_row(s, g, i, row=3)) == ([], [])


def test_a_table_only_guessed_to_be_dynamic_never_carries_a_row_status():
    assert _crossed(_whole_row, dynamic=None) == ([], [])


def test_a_cell_the_reviewer_edited_keeps_the_row_active():
    definition = visit_forms.build_definition(
        _visit(_meds_crf(rows=2, dynamic=True, values={(2, "Medication"): "Dolo"})), [])
    form = mapping.build_form(definition, _whole_row(*_ids(definition)), None)
    cell = form["sections"][0]["groups"][0]["instances"][1]["fields"][1]
    cell["status"] = "edited"                      # cleared by hand
    body, _ = visit_forms.build_save(definition, form, {})
    sent = [f for c in body["crfs"] for f in c["fields"]]
    assert [f["value"] for f in sent] == [""] and "row_status" not in sent[0]


def test_a_crossed_out_row_warns_the_reviewer():
    definition = visit_forms.build_definition(_visit(_meds_crf(rows=2, dynamic=True)), [])
    form = mapping.build_form(definition, _whole_row(*_ids(definition)), None)
    _, warnings = visit_forms.build_save(definition, form, {})
    assert any("Row 2" in w and "inactive" in w for w in warnings)


def _live_crf(rows):
    """A dynamic table as the EDC returns it once saved (10 December 2026): every
    row shares the column's field_id, and only table_row_number tells them apart."""
    crf = _meds_crf(rows=1, dynamic=True)
    crf["fields"] = crf["fields"][:1] + [
        {**_cell(808 + col, name, 1, col, value=f"{name} {row}"), "table_row_number": row}
        for col, name in enumerate(("S No.", "Medication", "Dose"), start=1) for row in rows]
    return crf


def _inactive_rows(rows, struck):
    definition = visit_forms.build_definition(_visit(_live_crf(rows)), [])
    reads = _whole_row(*_ids(definition), row=struck)
    body, _ = visit_forms.build_save(definition, mapping.build_form(definition, reads, None), {})
    return [(f["field_id"], f["table_row_number"], f["value"])
            for c in body["crfs"] for f in c["fields"] if f.get("row_status") == "N"]


def test_rows_sharing_field_ids_are_deactivated_by_row_number():
    assert _inactive_rows((1, 2, 3, 4), 2) == [
        (809, 2, "S No. 2"), (810, 2, "Medication 2"), (811, 2, "Dose 2")]


def test_a_missing_edc_row_never_shifts_the_inactive_flag_to_the_next_row():
    assert _inactive_rows((1, 3, 4), 2) == []
    assert {row for _, row, _ in _inactive_rows((1, 3, 4), 3)} == {3}


def test_the_blank_template_row_is_not_deactivated():
    assert _inactive_rows((0,), 1) == []


def test_a_partly_struck_row_sends_the_struck_cells_blank():
    definition = visit_forms.build_definition(_visit(_live_crf((1, 2))), [])
    sid, gid, ids = _ids(definition)
    reads = [_struck(sid, gid, 1, ids["Medication"], "Crocin"),      # struck
             _read(sid, gid, 1, ids["Dose"], "Dose 1")]              # still live
    body, _ = visit_forms.build_save(definition, mapping.build_form(definition, reads, None), {})
    sent = [f for c in body["crfs"] for f in c["fields"]]
    assert [(f["field_id"], f["table_row_number"], f["value"]) for f in sent] == [(810, 1, "")]
    assert "row_status" not in sent[0]
    assert sent[0]["vRemarks"] == visit_forms.STRUCK_OUT_REMARK


def test_only_struck_out_cells_of_a_dynamic_table_are_sent_blank():
    blank = lambda reads, **kw: [f["value"] for f in _crossed(reads, **kw)[0]]
    live = lambda s, g, i: _read(s, g, 2, i["Dose"], "5 mg")
    # not read at all, or dashes reported as struck: the EDC's value is left alone
    assert "" not in blank(lambda s, g, i: [live(s, g, i)])
    assert "" not in blank(lambda s, g, i: [live(s, g, i), _struck(s, g, 2, i["Medication"], "---")])
    # a fixed table behaves as before
    assert "" not in blank(lambda s, g, i: [live(s, g, i), _struck(s, g, 2, i["Medication"], "Dolo")],
                           dynamic=False)


def test_a_strike_through_only_one_read_saw_neither_blanks_nor_deactivates():
    import fields
    definition = visit_forms.build_definition(_visit(_live_crf((1, 2))), [])
    sid, gid, ids = _ids(definition)
    base = {"evidence": None, "corrected": False, "struck_value": None, "rect": None}
    both = [{**base, **r} for r in _whole_row(sid, gid, ids)]
    second = copy.deepcopy(both)
    second[2].update(corrected=False, struck_value=None)      # the second read didn't see Dose struck
    rows = fields.reconcile(copy.deepcopy(both), second, prefer_second=False)
    body, warnings = visit_forms.build_save(
        definition, mapping.build_form(definition, rows, None), {})
    sent = [f for c in body["crfs"] for f in c["fields"]]
    assert [(f["field_id"], f["value"]) for f in sent] == [(809, ""), (810, "")]  # both saw these
    assert all("row_status" not in f for f in sent)
    assert any("two reads disagree" in w for w in warnings)
    # Both reads agree on every entry: the row is inactive.
    rows = fields.reconcile(copy.deepcopy(both), copy.deepcopy(both), prefer_second=False)
    body, _ = visit_forms.build_save(definition, mapping.build_form(definition, rows, None), {})
    assert all(f["row_status"] == "N" for c in body["crfs"] for f in c["fields"])


@pytest.mark.parametrize("marked, inactive", [(True, True), (False, False), (None, False)])
def test_the_reviewer_can_mark_a_row_crossed_out(marked, inactive):
    """Route-style case: one entry wasn't read as struck, so the read alone gives no N."""
    definition = visit_forms.build_definition(_visit(_live_crf((1, 2))), [])
    sid, gid, ids = _ids(definition)
    reads = [*_whole_row(sid, gid, ids)[:2], _read(sid, gid, 2, ids["Dose"], "1")]
    form = mapping.build_form(definition, reads, None)
    if marked is not None:
        form["sections"][0]["groups"][0]["instances"][1]["crossed_out"] = marked
    form = mapping.revalidate({"form": json.loads(json.dumps(form))})["form"]
    body, _ = visit_forms.build_save(definition, form, {})
    sent = [f for c in body["crfs"] for f in c["fields"]]
    assert {f["table_row_number"] for f in sent} == {2}
    assert [f.get("row_status") == "N" for f in sent] == [inactive] * 3


def test_the_reviewer_can_undo_a_row_read_as_crossed_out():
    definition = visit_forms.build_definition(_visit(_live_crf((1, 2))), [])
    form = mapping.build_form(definition, _whole_row(*_ids(definition)), None)
    form["sections"][0]["groups"][0]["instances"][1]["crossed_out"] = False
    body, _ = visit_forms.build_save(definition, form, {})
    assert all("row_status" not in f for c in body["crfs"] for f in c["fields"])


def test_marking_a_row_of_a_fixed_table_does_nothing():
    crf = _meds_crf(rows=2, dynamic=False)
    definition = visit_forms.build_definition(_visit(crf), [])
    form = mapping.build_form(definition, [], None)
    form["sections"][0]["groups"][0]["instances"][0]["crossed_out"] = True
    assert visit_forms.build_save(definition, form, {})[0]["crfs"] == []


# --------------------------------------------------------------------------- inactive in the EDC


def _inactive_definition():
    """Row 1 as the EDC returns it after an N (10 December 2026)."""
    crf = _live_crf((1, 2))
    for field in crf["fields"]:
        if field.get("table_row_number") == 1 and field["control_type"] != "table":
            field["row_status"] = "N"
    return visit_forms.build_definition(_visit(crf), [])


def test_the_edc_s_inactive_rows_are_read_back():
    definition = _inactive_definition()
    sid, gid, _ = _ids(definition)
    assert visit_forms.inactive_rows(definition) == [
        {"section_id": sid, "group_id": gid, "row": 1}]


def test_a_row_already_inactive_is_not_sent_again():
    definition = _inactive_definition()
    form = mapping.build_form(definition, _whole_row(*_ids(definition), row=1), None)
    form["sections"][0]["groups"][0]["instances"][0]["crossed_out"] = True
    body, warnings = visit_forms.build_save(definition, form, {})
    assert body["crfs"] == [] and warnings == []


def test_a_page_that_does_not_cross_out_an_inactive_row_says_so():
    definition = _inactive_definition()
    sid, gid, ids = _ids(definition)
    form = mapping.build_form(
        definition, [_read(sid, gid, 1, ids["Medication"], "Medication 1")], None)
    body, warnings = visit_forms.build_save(definition, form, {})
    assert body["crfs"] == []
    assert any("Row 1" in w and "inactive in the EDC" in w for w in warnings)


def test_make_row_active_sends_the_row_as_y_with_its_new_values():
    definition = _inactive_definition()
    sid, gid, ids = _ids(definition)
    form = mapping.build_form(
        definition, [_read(sid, gid, 1, ids["Medication"], "Changed")], None)
    form["sections"][0]["groups"][0]["instances"][0]["reactivate"] = True
    body, warnings = visit_forms.build_save(definition, form, {})
    cells = body["crfs"][0]["fields"]
    assert warnings == []
    assert {c["row_status"] for c in cells} == {"Y"}
    assert {c["table_row_number"] for c in cells} == {1}
    assert all(c["field_id"] is not None for c in cells)
    assert "Changed" in [c["value"] for c in cells]
    assert any(c["new"] == "Y" for c in body["_delta"]["changes"])


def test_make_row_active_does_nothing_to_a_row_that_is_already_active():
    definition = visit_forms.build_definition(_visit(_live_crf((1, 2))), [])
    sid, gid, ids = _ids(definition)
    form = mapping.build_form(
        definition, [_read(sid, gid, 1, ids["Medication"], "Changed")], None)
    form["sections"][0]["groups"][0]["instances"][0]["reactivate"] = True
    body, _ = visit_forms.build_save(definition, form, {})
    assert all("row_status" not in c for c in body["crfs"][0]["fields"])


# --------------------------------------------------------------------------- the EDC's row limit


def _limited(maxrows, rows=1):
    crf = _meds_crf(rows=rows)
    crf["fields"][0]["vAttributes"] = json.dumps({"data-add-row": "Y", "maxrows": str(maxrows)})
    return visit_forms.build_definition(_visit(crf), [])


def test_rows_past_the_edc_limit_are_named_and_the_rest_still_go():
    definition = _limited(3)
    sid, gid, ids = _ids(definition)
    reads = [_read(sid, gid, n, ids["Medication"], f"Drug {n}") for n in (1, 2, 3, 4, 5)]
    form = mapping.build_form(definition, reads, None)
    assert len(form["sections"][0]["groups"][0]["instances"]) == 3
    assert form["table_overflow"][0]["message"] == (
        "The EDC allows only 3 rows in CONMEDS: rows 4–5 on this page can't be sent.")
    cells, _ = _new_cells(definition, form)
    assert [c["value"] for c in cells] == ["Drug 2", "Drug 3"]


def test_a_row_past_the_limit_is_caught_even_with_blank_rows_before_it():
    definition = _limited(3)
    sid, gid, ids = _ids(definition)
    reads = [_read(sid, gid, n, ids["Medication"], f"Drug {n}") for n in (1, 5)]
    form = mapping.build_form(definition, reads, None)
    assert len(form["sections"][0]["groups"][0]["instances"]) == 1
    assert "row 5 on this page" in form["table_overflow"][0]["message"]


def test_a_limit_the_edc_sets_after_the_read_still_holds_at_submit():
    free = visit_forms.build_definition(_visit(_meds_crf(rows=1)), [])
    sid, gid, ids = _ids(free)
    reads = [_read(sid, gid, n, ids["Medication"], f"Drug {n}") for n in (1, 2, 3)]
    form = mapping.build_form(free, reads, None)
    definition = _limited(2)
    cells, _ = _new_cells(definition, form)
    assert [c["value"] for c in cells] == ["Drug 2"]
    _, warnings = visit_forms.build_save(definition, form, {})
    assert "The EDC allows only 2 rows in CONMEDS: row 3 on this page can't be sent." in warnings


@pytest.mark.parametrize("maxrows", [3, 5, 500, 3000])
def test_the_edc_s_number_is_the_only_row_limit(maxrows):
    group = _limited(maxrows)["sections"][0]["group"]
    assert group["max_instances"] == maxrows


def test_without_an_edc_limit_every_row_is_taken():
    definition = visit_forms.build_definition(_visit(_meds_crf(rows=1)), [])
    sid, gid, ids = _ids(definition)
    reads = [_read(sid, gid, n, ids["Medication"], f"Drug {n}") for n in range(1, 121)]
    form = mapping.build_form(definition, reads, None)
    assert len(form["sections"][0]["groups"][0]["instances"]) == 120
    assert "table_overflow" not in form
    assert len(_new_cells(definition, form)[0]) == 119
