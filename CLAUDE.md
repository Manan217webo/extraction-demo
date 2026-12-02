# eSource — notes for Claude

Read `docs/KNOWLEDGE-TRANSFER.md` first: what the system does, the codebase map,
the Cronos EDC integration (verified live), pending items and deployment.
`docs/EDC-dynamic-tables.md` has the EDC contract and test results.

## Rules

- Never send `field_id: null` to `SaveVisitCRFData` (the EDC rejects the whole save).
- Keep `EDC_NEW_ROWS` off until a live test creates row 2 without touching row 1.
- Only use the EDC integration API (`/api/EDC/*`, `/api/auth/*`), never the EDC
  web app's internal endpoints.
- The dev EDC is shared: test on ICR/26/005 / 00009 / "All Applicable" only, and
  restore anything you change.
- No credentials in code, logs or docs.
- Theme via `--m-*` tokens in `static/css/minimal.css`; never recolour the logo.

## Commands

- Tests: `.venv/bin/pytest -q` (all must pass). JS: `node --check static/app.js static/js/*.js`.
- Run: `docker compose up -d redis` then `uv run uvicorn app:app --host 127.0.0.1 --port 8000`.
- Machine check: `uv run scripts/doctor.py`.
