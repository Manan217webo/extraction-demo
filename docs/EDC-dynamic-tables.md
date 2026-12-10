# Dynamic tables — what eSource assumes from the EDC

## Verified against cronosedc.dev (2 December 2026)

Tested live on ICR/26/005, subject 00009, visit "All Applicable"
(concomitant medications), signed in as a Cronos user.

| Question | What the EDC does |
|---|---|
| How a dynamic table is marked | `vAttributes` `"data-add-row": "Y"` (the EDC's screens call it "Table Type: Dynamic"); `"maxrows"` is its "Max Rows". eSource reads both. |
| Row numbers | An untouched template row is `table_row_number: 0`; once saved it becomes `1`. |
| Existing-row cells by `field_id` | Saved correctly (all 14 columns, checkbox included). |
| New-row cell with `field_id: null` | **The whole save is refused** (`400`, redirect to `/api/400.html`). |
| New-row cell with `field_id: 0` or no `field_id` | Accepted ("Saved"), but nothing is created. |
| Existing `field_id` with `table_row_number` / `field_row` / `tableRowNumber` / `rowNumber` = 2 | **Overwrites row 1** — the row number is ignored. |
| Date fields | Stored as text, as sent: `UN-Jan-1990`, `UN-UNK-1990` and other partial forms are accepted. |
| Performed By / Reason | Not visible through the API. Saves are made with the signed-in person's own Cronos token; check the EDC's audit trail for who and which reason it shows. |

### Second round, after the EDC team's answer (same day)

The EDC team documented the data model (`tblStudyCRFEntryDtl`): every cell of
a column carries the column's id (`nStudyCRFSectionDtlID`, our `field_id`),
rows differ only by `table_row_number`, and `nStudyCRFEntryDtlID = 0` marks a
new detail record. They confirmed partial dates (`UN-Jan-1990`,
`UN-UNK-1990`), the reason for change in **`vRemarks`** per field, and
Performed By as the user's `iUserRoleMatrixID` (or 0).

eSource now sends exactly that: `vRemarks` and Performed By (`iModifyBy`,
renameable with `EDC_PERFORMED_BY_FIELD`) on every changed field, and new-row
cells as `{field_id: <column id>, table_row_number: N, nStudyCRFEntryDtlID: 0}`.

Retested live:

| Sent | Result |
|---|---|
| `field_id 809, table_row_number 2, nStudyCRFEntryDtlID 0` | "Saved", but **row 1 was overwritten** |
| `nStudyCRFSectionDtlID 809` (no `field_id`), row 2, DtlID 0 | "Saved", ignored |
| Cronos `/api/auth/login` response | fields: accessToken, accessTokenExpiresAtUtc, assignments, expiresIn, passwordResetRequired, refreshToken, roles, statusCode, tokenType, userId — **no iUserRoleMatrixID** (none in the token either), so Performed By is sent as 0 |

The database model supports rows; the JSON API in front of it does not pass
`table_row_number` / `nStudyCRFEntryDtlID` through yet.

**So `SaveVisitCRFData` cannot add a table row today.** Until the EDC team
gives a way to, eSource reads and shows every row, saves the rows the EDC
has, and holds the extra rows back with a warning naming them
(`EDC_NEW_ROWS=off`, the default). Setting `EDC_NEW_ROWS=send` sends them in
the format below, which is what we propose to the EDC team.

---

The rest of this document is the proposed contract.

## The problem

A dynamic table (concomitant medications, adverse events, …) can hold any
number of rows: the same columns repeat once per entry. The EDC is
customisable and can create rows on demand. eSource used to read and send only
the rows the EDC already had, so entries written on further rows of the paper
were never read or sent.

eSource now reads **every filled row on the page**, shows them all for review
(the reviewer can also add a row the read missed), and sends rows the EDC does
not have yet as **new rows**.

## 1. Telling a dynamic table from a fixed one (`GetVisitCRFData`)

We assume the table's container field (`control_type: "table"`) says so in
`vAttributes`:

```json
{ "control_name": "Table", "dynamic": true, "rows": "1", "columns": "3" }
```

- `"dynamic": true` (or `"control_name": "Dynamic Table"`) — rows can be added.
- `"dynamic": false` — a fixed table; never add rows.

**Until the EDC sends this flag**, eSource decides by layout: a table whose
first column is a `label` control (named rows such as "Pulse rate",
"Temperature") is fixed; a free-entry table is dynamic.

We also assume a dynamic table always comes back with **at least one row of
cells** (empty is fine): each new row copies its columns from that row.

## 2. Saving a new row (`SaveVisitCRFData`)

Cells of rows the EDC already has are sent exactly as today, by `field_id`.

A cell of a row the EDC does not have yet is sent in the same `fields` list as:

```json
{
  "field_id": null,
  "field_name": "Medication",
  "value": "Aspirin",
  "table_row_number": 4,
  "control_type": "text",
  "field_col": 2,
  "field_seq": 3,
  "nParentSectionDtlID": 1787761349999,
  "new_row": true
}
```

`field_name`, `control_type`, `field_col`, `field_seq` and
`nParentSectionDtlID` are copied from the same column of the table's existing
row, so the EDC knows which table and which column the cell belongs to.

We assume the EDC will:

1. Create row `table_row_number` in the table identified by
   `nParentSectionDtlID` (and `field_seq`), with a new `field_id` for each cell.
2. Treat every `new_row` cell with the same `table_row_number` in one request
   as one row. Columns not sent (left blank on the page) are created empty.
3. Accept row numbers that are not consecutive: a blank row on the page keeps
   its place, so rows 2 and 4 may arrive without row 3. Create row 3 empty,
   or keep the gap.

**Row numbers:** the first new row is the EDC's highest existing
`table_row_number` + 1, and so on, in page order.

## 2a. A crossed-out row (`row_status`)

When every entry of a dynamic-table row, its serial number included, is struck through on the page with
nothing written in its place, each cell of that row is sent with
`"row_status": "N"` and the value the EDC already holds:

```json
{ "field_id": 812, "field_name": "Medication", "value": "Dolo",
  "table_row_number": 2, "control_type": "text", "row_status": "N" }
```

Only a table the EDC itself flags as dynamic qualifies, and any cell that might
be live (edited, read but not struck, or held by the EDC) keeps the row active.
Nothing else carries `row_status`. Dashes (`-----`), blank rows, rows with any
live value, fixed tables and plain fields are sent as before. A crossed-out row
the EDC doesn't have is not sent.

When only some cells of the row are struck through, the row stays active and
each struck cell is sent with `"value": ""`, clearing what the EDC holds; the
row's other cells are sent as usual.

Tested live on 10 December 2026: `row_status: "N"` is accepted ("Saved"), but
`GetVisitCRFData` returns the row with `row_status: "N"` on its cells (an active
row has no `row_status`). eSource reads it back: such a row isn't sent as `N`
again, and the review shows it as inactive. **Make row active** on that row sends
its cells with `row_status: "Y"`. Confirmed live on 10 December 2026: the row
reads back with no `row_status`, which means active.

## 3. Source images for new-row cells

A crop for a new-row cell goes in `images` without a `field_id`:

```json
{ "field_id": null, "field_name": "Medication", "table_row_number": 4,
  "new_row": true, "nParentSectionDtlID": 1787761349999,
  "fileName": "C27899_C27899TBL_4_MEDICATION.png",
  "contentType": "image/png", "base64Data": "…" }
```

We assume the EDC attaches it to the new cell with that name in that row.

## 4. Response (nice to have)

eSource reads the visit again after saving, so it does not depend on the
response. Returning the new ids would still help:

```json
"crfs": [{ "crfId": 27899, "status": "Saved",
           "newRows": [{ "table_row_number": 4, "field_name": "Medication", "field_id": 9010 }] }]
```

## 5. Limits

The EDC's Max Rows (`maxrows`) is the only row limit; without one, eSource takes
every row (`DYNAMIC_TABLE_MAX_ROWS`, 2000, only guards against a misread number). If
the EDC has its own limit, send it as `vAttributes.max_rows`.

## Where this lives in eSource

- `visit_forms.is_dynamic_table` — the dynamic/fixed decision.
- `visit_forms._structured_group` — row count, read limit, per-column templates.
- `visit_forms.build_save` / `add_new_cell` — the new-row cells and images.
- `fields.form_prompt` — tells the reader to read every filled row.
- `edc._fixture_save` — the sample EDC implements this contract, for development.
- `tests/test_tables.py` — the contract as tests.

---

# Field formats — what eSource assumes from the EDC

eSource checks every value against what its EDC field can hold. A value that
doesn't fit is kept as read but flagged, and its confidence is capped at 40%
so the reviewer checks it: a decimal where a whole number is expected, more
decimal places than allowed, a number with stray characters (`120/80`, `7O`,
`<5`), text longer than the field allows.

We assume the EDC states a number field's precision in its `vAttributes`, in
any one of these forms:

```json
{ "decimals": 1 }          // or "decimal_places" / "precision"
{ "data-type": "integer" } // whole numbers
{ "step": "0.1" }          // one decimal; "1" = whole numbers
{ "format": "##.#" }       // one decimal
```

and a text field's length as `"max"` (already sent today).

**Until it does**, eSource decides by the field's (or its table row's) name:
pulse, heart rate, respiratory rate, systolic and diastolic pressure, SpO₂,
age and serial number are whole numbers; temperature takes one decimal; any
other number takes any precision. This lives in `mapping.expected_decimals`
and `visit_forms._decimals`.
