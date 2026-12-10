# eSource × Cronos EDC — knowledge transfer

Status as of **2 December 2026**. Written for a developer taking over this
project and for the AI assistant working alongside them. Read this first, then
`README.md` (setup detail), `docs/API.md` (our HTTP API) and
`docs/EDC-dynamic-tables.md` (the EDC contract, with live test results).

---

## 1. What eSource is

eSource reads scanned paper **source documents** (CRF pages filled in by hand
at a clinical site), extracts every value with an AI reader, lets a reviewer
check each value against the scan, and submits the confirmed values to the
**Cronos EDC** (Electronic Data Capture) for the right study, subject and visit.

Everything is GCP-minded: every value is boxed on the original page, every
change carries a reason, every action is in a hash-chained audit trail, and
records lock after submission.

**Users:** clinical research coordinators / reviewers (sign in with their
Cronos account), monitors (read), admins.

**Client context:** Sun Pharma studies (e.g. protocol ICR/26/005), run by
Webo Healthtech (WHPL). The EDC is built by a separate EDC team (Cronos).

---

## 2. The flow end to end

1. **Sources** — an admin points eSource at folders on a file server
   (`sources.json`). Reviewers browse them and pick files: **PDF or images**
   (JPG, PNG, TIFF incl. multi-page, BMP, GIF, WebP, HEIC). Images are turned
   into a PDF on arrival (`intake.py`); the original is kept and audited.
2. **Batch** — selected files become a batch, processed in the background
   (`pipeline.py`, `worker.py`). Duplicate files (by SHA-256) ask before being
   read again, with a reason.
3. **Split** — a file holding several visits is split by the visit printed in
   each page header (`splitter.py`, `splits.py`). "All Applicable" pages are
   a visit of their own (the EDC has a visit by that name).
4. **Header** — protocol, screening number and visit are read from the header
   and matched to the EDC (`GetVisitCRFData`).
5. **Read** — the visit's CRFs (from the EDC's own layout, `visit_forms.py`)
   are read from page images by two AI reads that check each other
   (`fields.py`), then typed and checked (`mapping.py`, `checks.py`).
6. **Review** — the reviewer sees the scan and the form side by side
   (`static/app.js`, `static/js/edc.js`). Uncertain values are flagged; every
   edit needs a reason; drafts autosave.
7. **Submit** — pre-flight against the live EDC, a confirmation (no
   e-signature by default), then `SaveVisitCRFData`. Only changed values are
   sent. The record then locks; changing it needs "Process again" with remarks.

---

## 3. Codebase map

Python 3.12, FastAPI, SQLAlchemy (SQLite locally / PostgreSQL in production),
Redis, plain HTML/CSS/JS frontend (no build step). Run `uv` for everything.

| File | What it does |
|---|---|
| `app.py` | FastAPI app, auth middleware, upload/extraction endpoints, review flow |
| `api.py` | Routes: sources, batches, documents, drafts, preflight/submit, audit, admin |
| `edc.py` | **EDC connector**: `get_visit`, `find_visit`, `save_visit`; fixture mode |
| `cronos_auth.py` | **Cronos sign-in** (`/api/auth/login`, refresh), duty checks, role-matrix id |
| `visit_forms.py` | EDC layout → form definition; **`build_save`** builds the SaveVisitCRFData body; dynamic tables, new rows, vRemarks, Performed By |
| `mapping.py` | Typed values, issues, confidence caps, partial dates, type matching |
| `checks.py` | Clinical sense checks (vitals ranges, BP, age ≤ 100, dates) |
| `fields.py` | AI reader prompts and calls (header, page headers, form), two reads |
| `intake.py` | Images → PDF (deterministic) |
| `splitter.py` / `splits.py` | Visit detection and the split screen |
| `pipeline.py` / `worker.py` | Background batch processing |
| `documents.py` / `esource.py` / `db.py` | The record: documents, versions, drafts, submissions |
| `audit.py` / `edc_audit.py` | Hash-chained audit trail, delivery to the EDC |
| `access.py` / `locks.py` | Study/site scope from Cronos, one-editor record locks |
| `usage_report.py` | Token use and cost report (`GET /api/admin/usage`, `scripts/usage_report.py`) |
| `static/index.html` | The single page; loads CSS in order: styles, brand, shell, review, ui-*, split, **minimal** (theme tokens), **motion** |
| `static/app.js` | The review screen | `static/js/*.js` | shell, router, screens, edc layer |
| `tests/` | 214 tests (`.venv/bin/pytest -q`) |

---

## 4. The Cronos EDC integration

**Server (dev):** `https://cronosedc.dev.cronos.ws` — used for both sign-in
and the EDC API. Set by `EDC_BASE_URL` (and `CRONOS_AUTH_URL` if sign-in is
ever on another host).

**Endpoints we use**

