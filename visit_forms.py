"""Shape a visit's EDC CRFs into a form definition the mapping stage understands.

`GetVisitCRFData` returns a flat list of names and values per CRF.  Everything
that makes a CRF renderable — which fields are a table, what the rows are, what
type a field is, which options it allows — is missing.  Two things recover it:

*   **The repetition itself.**  A table flattened to a name list shows up as the
    same names cycling round: `Result, Clinical evaluation, CS/NCS` five times
    over is one column set and five rows, not fifteen questions.  A new row
    starts wherever the name that opened the last row comes round again, which
    tolerates a row carrying an extra cell the others do not (body temperature
    has a unit; the other parameters do not).

*   **The committed CRF definitions.**  Where `cronos_forms/` describes the same
    CRF, it supplies the types, the options and — most valuable — the row label
    column the EDC has no slot for at all.

What the EDC cannot tell us is which *parameter* each row is: the rows carry no
label, so row order is the only thing tying a value to a row.  Every field
therefore keeps the index it arrived at, and rows stay pinned to their printed
position rather than being renumbered, so a value can never be written back
against the wrong parameter.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter
from difflib import SequenceMatcher
from typing import Any, Optional

import mapping

log = logging.getLogger("extraction.visit_forms")

# Below this the CRF is treated as unrecognised and rendered from the EDC alone;
# a wrong definition would put the wrong options on a field.
MIN_SECTION_SCORE = 0.55

_NON_ALNUM = re.compile(r"[^0-9a-z]+")


def _norm(label: str) -> str:
    return _NON_ALNUM.sub(" ", (label or "").lower()).strip()


def _slug(label: str, fallback: str) -> str:
    out = _NON_ALNUM.sub("_", (label or "").lower()).strip("_").upper()
    return (out or fallback)[:40]


def _similar(a: str, b: str) -> float:
    """How alike two field labels are, once punctuation and case are gone."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    # "Body temperature Unit" is the EDC's name for the definition's "Unit", and
    # "If abnormal, specify clinical significance (CS/NCS)" for its shorter twin.
    left, right = set(a.split()), set(b.split())
    if left <= right or right <= left:
        return 0.85
    return SequenceMatcher(None, a, b).ratio()


# --------------------------------------------------------------------------- tables


def infer_rows(names: list[str]) -> tuple[int, list[list[int]], list[str], bool]:
    """Split a flat field list into leading fields and repeating rows.

    Returns the number of fields before the table starts, the field indices
    making up each row, the shared column names in printed order, and whether
    each row opens with its own name.

    Two shapes turn up. In the first the row is bare — `Result, Clinical
    evaluation, CS/NCS` five times over — and nothing says which parameter each
    row is. In the second every row is introduced by its own uniquely named
    field, `Pulse rate (beats/min)` then `Result` and the rest. Those leading
    names are the rows' identities, not five extra columns, and treating them as
    columns produces a table as wide as the study.
    """
    norm = [_norm(name) for name in names]
    counts = Counter(norm)
    recurring = {name for name in norm if counts[name] >= 2 and name}
    if not recurring:
        return len(names), [], [], False

    # The column that opens each bare row: of the names recurring most often, the
    # one that appears first.
    most = max(counts[name] for name in recurring)
    key = min((name for name in recurring if counts[name] == most), key=norm.index)

    starts = [i for i, name in enumerate(norm) if name == key]
    if len(starts) < 2:
        return len(names), [], [], False

    labelled = _label_offset(norm, recurring, starts)
    if labelled:
        starts = [start - labelled for start in starts]

    rows = [
        list(range(start, starts[position + 1] if position + 1 < len(starts) else len(names)))
        for position, start in enumerate(starts)
    ]
    shared = [row[labelled:] for row in rows]
    return starts[0], rows, _columns(norm, names, shared), bool(labelled)


def _label_offset(norm: list[str], recurring: set[str], starts: list[int]) -> int:
    """How many fields before each row are that row's own name.

    Only counted when every row is introduced the same way and there is room
    before the first one; a run that appears on some rows and not others is a
    ragged table, not a label column.
    """
    if len(starts) < 2:
        return 0

    def trailing(stop: int, floor: int) -> int:
        """Unrepeated names immediately before `stop`, back as far as `floor`."""
        count = 0
        while stop - count - 1 >= floor and norm[stop - count - 1] not in recurring:
            count += 1
        return count

    runs = [trailing(starts[i], starts[i - 1]) for i in range(1, len(starts))]
    if not runs or min(runs) < 1 or len(set(runs)) != 1:
        return 0
    # The first row needs the same room, and something has to be left over for
    # the fields that sit above the table.
    return runs[0] if trailing(starts[0], 0) > runs[0] else 0


def _columns(norm: list[str], names: list[str], rows: list[list[int]]) -> list[str]:
    """Column names, ordered so a row with an extra cell slots it in the right place."""
    order: list[str] = []
    display: dict[str, str] = {}
    for row in rows:
        cursor = 0
        for index in row:
            name = norm[index]
            display.setdefault(name, names[index])
            if name in order:
                cursor = order.index(name) + 1
            else:
                order.insert(cursor, name)
                cursor += 1
    return [display[name] for name in order]


# --------------------------------------------------------------------------- matching