| Endpoint | Use |
|---|---|
| `POST /api/auth/login`, `/api/auth/refresh` | Cronos sign-in. Returns accessToken (15 min), refreshToken, userId, roles, assignments. **No iUserRoleMatrixID.** |
| `GET /api/duty-delegation/effective-rights` | Does this user hold CRF_REVIEW / submit duty for this study today |
| `GET /api/EDC/GetVisitCRFData?protocolNo&screeningNo&visitName` | The visit's CRFs, fields, layout and saved values |
| `POST /api/EDC/SaveVisitCRFData` | Save field values (+ images) |
| `GET /api/EDC/GetVisitCRFImage` | Saved images |

Calls are made **as the signed-in user** with their Cronos bearer token
(`EDC_AS_USER=true`). Errors come back as a 302 redirect to `/api/400.html`
with no detail — the connector reports these as "The EDC rejected the request".

**What a field looks like** (GetVisitCRFData): `field_id`, `field_name`,
`control_type` (text, number, date, select, radio, checkbox, label, table),
`value`, `field_row`, `field_col`, `field_seq`, `table_row_number`,
`nParentSectionDtlID` (cells of a table share it), `vAttributes` (JSON:
options in `data-csv`, `data-add-row`, `maxrows`, `rows`, `columns`…).

**What we send per changed field** (SaveVisitCRFData, structured CRFs):

```json
{ "field_id": 810, "field_name": "Medication", "value": "Crocin",
  "table_row_number": 1, "control_type": "text",
  "vRemarks": "<reason for change>", "iModifyBy": 0 }
```

### Verified live (ICR/26/005, subject 00009, visit "All Applicable")

- Existing fields save correctly by `field_id` (all 14 columns, checkbox incl.).
- Dynamic tables are flagged `"data-add-row": "Y"`; `maxrows` is the row limit.
- An untouched table row is `table_row_number 0`; once saved it becomes 1.
- Date fields store text as sent → partial dates work.
- **New table rows cannot be created through `SaveVisitCRFData`** (10 variants,
  see `docs/EDC-dynamic-tables.md`): every cell lands on row 1, `field_id:
  null` rejects the whole save, `vValue` blanks the value.

### Decisions agreed with the EDC team

| Topic | Decision |
|---|---|
| Partial dates | **Confirmed:** `UN-Jan-1990` (day unknown), `UN-UNK-1990` (day + month unknown) |
| Reason for change | **`vRemarks`, per field** — implemented |
| Performed By | User's `iUserRoleMatrixID`, or **0** for now — we send 0 under `iModifyBy` |
| Dynamic table rows | DB model: column id + `table_row_number` + `nStudyCRFEntryDtlID 0` — implemented, **held back** (see pending) |

---

## 5. Features shipped (on `main` unless noted)

- File size limits (`MIN_UPLOAD_KB`, `MAX_UPLOAD_MB`), images as sources.
- Age ≤ 100 years for DOB/Age; history dates (start/onset/end) may be old.
- Type matching: decimals in whole-number fields, too many decimals, stray
  characters (`120/80`, `7O`, `<5`), too-long text → flagged, confidence ≤ 40%.
- Partial dates accepted and normalised (`UK/Jan/1990` → `UN-Jan-1990`).
- Dynamic tables: every filled row is read and shown, "Add row" button,
  rows beyond the EDC's are held back with a warning (`EDC_NEW_ROWS`).
- "All Applicable" header = the visit.
- No e-signature by default (`REQUIRE_ESIGN=true` restores it); submitter
  still recorded. Records lock after submit.
- Token usage/cost report.
- UI: minimalist redesign, motion, Webo Healthtech brand kit (Poppins, Webo
  Blue #0071E3, reversed logo in dark mode), `/upload` screen removed.
- **On branch `edc-contract` (not merged yet):** `vRemarks` + Performed By on
  every saved field, role-matrix id captured from login if Cronos ever sends
  it, new rows built to the EDC's model, `GET /api/admin/edc/visit` (raw EDC
  answer for a visit — use it to inspect what the EDC sends).

---

## 6. Pending

### Waiting on the EDC team

1. **Dynamic table rows via the JSON API.** `SaveVisitCRFData` must pass
   `table_row_number` (and `nStudyCRFEntryDtlID: 0`) through to
   `@tblStudyCRFEntryDtl`, or send a working example body. Their document
   (`Dynamic_Table_CRF_Data_Entry.docx`) is database-level only.
2. **Performed By:** which API returns `iUserRoleMatrixID`; confirm the JSON key
   (`iModifyBy`?).
3. **Checkbox value:** what a checkbox should hold (we send the label, e.g. "Ongoing").
4. **Updated API docs** (Postman guide) covering rows, vRemarks, Performed By.
5. Nice to have: JSON error messages instead of the bare 400 page.

### Waiting on our side / the client

6. **Confirm vRemarks in the EDC audit trail:** subject 00009 → All Applicable →
   "S. No"; latest reason should read "Restored after an eSource row test".
7. **Cronos duty:** give the test account the CRF_REVIEW duty on ICR/26/005
   (without it eSource correctly refuses to submit).