def _section_labels(section: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    out = [(_norm(f["label"]), f) for f in section.get("fields") or []]
    out += [(_norm(f["label"]), f) for f in (section.get("group") or {}).get("fields") or []]
    return out


def _score(crf_names: list[str], crf_name: str, section: dict[str, Any]) -> float:
    """How well a committed section describes this CRF."""
    labels = _section_labels(section)
    if not labels:
        return 0.0
    hits = [
        max(_similar(_norm(name), label) for label, _ in labels)
        for name in crf_names
    ]
    overlap = sum(hits) / len(hits)
    named = _similar(_norm(crf_name), _norm(section.get("name") or ""))
    return (0.8 * overlap) + (0.2 * named)


def match_section(crf: dict[str, Any],
                  forms: list[dict[str, Any]]) -> Optional[tuple[dict[str, Any], dict[str, Any], float]]:
    """The committed form and section that best describe this CRF, if any does."""
    names = [f.get("fieldName") or "" for f in crf.get("fields") or []]
    best: Optional[tuple[dict[str, Any], dict[str, Any], float]] = None
    for form in forms:
        for section in form.get("sections") or []:
            score = _score(names, crf.get("crfName") or "", section)
            if best is None or score > best[2]:
                best = (form, section, score)
    if best and best[2] >= MIN_SECTION_SCORE:
        return best
    return None


def _best_definition(label: str,
                     candidates: list[tuple[str, dict[str, Any]]]) -> Optional[dict[str, Any]]:
    """The committed field description closest to an EDC field name."""
    if not candidates:
        return None
    norm = _norm(label)
    scored = [(( _similar(norm, key)), field) for key, field in candidates]
    score, field = max(scored, key=lambda pair: pair[0])
    return field if score >= 0.7 else None


# ------------------------------------------------------------------- structured

# Newer deployments describe the CRF properly: every field carries a unique
# `field_id`, its `field_row`/`field_col` in the printed grid, the control it is
# drawn with, and the options it allows. None of that has to be guessed at, and
# `field_id` is what finally makes two fields both called "Result" tellable
# apart. The inference above stays for deployments still returning the flat list.

CONTROL_TYPES = {
    "select": "select",
    "radio": "radio",
    "checkbox": "select",
    "date": "date",
    "number": "number",
    "text": "text",
    "textarea": "textarea",
    "label": "label",
}


def is_structured(crf: dict[str, Any]) -> bool:
    """True when the CRF carries its own layout rather than needing inference."""
    return any(
        field.get("field_id") is not None and field.get("field_col") is not None
        for field in crf.get("fields") or []
    )


# ------------------------------------------------------------- dynamic tables
#
# The EDC is customisable: a table such as concomitant medications or adverse
# events grows a row for every entry, however many the page has. Such a table
# is read for every row filled in on the page, shown with all of them, and
# rows the EDC does not have yet are sent as new rows (see build_save).
#
# Until the EDC says so itself, a table counts as dynamic when it is free entry
# — no printed row names in its first column. A table whose rows are named
# ("Pulse rate", "Temperature") is a fixed list of questions and never grows.
# vAttributes can decide either way: "dynamic": true/false (or "allow_add_rows"),
# or "control_name": "Dynamic Table". The Cronos EDC sends "data-add-row": "Y"
# (verified against cronosedc.dev, December 2026).

# How many rows a table takes is the EDC's to say (vAttributes maxrows). This is
# only a guard for a table it sets no limit on: a misread row number, such as a
# year and month, must not open that many rows on screen.
DYNAMIC_MAX_ROWS = max(1, int(os.getenv("DYNAMIC_TABLE_MAX_ROWS") or 2000))


def new_rows_enabled() -> bool:
    """Whether rows a dynamic table doesn't have yet are sent to the EDC.

    Off by default. The cells are built to the EDC team's own model (each cell
    carries its column's field_id, table_row_number and nStudyCRFEntryDtlID 0),
    but tested on cronosedc.dev (2 December 2026) SaveVisitCRFData still maps a
    column's field_id to row 1 whatever row number is sent — sending a new row
    today would OVERWRITE row 1. Until the EDC's JSON API passes
    table_row_number through, new rows are read and shown but held back with a
    warning naming them. Set EDC_NEW_ROWS=send once the EDC team confirms the fix."""
    return (os.getenv("EDC_NEW_ROWS") or "off").strip().lower() == "send"


def row_limit_message(table: str, limit: int, rows: Any, *, edc_limit: bool) -> str:
    """Why rows past a dynamic table's limit can't be sent. `rows`: their numbers."""
    over = sorted(rows)
    many = len(over) > 1
    if many and over[-1] - over[0] + 1 == len(over):
        listed = f"{over[0]}–{over[-1]}"
    else:
        listed = ", ".join(str(n) for n in over)
    return (f"{'The EDC' if edc_limit else 'eSource'} allows only {limit} "
            f"row{'' if limit == 1 else 's'} in {table}: row{'s' if many else ''} {listed} "
            f"on this page can't be sent.")


def _flag(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str) and value.strip():
        return value.strip().lower() in ("1", "true", "yes", "y")
    return None


def is_dynamic_table(attributes: dict[str, Any], rows_are_named: bool) -> bool:
    # "data-add-row": "Y" is what the Cronos EDC sends on a table that grows.
    for key in ("data-add-row", "dynamic", "allow_add_rows", "allowAddRows", "isDynamic"):
        decided = _flag(attributes.get(key))
        if decided is not None:
            return decided
    name = re.sub(r"[\s_-]", "", str(attributes.get("control_name") or "")).lower()
    if name in ("dynamictable", "dynamicgrid", "repeatingtable"):
        return True
    return not rows_are_named


def _int(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _attributes(field: dict[str, Any]) -> dict[str, Any]:
    raw = field.get("vAttributes")
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        log.warning("unreadable vAttributes on field %s", field.get("field_id"))
        return {}


def _csv_options(attributes: dict[str, Any]) -> Optional[list[str]]:
    """The options a control offers, from its CSV datasource.

    The list is written with a leading comma — ",Normal,Abnormal" — so the empty
    first entry is the unset state and is not an option a reviewer can pick.
    """
    raw = attributes.get("data-csv")
    if not isinstance(raw, str) or not raw.strip():
        return None
    options = [part.strip() for part in raw.split(",") if part.strip()]
    return options or None


def _structured_field(field: dict[str, Any], field_id: str) -> dict[str, Any]:
    attributes = _attributes(field)
    control = str(field.get("control_type") or "text").lower()
    built: dict[str, Any] = {
        "field_id": field_id,
        "label": field.get("field_name") or field.get("fieldName") or field_id,
        "type": CONTROL_TYPES.get(control, "text"),
        "edc_index": None,
    }
    options = _csv_options(attributes)
    if options:
        built["options"] = options
    if attributes.get("max"):
        built["max_length"] = attributes["max"]
    decimals = _decimals(attributes)
    if built["type"] == "number" and decimals is not None:
        built["decimals"] = decimals
    return built


def _decimals(attributes: dict[str, Any]) -> Optional[int]:
    """Decimal places a number field takes, if the EDC says (assumed attribute
    names: decimals / decimal_places / precision, data-type integer, step, or
    a format mask such as "##.#")."""
    for key in ("decimals", "decimal_places", "decimalPlaces", "data-decimals", "precision"):
        value = _int(attributes.get(key))
        if value is not None:
            return max(0, value)
    kind = str(attributes.get("data-type") or attributes.get("datatype")
               or attributes.get("data_type") or "").strip().lower()
    if kind in ("int", "integer", "whole", "wholenumber"):
        return 0
    step = str(attributes.get("step") or "").strip()
    if re.fullmatch(r"\d+", step):
        return 0
    if re.fullmatch(r"0?\.(\d+)", step):
        return len(step.split(".", 1)[1])
    mask = str(attributes.get("format") or attributes.get("mask") or "")
    if re.fullmatch(r"[#9]+(\.[#9]+)?", mask):
        return len(mask.split(".", 1)[1]) if "." in mask else 0
    return None


def build_structured_crf(crf: dict[str, Any]) -> dict[str, Any]:
    """One CRF as a section definition, read straight off the EDC's own layout."""
    fields = crf.get("fields") or []
    section_id = f"C{crf.get('crfId')}"
    address: dict[str, int] = {}

    # A table and its cells share a field_seq; the cells alone carry a parent id.
    cells: dict[Any, list[dict[str, Any]]] = {}
    for field in fields:
        if field.get("nParentSectionDtlID"):
            cells.setdefault(field.get("field_seq"), []).append(field)

    # An address indexes the field list, the same as the inferred path, so one
    # save routine serves both. The EDC's own field_id travels beside it.
    position = {id(field): index for index, field in enumerate(fields)}

    built_fields: list[dict[str, Any]] = []
    new_rows: dict[str, dict[str, Any]] = {}
    group: Optional[dict[str, Any]] = None
    row_labels: list[str] = []
    taken: set[str] = set()

    for field in fields:
        if field.get("nParentSectionDtlID"):
            continue
        control = str(field.get("control_type") or "").lower()
        if control == "table":
            group, row_labels, mapped = _structured_group(
                field, cells.get(field.get("field_seq")) or [], section_id, position
            )
            new_rows[group["group_id"]] = group.pop("_new_row")
            address.update(mapped)
            continue
        field_id = _unique(_slug(field.get("field_name") or "", f"F{field.get('field_id')}"), taken)
        taken.add(field_id)
        built_fields.append(_structured_field(field, field_id))
        address[f"{section_id}||1|{field_id}"] = position[id(field)]

    return {
        "section": {
            "section_id": section_id,
            "name": crf.get("crfName") or f"CRF {crf.get('crfId')}",
            "description": None,
            "fields": built_fields,
            "group": group,
        },
        "edc": {
            "crfId": crf.get("crfId"),
            "crfName": crf.get("crfName"),
            "crf_seq": crf.get("crf_seq"),
            "section_id": section_id,
            "structured": True,
            "fields": [
                {"fieldName": f.get("field_name") or f.get("fieldName") or "",
                 "field_id": f.get("field_id"), "index": i,
                 "value": f.get("value") or "",
                 "imageId": f.get("imageId"),
                 # The field exactly as it arrived. The save hands each one back
                 # unchanged apart from its value, so the request mirrors the
                 # response — which is what the endpoint took before the layout
                 # was added, and there is no reason for that to have changed.
                 "record": f}
                for i, f in enumerate(fields)
            ],
            "rows": [[]] * len(row_labels),
            # How to add a row to a dynamic table: per group, the template cell
            # of each column and the EDC's last row number.
            "new_rows": new_rows,
            "address": address,
            "matched": True,
            "matched_form": "edc-layout",
            "match_score": 1.0,
        },
    }


def _structured_group(container: dict[str, Any], cells: list[dict[str, Any]],
                      section_id: str,
                      position: dict[int, int]) -> tuple[dict[str, Any], list[str], dict[str, int]]:
    """The table a container field declares, and where each cell writes back."""
    address: dict[str, int] = {}
    rows = sorted({int(c.get("table_row_number") or c.get("field_row") or 1) for c in cells})
    columns = sorted({int(c.get("field_col") or 1) for c in cells})
    by_cell = {
        (int(c.get("table_row_number") or c.get("field_row") or 1), int(c.get("field_col") or 1)): c
        for c in cells
    }

    group_id = f"{section_id}TBL"
    definitions: list[dict[str, Any]] = []
    ids: dict[int, str] = {}
    taken: set[str] = set()
    for column in columns:
        sample = next((by_cell[(row, column)] for row in rows if (row, column) in by_cell), None)
        if sample is None:
            continue
        label_column = str(sample.get("control_type") or "").lower() == "label"
        # Column one names each row, so its heading comes from the table itself
        # rather than from whichever parameter happens to sit in the first row.
        heading = container.get("field_name") if label_column else sample.get("field_name")
        field_id = _unique(_slug(heading or f"COL{column}", f"COL{column}"), taken)
        taken.add(field_id)
        built = _structured_field(sample, field_id)
        built["label"] = heading or built["label"]
        if label_column:
            # A label control is printed text in the EDC, not an entry field:
            # shown read-only and never sent.
            built["type"] = "label"
            # It names the row rather than holding data a reviewer entered, so it
            # is not boxed on the page in its own right — the row's values carry
            # it into their own boxes instead.
            built["row_name"] = True
        definitions.append(built)
        ids[column] = field_id

    # A label column identifies the row ("Pulse rate"). A data column such as
    # S No. carries the same field name on every row — that name is the header,
    # and the handwritten number is the cell, not the row title.
    first_labels_rows = False
    if rows and columns:
        first_cell = by_cell.get((rows[0], columns[0])) or {}
        first_labels_rows = str(first_cell.get("control_type") or "").lower() == "label"

    attributes = _attributes(container)
    dynamic = is_dynamic_table(attributes, first_labels_rows)
    # A dynamic table's rows keep the EDC's own numbers: it can return rows 1, 3
    # and 4, and matching by order would file row 3's cells under row 2.
    declared = is_dynamic_table(attributes, rows_are_named=True)
    own_numbers = declared and all(c.get("table_row_number") is not None for c in cells)
    last_row = max(rows) if rows else 0
    row_count = last_row if own_numbers else len(rows)

    labels: list[str] = []
    for position_in_table, row in enumerate(rows, start=1):
        number = row if own_numbers else position_in_table
        if first_labels_rows:
            first = by_cell.get((row, columns[0])) if columns else None
            labels.append((first or {}).get("field_name") or f"Row {row}")
        else:
            # One slot per printed row, so the visit still reports its row count.
            labels.append("")
        for column in columns:
            cell = by_cell.get((row, column))
            if cell is None or column not in ids:
                continue
            address[f"{section_id}|{group_id}|{number}|{ids[column]}"] = position[id(cell)]

    # A new row copies each column's cell from the first row the EDC has:
    # its name, control and place in the table, with no field_id yet.
    templates = {}
    for column in columns:
        sample = next((by_cell[(row, column)] for row in rows if (row, column) in by_cell), None)
        if sample is not None and column in ids:
            templates[ids[column]] = position[id(sample)]
    edc_max = _int(attributes.get("maxrows") or attributes.get("max_rows")) or None
    if not dynamic:
        edc_max = None
    max_instances = (max(row_count, edc_max or DYNAMIC_MAX_ROWS) if dynamic
                     else (len(rows) or 1))
    group = {
        "group_id": group_id,
        "label": container.get("field_name") or "Rows",
        "row_label": container.get("field_name") or "Row",
        # A dynamic table is read for as many rows as the page has; a fixed one
        # for the rows the EDC holds.
        # The EDC's own "Max Rows" (vAttributes maxrows) caps a dynamic table.
        "max_instances": max_instances,
        "edc_max_rows": edc_max,  # None: the EDC sets no limit, only ours applies
        "edc_rows": row_count,
        "dynamic": dynamic,
        "declared_rows": _int(attributes.get("rows")),
        "positional_rows": True,
        "row_names": labels,
        "fields": definitions,
        # Server-side only (moved into the CRF's edc block by the caller).
        "_new_row": {"templates": templates, "last_row": last_row,
                     "edc_rows": row_count,
                     "max_rows": max_instances, "edc_limit": bool(edc_max),
                     "declared": declared},
    }
    return group, labels, address


# --------------------------------------------------------------------------- building


def _describe(label: str, field_id: str, definition: Optional[dict[str, Any]],
              edc_index: Optional[int]) -> dict[str, Any]:
    """One field for the definition, taking type and options from the match."""
    out: dict[str, Any] = {
        "field_id": field_id,
        "label": label,
        "type": (definition or {}).get("type", "text"),
    }
    for key in ("options", "unit", "required", "description"):
        if definition and definition.get(key) is not None:
            out[key] = definition[key]
    # A field with no index is ours, not the EDC's — the row label it has no slot
    # for. It is shown and read, but never written back.
    out["edc_index"] = edc_index
    return out


def _row_label_field(section: Optional[dict[str, Any]],
                     used: set[str]) -> Optional[dict[str, Any]]:
    """The committed group's row-label column, when the EDC has no equivalent.

    The EDC's rows are bare — no parameter name, no system examined. Carrying the
    definition's label column gives the reviewer a row heading and gives the model
    something to tie each row to.
    """
    group = (section or {}).get("group") or {}
    for field in group.get("fields") or []:
        if _norm(field["label"]) in used:
            continue
        # The label column is the group's own row heading, by name.
        if _norm(field["label"]) == _norm(group.get("row_label") or ""):
            return field
    return None


def build_crf(crf: dict[str, Any], forms: list[dict[str, Any]]) -> dict[str, Any]:
    """One CRF as a section definition, plus the map back to EDC field indices."""
    if is_structured(crf):
        return build_structured_crf(crf)

    fields = crf.get("fields") or []
    names = [f.get("fieldName") or "" for f in fields]
    lead, rows, columns, labelled = infer_rows(names)

    matched = match_section(crf, forms)
    form, section, score = matched if matched else (None, None, 0.0)
    if matched:
        log.info("CRF %r matched %s/%s (%.2f)", crf.get("crfName"),
                 form.get("form_id"), section.get("section_id"), score)
    else:
        log.info("CRF %r has no committed definition — rendering from the EDC alone",
                 crf.get("crfName"))

    plain = [(_norm(f["label"]), f) for f in (section or {}).get("fields") or []]
    grouped = [(_norm(f["label"]), f) for f in ((section or {}).get("group") or {}).get("fields") or []]

    section_id = f"C{crf.get('crfId')}"
    address: dict[str, int] = {}

    built_fields = []
    for index in range(lead):
        definition = _best_definition(names[index], plain + grouped)
        field_id = (definition or {}).get("field_id") or _slug(names[index], f"F{index}")
        field_id = _unique(field_id, {f["field_id"] for f in built_fields})
        built_fields.append(_describe(names[index], field_id, definition, index))
        address[f"{section_id}||1|{field_id}"] = index

    group = None
    row_labels: list[str] = []
    if rows:
        used = {_norm(name) for name in columns}
        label_field = _row_label_field(section, used)
        group_fields = []
        naming: Optional[dict[str, Any]] = None
        if labelled:
            # Each row names itself, so the column is the EDC's own and carries a
            # value per row rather than being something we invent.
            heading = (label_field or {}).get("label") or names[lead - 1] or "Row"
            field_id = (label_field or {}).get("field_id") or _slug(heading, "ROWLABEL")
            naming = _describe(heading, field_id, label_field, None)
            naming["row_name"] = True
            group_fields.append(naming)
            row_labels = [names[row[0]] for row in rows]
        elif label_field:
            borrowed = _describe(label_field["label"], label_field["field_id"],
                                 label_field, None)
            borrowed["row_name"] = True
            group_fields.append(borrowed)
        by_column: dict[str, dict[str, Any]] = {}
        for column in columns:
            definition = _best_definition(column, grouped + plain)
            field_id = (definition or {}).get("field_id") or _slug(column, f"C{len(group_fields)}")
            field_id = _unique(field_id, {f["field_id"] for f in group_fields})
            built = _describe(column, field_id, definition, None)
            group_fields.append(built)
            by_column[_norm(column)] = built

        group_id = ((section or {}).get("group") or {}).get("group_id") or f"{section_id}ROW"
        row_label = ((section or {}).get("group") or {}).get("row_label") or "Row"
        group = {
            "group_id": group_id,
            "label": ((section or {}).get("group") or {}).get("label") or "Rows",
            "row_label": row_label,
            "max_instances": len(rows),
            # The EDC's rows are positional and unlabelled, so instance numbers
            # must stay pinned to the printed row rather than being compacted.
            "positional_rows": True,
            # The name each row goes by, where the EDC gives one. Shown as the
            # row heading so a reviewer sees "Pulse rate", not "Parameter 1".
            "row_names": row_labels,
            "fields": group_fields,
        }

        for number, row in enumerate(rows, start=1):
            body = row
            if naming is not None:
                address[f"{section_id}|{group_id}|{number}|{naming['field_id']}"] = row[0]
                body = row[1:]
            for index in body:
                field = by_column.get(_norm(names[index]))
                if not field:
                    continue
                address[f"{section_id}|{group_id}|{number}|{field['field_id']}"] = index

    return {
        "section": {
            "section_id": section_id,
            "name": crf.get("crfName") or f"CRF {crf.get('crfId')}",
            "description": (section or {}).get("description"),
            "fields": built_fields,
            "group": group,
        },
        "edc": {
            "crfId": crf.get("crfId"),
            "crfName": crf.get("crfName"),
            "section_id": section_id,
            "fields": [
            {"fieldName": name, "index": i,
             "value": (fields[i] or {}).get("value") or ""}
            for i, name in enumerate(names)
        ],
            "rows": rows,
            "address": address,
            "matched": bool(matched),
            "matched_form": (form or {}).get("form_id"),
            "match_score": round(score, 3),
        },
    }


def _unique(field_id: str, taken: set[str]) -> str:
    if field_id not in taken:
        return field_id
    for suffix in range(2, 100):
        candidate = f"{field_id}_{suffix}"
        if candidate not in taken:
            return candidate
    return field_id


def build_definition(visit: dict[str, Any],
                     forms: list[dict[str, Any]]) -> dict[str, Any]:
    """A whole visit as one form definition — one section per CRF."""
    ordered = sorted(visit.get("crfs") or [],
                     key=lambda crf: (crf.get("crf_seq") or 0, crf.get("crfId") or 0))
    built = [build_crf(crf, forms) for crf in ordered]
    return {
        "form_id": f"EDC-{visit.get('protocolNo')}-{visit.get('screeningNo')}-{visit.get('visitName')}",
        "form_name": f"{visit.get('visitName')} — {visit.get('protocolNo')}",
        "form_version": "live",
        "form_description": (
            f"Read live from the Cronos EDC for subject {visit.get('screeningNo')}."
        ),
        "visit": visit.get("visitName"),
        "sections": [item["section"] for item in built],
        "edc": {
            "protocolNo": visit.get("protocolNo"),
            "screeningNo": visit.get("screeningNo"),
            "visitName": visit.get("visitName"),
            "crfs": [item["edc"] for item in built],
        },
    }


# --------------------------------------------------------------------------- saving


# The EDC's audit columns (EDC team, December 2026): the reason for change goes
# in vRemarks on each field; "Performed By" is the user's iUserRoleMatrixID
# from the Cronos login, or 0. The JSON key for Performed By is the TVP column
# name iModifyBy unless EDC_PERFORMED_BY_FIELD says otherwise.
UPDATE_REMARK = "Updated from the source document in eSource"


def performed_by_field() -> str:
    return (os.getenv("EDC_PERFORMED_BY_FIELD") or "iModifyBy").strip() or "iModifyBy"


def _audit_columns(out: dict[str, Any], remark: Optional[str], performed_by: Any) -> dict[str, Any]:
    if remark is not None:
        out["vRemarks"] = remark
    if performed_by is not None:
        out[performed_by_field()] = performed_by
    return out


def _save_field(field: dict[str, Any], value: str, remark: Optional[str] = None,
                performed_by: Any = None) -> dict[str, Any]:
    """One field as SaveVisitCRFData wants it.

    A structured deployment identifies a field by `field_id` and reads its
    `field_name`, `table_row_number` and `control_type` alongside the value. A
    deployment still returning bare names has only `fieldName` to go on.
    """
    record = field.get("record") or {}
    out: dict[str, Any] = {}
    if field.get("field_id") is not None:
        out["field_id"] = field["field_id"]
        out["field_name"] = record.get("field_name") or field["fieldName"]
        out["value"] = value
        if record.get("table_row_number") is not None:
            out["table_row_number"] = record["table_row_number"]
        if record.get("control_type"):
            out["control_type"] = record["control_type"]
        _audit_columns(out, remark, performed_by)
    else:
        out["fieldName"] = field["fieldName"]
        out["value"] = value
    return out

# A value carrying one of these was flagged by `mapping._coerce` as something the
# field cannot represent. It stays on the review for a person to resolve; it does
# not go into the EDC.
BLOCKING_ISSUES = {"not_a_number", "not_an_allowed_option", "unrecognised_date",
                   "unrecognised_time"}


def repeated_names(crf: dict[str, Any]) -> dict[str, list[int]]:
    """Field names this CRF uses more than once, and the slots that share them.

    This only matters where the EDC has nothing else to go on. Measured against
    the deployment, `SaveVisitCRFData` resolved a field by its name alone —
    position was ignored, and so were index hints — so five fields called
    "Result" collapsed into one and the last value written won.

    A CRF that carries `field_id` per field is not exposed to that: every value
    is addressed by an id nothing else shares, and nothing is reported here.
    """
    if any(field.get("field_id") is not None for field in crf.get("fields") or []):
        return {}
    slots: dict[str, list[int]] = {}
    for field in crf.get("fields") or []:
        slots.setdefault(field["fieldName"], []).append(field["index"])
    return {name: indices for name, indices in slots.items() if len(indices) > 1}


def unsaveable(definition: dict[str, Any]) -> list[dict[str, Any]]:
    """Per CRF, the fields the EDC has no way to tell apart."""
    out = []
    for crf in definition["edc"]["crfs"]:
        repeated = repeated_names(crf)
        if not repeated:
            continue
        out.append({
            "crfName": crf["crfName"],
            "crfId": crf["crfId"],
            "names": [{"fieldName": name, "slots": len(indices)}
                      for name, indices in repeated.items()],
            "fields_affected": sum(len(indices) for indices in repeated.values()),
        })
    return out


_SPACES = re.compile(r"\s+")


def same_value(new: str, existing: str) -> bool:
    """True when a reviewed value says the same as what the EDC already holds.

    Whitespace and letter case are not a change; neither is the same date or
    number written another way ("16 Feb 2026" / "16/02/2026", "7.0" / "7").
    Anything else is.
    """
    left = _SPACES.sub(" ", (new or "").strip()).casefold()
    right = _SPACES.sub(" ", (existing or "").strip()).casefold()
    if left == right:
        return True
    if not left or not right:
        return False
    first, second = mapping.parse_date(left), mapping.parse_date(right)
    if first and second:
        return first == second
    try:
        return float(left) == float(right)
    except ValueError:
        return False


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value)


# A row crossed out on the page, in a dynamic table only, is sent as inactive.
ROW_STATUS_FIELD = "row_status"
ROW_INACTIVE = "N"
ROW_ACTIVE = "Y"
REACTIVATED_REMARK = "Row made active again by the reviewer"
CROSSED_OUT_REMARK = "Row crossed out on the source document"
MARKED_REMARK = "Row marked as crossed out by the reviewer"
STRUCK_OUT_REMARK = "Entry struck out on the source document"


def cell_struck_out(field: dict[str, Any]) -> bool:
    """Whether a cell's writing was struck out with nothing in its place, and the
    reviewer hasn't changed it since. Struck-out dashes don't count."""
    if field.get("value") not in (None, "") or field.get("status") in ("edited", "manual"):
        return False
    reading = field.get("reading") or {}
    text = str(reading.get("struck_value") or "").strip().lower()
    return bool(reading.get("corrected") and not reading.get("struck_unsure")
                and text not in ("null", "none")
                and any(ch.isalnum() for ch in text))


def row_crossed_out(fields: list[dict[str, Any]], in_edc: dict[str, str]) -> bool:
    """Whether every entry of a table row, from its serial number to its last
    column, was struck out with nothing in its place.

    At least one cell must hold struck-out writing; dashes ("-----") are an entry,
    not a strike-through. Anything that might be live keeps the row active: a
    value, a cell the reviewer edited, something read but not struck ("NA"), or
    an unstruck cell the EDC holds a value for. `in_edc` is the EDC's value per
    field_id.
    """
    struck = False
    for field in fields:
        if field.get("type") == "label" or field.get("row_name"):
            continue
        if field.get("value") not in (None, "") or field.get("status") in ("edited", "manual"):
            return False
        reading = field.get("reading") or {}
        if reading.get("struck_unsure"):
            return False  # the two reads disagree that it is struck
        if reading.get("corrected"):
            struck = struck or cell_struck_out(field)
        elif (field.get("source") or {}).get("evidence") or in_edc.get(field.get("field_id")):
            return False
    return struck


def _is_inactive(record: Optional[dict[str, Any]]) -> bool:
    status = (record or {}).get(ROW_STATUS_FIELD)
    return str(status or "").strip().upper() == ROW_INACTIVE


def inactive_rows(definition: dict[str, Any]) -> list[dict[str, Any]]:
    """The dynamic-table rows the EDC itself returns as inactive."""
    found = set()
    for crf in definition["edc"]["crfs"]:
        for addr, index in (crf.get("address") or {}).items():
            section_id, group_id, row, _ = addr.split("|", 3)
            declared = ((crf.get("new_rows") or {}).get(group_id) or {}).get("declared")
            if declared and _is_inactive(crf["fields"][index].get("record")):
                found.add((section_id, group_id, int(row)))
    return [{"section_id": s, "group_id": g, "row": r} for s, g, r in sorted(found)]


def build_save(definition: dict[str, Any], form: dict[str, Any],
               crops: dict[str, dict[str, Any]], *,
               reasons: Optional[dict[str, str]] = None,
               rescan_reason: Optional[str] = None,
               performed_by: Any = None) -> tuple[dict[str, Any], list[str]]:
    """The SaveVisitCRFData body for a reviewed form, and anything worth flagging.

    Only fields whose reviewed value differs from what the EDC already holds are
    sent (for a CRF without field ids, the full list in order, so position still
    identifies each field). A value the scan read that the EDC already has is not written again —
    re-sending it would add a no-op change to the EDC's own audit trail and
    attach a source image to a value nobody changed. A CRF with nothing to change
    is left out entirely, and when no CRF changes the body has no CRFs: the caller
    then skips the EDC call. Each sent field still carries its `field_id`, which
    is how the EDC tells same-named fields apart.

    The body carries a `_delta` summary (popped by the caller before sending):
    what changed, from what to what, and what was skipped as already equal.
    """
    edc = definition["edc"]
    by_section = {crf["section_id"]: crf for crf in edc["crfs"]}
    warnings: list[str] = []
    crfs: list[dict[str, Any]] = []
    used_crops: set[str] = set()
    changes: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    already_inactive = {(r["section_id"], r["group_id"], r["row"])
                        for r in inactive_rows(definition)}

    for section in form.get("sections") or []:
        meta = by_section.get(section["section_id"])
        if not meta:
            continue
        address = meta["address"]
        values: dict[int, str] = {}
        images: list[dict[str, Any]] = []
        images_by_index: dict[int, dict[str, Any]] = {}
        keys: dict[int, str] = {}
        labels: dict[int, Optional[str]] = {}
        new_cells: list[dict[str, Any]] = []
        remarks: dict[int, str] = {}
        inactive: dict[int, str] = {}  # cells of crossed-out rows → their remark
        reactivated: set[int] = set()  # cells of inactive rows being made active again
        held: dict[str, set[int]] = {}  # table label → screen rows not sent
        # (limit, whether it is the EDC's) → rows past what their table allows
        over_limit: dict[tuple[int, bool], set[int]] = {}
        dynamic = {g["group_id"]: bool(g.get("dynamic")) for g in section.get("groups") or []}
        group_labels = {g["group_id"]: g.get("label") for g in section.get("groups") or []}

        def declared_dynamic(group_id: Optional[str]) -> bool:
            """A table the EDC itself marks dynamic, not one we guessed."""
            return bool(((meta.get("new_rows") or {}).get(group_id or "") or {}).get("declared"))

        def add_new_cell(field: dict[str, Any], key: str, row: int,
                         growth: dict[str, Any], template_index: int) -> None:
            """A cell of a row the dynamic table doesn't have yet (assumed contract,
            docs/EDC-dynamic-tables.md): the column's template cell with no
            field_id, the EDC row number it should get, and new_row: true."""
            if field.get("value") in (None, ""):
                return  # an empty cell of a new row is not sent
            limit = growth.get("max_rows")
            if limit and row > limit:
                over_limit.setdefault((limit, bool(growth.get("edc_limit"))), set()).add(row)
                return
            if not new_rows_enabled():
                held.setdefault(growth.get("label") or "table", set()).add(row)
                return
            if set(field.get("issues") or []) & BLOCKING_ISSUES:
                warnings.append(f"“{field['label']}” in new row {row} reads {field['value']!r}, "
                                "which this field cannot hold. It was not sent.")
                return
            slot = meta["fields"][template_index]
            record = slot.get("record") or {}
            # Row N on screen past the EDC's existing rows is that many rows
            # after the EDC's last one.
            edc_row = growth["last_row"] + (row - growth.get("edc_rows", 0))
            value = _as_text(field["value"])
            # The EDC's model (EDC team, December 2026): every cell of a column
            # carries that column's id (nStudyCRFSectionDtlID — our field_id);
            # rows differ only by table_row_number; nStudyCRFEntryDtlID 0 means
            # a new detail record rather than an update of row 1.
            cell = {"field_id": slot.get("field_id"),
                    "field_name": record.get("field_name") or slot["fieldName"],
                    "value": value,
                    "table_row_number": edc_row,
                    "nStudyCRFEntryDtlID": 0,
                    "new_row": True}
            for name in ("control_type", "field_col", "field_seq", "nParentSectionDtlID"):
                if record.get(name) is not None:
                    cell[name] = record[name]
            _audit_columns(cell, (reasons or {}).get(field.get("key") or key) or "", performed_by)
            new_cells.append({"cell": cell, "key": field.get("key") or key,
                              "label": field.get("label"), "row": edc_row})
            crop_key = field.get("key") or key
            crop = crops.get(crop_key)
            if crop and crop.get("base64Data"):
                used_crops.add(crop_key)
                images.append({"field_id": cell["field_id"], "field_name": cell["field_name"],
                               "table_row_number": edc_row, "new_row": True,
                               **({"nParentSectionDtlID": cell["nParentSectionDtlID"]}
                                  if "nParentSectionDtlID" in cell else {}),
                               "fileName": f"{str(crop_key).replace('.', '_')}.png",
                               "contentType": crop.get("contentType") or "image/png",
                               "base64Data": crop["base64Data"]})

        def place(field: dict[str, Any], key: str, addr: str, row: Optional[int],
                  group_id: Optional[str] = None) -> None:
            if field.get("type") == "label":
                return  # printed text in the EDC, not data entry
            index = address.get(addr)
            if index is None:
                row_exists = any(k.startswith(addr.rsplit("|", 1)[0] + "|") for k in address)
                growth = (meta.get("new_rows") or {}).get(group_id or "") if group_id else None
                template = (growth or {}).get("templates", {}).get(field.get("field_id"))
                # The row-label column is ours, not the EDC's; it has nowhere to go.
                if field.get("value") is not None and field.get("edc_index") is not None:
                    warnings.append(f"“{field['label']}” has no field in the EDC and was not sent.")
                elif row is not None and not row_exists and growth and template is not None \
                        and dynamic.get(group_id or ""):
                    # A dynamic table row the EDC hasn't got yet: sent as a new
                    # row, built from the column's template cell (or held back
                    # while the EDC can't take one; see new_rows_enabled).
                    add_new_cell(field, key, row, {**growth, "label": group_labels.get(group_id)},
                                 template)
                elif field.get("value") is not None and row is not None \
                        and not field.get("row_name") and not row_exists:
                    # A whole row the EDC holds no cells for, in a table that
                    # can't grow: never lose it quietly. A row that exists but
                    # lacks this one cell — "Unit" printed only on the
                    # temperature row — is a cell that isn't there, not a
                    # missing row.
                    warnings.append(f"“{field['label']}” in row {row} of {meta['crfName']} has "
                                    "no field in the EDC and was not sent. Add the row in the "
                                    "EDC, then submit again.")
                return
            # A value the field cannot hold — "abc" in a number, "Not done" where
            # the options are Normal/Abnormal — is kept on screen for the reviewer
            # to fix, but it is not written into a clinical record as it stands.
            blocking = set(field.get("issues") or []) & BLOCKING_ISSUES
            if blocking and field.get("value") is not None:
                warnings.append(
                    f"“{field['label']}” reads {field['value']!r}, which this field cannot "
                    f"hold ({', '.join(sorted(blocking))}). It was left unchanged in the EDC."
                )
                return
            existing = meta["fields"][index].get("value") or ""
            if field.get("value") is None:
                # A blank the AI left is "not read", and leaves the EDC alone. A
                # value the reviewer deliberately cleared is a change: it is sent
                # as an empty value so the EDC matches the signed record. So is
                # an entry struck out in a dynamic-table row that isn't crossed
                # out as a whole (a whole row goes as row_status N instead).
                if not existing:
                    return
                if declared_dynamic(group_id) and (field.get("reading") or {}).get(
                        "struck_unsure"):
                    warnings.append(f"“{field['label']}” in row {row} of {meta['crfName']} may be "
                                    f"crossed out, but the AI's two reads disagree. The EDC keeps "
                                    f"“{existing}”. Check it against the page.")
                struck = declared_dynamic(group_id) and cell_struck_out(field)
                if field.get("status") not in ("edited", "manual") and not struck:
                    return
                new_value = ""
            else:
                new_value = _as_text(field["value"])
            if same_value(new_value, existing):
                skipped.append({"crfName": meta["crfName"], "label": field.get("label"),
                                "key": field.get("key") or key, "value": new_value})
                return
            values[index] = new_value
            keys[index] = field.get("key") or key
            labels[index] = field.get("label")
            # Reason for change, as the EDC audit shows it: the reviewer's own
            # reason for this field; else, replacing a value the EDC already
            # holds, the rescan's remarks; a first entry needs none.
            given = (reasons or {}).get(field.get("key") or key)
            default = (STRUCK_OUT_REMARK if not new_value and cell_struck_out(field)
                       else UPDATE_REMARK)
            remarks[index] = given or ((rescan_reason or default) if existing else "")
            # The browser keys crops by field.key. The reconstructed address is
            # the fallback when a payload was built without keys.
            crop_key = field.get("key") or key
            crop = crops.get(crop_key) or (crops.get(key) if key != crop_key else None)
            if crop and crop.get("base64Data"):
                used_crops.add(crop_key)
                if key != crop_key:
                    used_crops.add(key)
                slot = meta["fields"][index]
                blob = {
                    "fileName": f"{str(crop_key).replace('.', '_')}.png",
                    "contentType": crop.get("contentType") or "image/png",
                    "base64Data": crop["base64Data"],
                }
                images_by_index[index] = blob
                images.append({
                    **({"field_id": slot["field_id"]} if slot.get("field_id") is not None else {}),
                    "field_name": slot["fieldName"],
                    **blob,
                })

        def deactivate(group: dict[str, Any], instance: dict[str, Any], row: int) -> None:
            """Send a crossed-out row's cells as row_status N, values untouched."""
            first = None
            for field in instance.get("fields") or []:
                index = address.get(
                    f"{section['section_id']}|{group['group_id']}|{row}|{field['field_id']}")
                if index is None or field.get("type") == "label":
                    continue
                slot = meta["fields"][index]
                # Row 0 is the EDC's blank template: nothing is saved there yet.
                if slot.get("field_id") is None \
                        or (slot.get("record") or {}).get("table_row_number") == 0 \
                        or _is_inactive(slot.get("record")):
                    continue  # already inactive in the EDC
                inactive[index] = (rescan_reason or (
                    MARKED_REMARK if instance.get("crossed_out") else CROSSED_OUT_REMARK))
                first = first or field
            # No cells: a row the EDC doesn't have, so nothing to make inactive.
            if first:
                warnings.append(f"Row {row} of “{group.get('label') or 'Table'}” on "
                                f"{meta['crfName']} is crossed out and will be sent as "
                                "inactive. Check it against the page; choose Undo on that "
                                "row to keep it active.")
                changes.append({"crfName": meta["crfName"], "crfId": meta["crfId"],
                                "field_id": None, "fieldName": ROW_STATUS_FIELD,
                                "table_row_number": row,
                                "key": first.get("key"),
                                "label": f"{group.get('label') or 'Table'} — row {row} "
                                         "crossed out (inactive)",
                                "old": "", "new": ROW_INACTIVE})
            elif instance.get("crossed_out") \
                    and (section["section_id"], group["group_id"], row) not in already_inactive:
                warnings.append(f"Row {row} of “{group.get('label') or 'Table'}” on "
                                f"{meta['crfName']} is marked crossed out, but the EDC has no "
                                "saved row to make inactive. Nothing was sent for it.")

        def reactivate(group: dict[str, Any], instance: dict[str, Any], row: int) -> None:
            """Send an inactive row's cells as row_status Y, with the values being saved."""
            prefix = f"{section['section_id']}|{group['group_id']}|{row}|"
            cells = {index for addr, index in address.items() if addr.startswith(prefix)
                     and _is_inactive(meta["fields"][index].get("record"))
                     and meta["fields"][index].get("field_id") is not None}
            if not cells:
                return
            reactivated.update(cells)
            first = next(iter(instance.get("fields") or []), {})
            changes.append({"crfName": meta["crfName"], "crfId": meta["crfId"],
                            "field_id": None, "fieldName": ROW_STATUS_FIELD,
                            "table_row_number": row, "key": first.get("key"),
                            "label": f"{group.get('label') or 'Table'} — row {row} "
                                     "made active again",
                            "old": ROW_INACTIVE, "new": ROW_ACTIVE})

        for field in section.get("fields") or []:
            key = f"{section['section_id']}.{field['field_id']}"
            place(field, key, f"{section['section_id']}||1|{field['field_id']}", None)

        for group in section.get("groups") or []:
            for instance in group.get("instances") or []:
                # The printed row, not the display row: unfilled rows are dropped
                # before display, and the EDC stores rows by position.
                row = instance.get("source_instance") or instance["instance"]
                prefix = f"{section['section_id']}|{group['group_id']}|{row}|"
                in_edc = {addr[len(prefix):]: meta["fields"][index].get("value") or ""
                          for addr, index in address.items() if addr.startswith(prefix)}
                # The reviewer's own decision ("Mark crossed out", or its undo)
                # stands over what the read found.
                marked = instance.get("crossed_out")
                if declared_dynamic(group["group_id"]) and (
                        marked if isinstance(marked, bool)
                        else row_crossed_out(instance.get("fields") or [], in_edc)):
                    deactivate(group, instance, row)
                    continue
                if (section["section_id"], group["group_id"], row) in already_inactive:
                    if instance.get("reactivate") is True:
                        reactivate(group, instance, row)
                    else:
                        warnings.append(f"Row {row} of “{group.get('label') or 'Table'}” on "
                                        f"{meta['crfName']} is inactive in the EDC and stays "
                                        "inactive. To change that, choose Make row active on "
                                        "that row.")
                for field in instance.get("fields") or []:
                    key = (f"{section['section_id']}.{group['group_id']}."
                           f"{instance['instance']}.{field['field_id']}")
                    place(field, key,
                          f"{section['section_id']}|{group['group_id']}|{row}|{field['field_id']}",
                          row, group["group_id"])

        for (limit, edc_limit), rows_over in over_limit.items():
            warnings.append(row_limit_message(meta["crfName"], limit, rows_over,
                                              edc_limit=edc_limit))

        for label, rows_held in held.items():
            listed = ", ".join(str(n) for n in sorted(rows_held))
            many = len(rows_held) > 1
            warnings.append(
                f"Row{'s' if many else ''} {listed} of “{label}” on {meta['crfName']} "
                f"{'were' if many else 'was'} not sent: the EDC can't add table rows "
                f"through its API yet. Enter {'them' if many else 'it'} in the EDC by hand; "
                f"the rows it already has were sent as usual.")

        for name, indices in repeated_names(meta).items():
            written = [index for index in indices if values.get(index)]
            if len(written) > 1:
                warnings.append(
                    f"“{name}” names {len(indices)} separate fields on {meta['crfName']}, "
                    f"and the EDC saves by name alone — only one of the {len(written)} "
                    f"values read for it can be stored. Check this CRF in the EDC."
                )

        # Whole-page images for this CRF, keyed "<section>.__page.<n>" by the
        # browser. One per page the CRF's values were read from; a CRF spread
        # over two pages sends both. They belong to the CRF, not to a field,
        # so they carry the CRF's name and no field_id.
        prefix = f"{section['section_id']}.__page."
        for key in sorted(k for k in crops if k.startswith(prefix)):
            crop = crops.get(key) or {}
            if not crop.get("base64Data"):
                continue
            used_crops.add(key)
            page = key[len(prefix):]
            ext = "jpg" if "jpeg" in (crop.get("contentType") or "") else "png"
            images.append({
                "field_name": f"{meta['crfName']} — page {page}",
                "fileName": f"{section['section_id']}_page{page}.{ext}",
                "contentType": crop.get("contentType") or "image/jpeg",
                "base64Data": crop["base64Data"],
            })

        structured = all(f.get("field_id") is not None for f in meta["fields"])
        if not values and not new_cells and not inactive and not reactivated:
            # Nothing on this CRF differs from the EDC: send nothing for it, not
            # even the page images.
            used_crops.update(k for k in crops if k.startswith(f"{section['section_id']}."))
            continue
        for index, value in values.items():
            slot = meta["fields"][index]
            changes.append({"crfName": meta["crfName"], "crfId": meta["crfId"],
                            "field_id": slot.get("field_id"), "fieldName": slot["fieldName"],
                            "table_row_number": (slot.get("record") or {}).get("table_row_number"),
                            "key": keys.get(index), "label": labels.get(index) or slot["fieldName"],
                            "old": slot.get("value") or "", "new": value})
        for added in new_cells:
            changes.append({"crfName": meta["crfName"], "crfId": meta["crfId"],
                            "field_id": None, "fieldName": added["cell"]["field_name"],
                            "key": added["key"],
                            "label": f"{added['label'] or added['cell']['field_name']} "
                                     f"(new row {added['row']})",
                            "old": "", "new": added["cell"]["value"], "new_row": True})
        crf: dict[str, Any] = {
            "crfName": meta["crfName"],
            "crfId": meta["crfId"],
            # Exactly what SaveVisitCRFData documents per field: its id, its
            # name, its value, the row it sits in and the control it is drawn
            # with. The rest of the GET record — grid coordinates, vAttributes,
            # section sequence — is layout, not data, and is not echoed back;
            # nor is the source crop, which travels in `images` alone. A
            # deployment still on bare names gets `fieldName` and `value`.
            "fields": ([{**_save_field(field, values.get(field["index"],
                                                         _as_text(field.get("value"))),
                                       (remarks.get(field["index"]) or REACTIVATED_REMARK)
                                       if field["index"] in reactivated
                                       else remarks.get(field["index"]), performed_by),
                         **({ROW_STATUS_FIELD: ROW_ACTIVE} if field["index"] in reactivated
                            else {})}
                        for field in meta["fields"]
                        if field["index"] in values or field["index"] in reactivated]
                       + [{**_save_field(field, _as_text(field.get("value")),
                                         inactive[field["index"]], performed_by),
                           ROW_STATUS_FIELD: ROW_INACTIVE}
                          for field in meta["fields"] if field["index"] in inactive]
                       if structured else
                       # Without field ids the EDC can only tell same-named fields
                       # apart by position, so this CRF goes as its full list, the
                       # untouched fields carrying the values the EDC already has.
                       [_save_field(field, values.get(field["index"], field.get("value") or ""))
                        for field in meta["fields"]])
                      # Rows a dynamic table doesn't have yet, after the fields it has.
                      + [added["cell"] for added in new_cells],
            "images": images,
        }
        crfs.append(crf)

    leftover = [key for key in crops if key not in used_crops and (crops[key] or {}).get("base64Data")]
    if leftover:
        sample = ", ".join(f"“{key}”" for key in leftover[:6])
        more = f" and {len(leftover) - 6} more" if len(leftover) > 6 else ""
        warnings.append(
            f"{len(leftover)} source image{'' if len(leftover) == 1 else 's'} "
            f"did not match an EDC field ({sample}{more}) and were not sent."
        )

    payload = {
        "protocolNo": edc["protocolNo"],
        "screeningNo": edc["screeningNo"],
        "visitName": edc["visitName"],
        "crfs": crfs,
        "_delta": {"changes": changes, "skipped": skipped},
    }
    return payload, warnings


# A printed title at least this close to an EDC CRF's name (or to the CRF the
# definition matched) is that CRF. Below it the form is reported as missing.
FORM_TITLE_MATCH = 0.6


def missing_forms(titles: Optional[list[dict[str, Any]]],
                  definition: dict[str, Any]) -> list[dict[str, Any]]:
    """The forms printed on the scan that this EDC visit has no CRF for."""
    names = [_norm(crf.get("crfName") or "") for crf in definition.get("edc", {}).get("crfs") or []]
    names += [_norm(section.get("name") or "") for section in definition.get("sections") or []]
    names = [name for name in names if name]
    out = []
    for item in titles or []:
        title = _norm(item.get("title") or "")
        if not title:
            continue
        if names and max(_similar(title, name) for name in names) >= FORM_TITLE_MATCH:
            continue
        out.append({"title": item.get("title"), "page": item.get("page")})
    return out


# --------------------------------------------------------------------------- page routing


def section_pages(sections: list[dict[str, Any]], titles: Optional[list[dict[str, Any]]],
                  pages: list[int]) -> dict[str, list[int]]:
    """Which pages each CRF is printed on, from the form titles found on the scan.

    A form runs from the page its title is on to the page the next form starts on
    (inclusive: two forms often share a page). A CRF whose title wasn't found is
    given every page — sending too many pages costs a little; sending too few
    would lose values.
    """
    ordered = sorted({p for p in pages})
    if not ordered:
        return {}
    starts: list[tuple[int, str]] = []
    for item in titles or []:
        title = _norm(item.get("title") or "")
        try:
            page = int(item.get("page") or 0)
        except (TypeError, ValueError):
            continue
        if title and page in ordered:
            starts.append((page, title))
    starts.sort(key=lambda s: s[0])
    out: dict[str, list[int]] = {}
    for section in sections:
        name = _norm(section.get("name") or "")
        hits = [i for i, (_, title) in enumerate(starts)
                if name and _similar(title, name) >= FORM_TITLE_MATCH]
        if not hits:
            out[section["section_id"]] = list(ordered)
            continue
        mine: set[int] = set()
        for i in hits:
            first = starts[i][0]
            later = [p for p, _ in starts[i + 1:] if p > first]
            last = later[0] if later else ordered[-1]
            mine.update(p for p in ordered if first <= p <= last)
        out[section["section_id"]] = sorted(mine)
    return out