8. **Meeting item 7:** data stays "Saved" in the EDC after push — SUN to
   confirm with the client.
9. **QA/regulatory sign-off** on dropping the e-signature (else deploy with
   `REQUIRE_ESIGN=true`).
10. **Merge `edc-contract` into `main`** — safe now.

### When the EDC fixes item 1

- Set `EDC_NEW_ROWS=send`, re-run the live test (see §8), submit the
  concomitant-medications page (Crocin, Dolo, Paracetamol, Olmis → rows 1–4).
- When item 2 is answered, Performed By uses the real id automatically if it
  comes in the login reply or token; otherwise wire the API they name into
  `cronos_auth._grant` / `api._performed_by`.

---

## 7. Running and deploying

**Local (development)**

```bash
uv sync                           # installs deps incl. pillow-heif
docker compose up -d redis        # Redis on :6379
cp .env.example .env              # then fill in keys
uv run uvicorn app:app --host 127.0.0.1 --port 8000
# local account (AUTH_MODE=local) — the one used during development; it prompts for a password:
uv run scripts/add_user.py manan --full-name "Manan" --role admin
uv run scripts/doctor.py "ICR/26/005" 00009 "All Applicable"   # checks the machine + the real test visit
.venv/bin/pytest -q               # 214 tests
```

Useful overrides for a single run (don't change `.env`): `AUTH_MODE=local`
(own accounts), `EDC_FIXTURES=` (empty = real EDC), `CRONOS_ENFORCE_DUTIES=false`
(testing only).

**Production** (see `README.md` → "Deploy on a customer server"):
`docker compose up -d --build` runs app (2 workers), worker, PostgreSQL, Redis,
optional Caddy for HTTPS. Railway config is in `railway.toml`.

**Deployment checklist**

- [ ] `APP_ENV=production`, real `EDC_BASE_URL` (client's EDC, not dev)
- [ ] **Remove `EDC_FIXTURES`** (otherwise sample data, and saves go to a file)
- [ ] `AUTH_MODE=cronos`, `CRONOS_CLIENT_CODE`, duty codes, `CRONOS_ENFORCE_DUTIES=true`
- [ ] `OPENAI_API_KEY` (+ models), `POSTGRES_PASSWORD`, `AUDIT_HMAC_KEY` (keep a copy off-server)
- [ ] `REQUIRE_ESIGN` per QA decision
- [ ] `TOKEN_PRICES` for the cost report
- [ ] `MIN_UPLOAD_KB` (default 10) confirmed
- [ ] `EDC_NEW_ROWS` stays **off** until the EDC fix is verified
- [ ] Rebuild the image / `uv sync` (new dependency `pillow-heif`)
- [ ] `scripts/doctor.py "ICR/26/005" 00009 "All Applicable"` (or the client's own visit) passes

**Settings added recently** (all optional): `MIN_UPLOAD_KB`, `REQUIRE_ESIGN`,
`TOKEN_PRICES`, `DYNAMIC_TABLE_MAX_ROWS` (2000), `EDC_NEW_ROWS` (off/send),
`EDC_PERFORMED_BY_FIELD` (iModifyBy).

---

## 8. How to test against the live EDC

1. Run with `EDC_FIXTURES=` and sign in with a Cronos account.
2. Inspect a visit: `GET /api/admin/edc/visit?protocol=ICR/26/005&screening=00009&visit=All Applicable`
   (signed-in reviewer/admin) → `summary` (keys, attributes, tables) + `raw`.
3. Test subject is **ICR/26/005 / 00009 / All Applicable**; its row 1 is
   01 · Crocin · 15-Jan-1990 · Ongoing · 2 · mg · 1 · 1. Put it back if a test
   changes it.
4. The sample page is in `~/Desktop/eSource/ICR-26-005/` (PNG) on the original
   machine; any scan of the same form works.

---

## 9. Notes for an AI assistant working on this repo

- **Never send `field_id: null`** in a save — the EDC rejects the whole save.
- **Keep `EDC_NEW_ROWS` off** until a live test shows row 2 created *and* row 1
  untouched; today a new-row cell overwrites row 1.
- Use only the integration API (`/api/EDC/*`, `/api/auth/*`). The EDC web app
  has internal endpoints (`SaveSubjectMatrixDataEntry`, `InsertIntoProcDS`…) —
  do not use them; they bypass the EDC's own checks and audit.
- Writes to the dev EDC go to a shared system: test only on subject 00009 and
  restore what you change.
- Never put credentials in code, logs or docs. `cronos_auth` logs only the
  *names* of login fields.
- Theme: change colours/type via the `--m-*` tokens in `static/css/minimal.css`;
  brand assets and Poppins are in `static/brand/` and `static/css/brand.css`;
  the logo must not be recoloured (brand rule).
- Run the full test suite after every change; the frontend has no build step —
  check JS with `node --check`.
- Commit messages: one plain sentence summary, details in the body.
