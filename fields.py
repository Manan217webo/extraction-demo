"""Field extraction — turn parsed markdown into typed values a CRF can hold.

A second pass over the parsed document asks an OpenAI model for values against a
fixed vocabulary of field ids: the header block first, then the fields of the
Cronos form the reviewer chose.  Every value comes back with the wording the model
read it from, which `anchors` uses to put a box on the page.

The result shape is deliberately flat — one row per value, carrying its own
section/group/instance address — so a single JSON schema serves any CRF the
connector hands us, however many repeating groups it has.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any, Optional

import httpx

import boxes
import cronos
import mapping

log = logging.getLogger("extraction.fields")

API_BASE = (os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
DEFAULT_MODEL = "gpt-4o"
MAX_DOCUMENT_CHARS = 180_000
# A stalled connection used to cost the whole timeout before anything was
# retried — a reviewer sat on "Matching the document header" for minutes over a
# single dropped socket. Connecting is given a few seconds; reading is bounded
# to what a large form actually needs, and the request is retried on top.
REQUEST_TIMEOUT = float(os.getenv("OPENAI_TIMEOUT_SECONDS") or 90)
# The header is three fields on the first pages. A stalled socket used to sit
# through 90s × three attempts while the UI stayed on "Matching the document
# header". Fail that small call quickly and retry once on a fresh connection.
HEADER_TIMEOUT = float(os.getenv("OPENAI_HEADER_TIMEOUT_SECONDS") or 25)
# Structured output with no cap never finished on this prompt: OpenAI kept the
# socket open until our timeout. The same call with a token cap returns in ~3s.
HEADER_MAX_TOKENS = int(os.getenv("OPENAI_HEADER_MAX_TOKENS") or 800)
CONNECT_TIMEOUT = 10.0
TRANSPORT_RETRIES = 1

# Reasoning models (gpt-5*, o1/o3, terra) reject `temperature`. Remembering a
# 400 here means the next call — and every locate batch — skips the wasted retry.
_NO_TEMPERATURE: set[str] = set()
_NO_TEMPERATURE_MARKERS = ("gpt-5", "gpt-6", "o1", "o3", "o4", "terra", "sol", "luna")


class ExtractionUnavailable(RuntimeError):
    """The field-extraction model is not configured or could not be reached."""


def model_name() -> str:
    return (os.getenv("OPENAI_MODEL") or DEFAULT_MODEL).strip() or DEFAULT_MODEL


def _api_key() -> str:
    return (os.getenv("OPENAI_API_KEY") or "").strip()


def configured() -> bool:
    key = _api_key()
    return bool(key) and not key.lower().startswith("sk-your") and key.lower() not in {
        "changeme", "your_api_key", "your-api-key",
    }


# --------------------------------------------------------------------------- document


def _sanitize_for_model(text: str) -> str:
    """Strip characters that stall OpenAI structured output.

    A plus-minus in visit windows (`Day 57±3`) made gpt-4.1-mini's json_schema
    decoder emit NUL bytes until the socket timed out. Replacing it keeps the
    meaning and lets the call finish.
    """
    return (text or "").replace("\x00", "").replace("±", "+/-")


NO_TEXT = "(no text transcription — read this page from its image)"


def document_for_model(pages: list[dict[str, Any]], markdown: str) -> str:
    """Page-tagged markdown, so the model can tell us which page it read a value on."""
    if pages:
        # The vision reader has no transcription at all; say so rather than
        # hand the model a run of empty pages it might read as blank forms.
        chunks = [
            f"<page number=\"{page.get('page_number') or index + 1}\">\n"
            f"{_sanitize_for_model(page.get('content') or '').strip() or NO_TEXT}\n</page>"
            for index, page in enumerate(pages)
        ]
        document = "\n\n".join(chunks)
    else:
        document = f"<page number=\"1\">\n{_sanitize_for_model(markdown).strip()}\n</page>"

    if len(document) > MAX_DOCUMENT_CHARS:
        document = document[:MAX_DOCUMENT_CHARS] + "\n\n<!-- document truncated -->"
        log.warning("document truncated to %s chars for field extraction", MAX_DOCUMENT_CHARS)
    return document


def was_truncated(document: str) -> bool:
    return document.endswith("<!-- document truncated -->")


# --------------------------------------------------------------------------- schema

VALUE_PROPERTIES = {
    "field_id": {"type": "string", "description": "Exactly one of the listed field ids."},
    "value": {
        "type": ["string", "null"],
        "description": "The value as it should be stored, or null if the form leaves it blank.",
    },
    "evidence": {
        "type": ["string", "null"],
        "description": "What you read, in your own words if the value is a tick or a "
                       "mark rather than text. Null if the field is blank.",
    },
    "locator": {
        "type": ["string", "null"],
        "description": "The printed label or row heading that sits next to this value, "
                       "copied EXACTLY as it is printed on the page — for a table, the "
                       "row heading. This must be text that really appears on the page; "
                       "it is used to find the value's position. Null if there is none.",
    },
    "page": {"type": ["integer", "null"], "description": "Page number the value was read from."},
    "confidence": {
        "type": "number",
        "description": "0 to 1. Below 0.6 for handwriting you are unsure of.",
    },
    "corrected": {
        "type": "boolean",
        "description": "True when the entry on the page was struck through and corrected.",
    },
    "struck_value": {
        "type": ["string", "null"],
        "description": "The value that was struck through, as best you can read it. "
                       "Null when nothing was struck.",
    },
    "box": {
        "type": "object",
        "description": "Where on the page image named in `page` the value sits. "
                       "Only filled in when page images are given.",
        "properties": boxes.PROPERTIES,
        "required": list(boxes.PROPERTIES),
        "additionalProperties": False,
    },
}

HEADER_SCHEMA = {
    "type": "object",
    "properties": {
        "values": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": VALUE_PROPERTIES,
                "required": list(VALUE_PROPERTIES),
                "additionalProperties": False,
            },
        }
    },
    "required": ["values"],
    "additionalProperties": False,
}

FORM_VALUE_PROPERTIES = {
    "section_id": {"type": "string"},
    "group_id": {
        "type": ["string", "null"],
        "description": "The repeating group id, or null for a plain section field.",
    },
    "instance": {
        "type": "integer",
        "description": "1 for plain section fields; the row number within a repeating group.",
    },
    **VALUE_PROPERTIES,
}

def _without_box(schema: dict[str, Any]) -> dict[str, Any]:
    item = schema["properties"]["values"]["items"]
    properties = {k: v for k, v in item["properties"].items() if k != "box"}
    return {**schema, "properties": {"values": {
        **schema["properties"]["values"],
        "items": {**item, "properties": properties, "required": list(properties)},
    }}}


FORM_SCHEMA = {
    "type": "object",
    "properties": {
        "values": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": FORM_VALUE_PROPERTIES,
                "required": list(FORM_VALUE_PROPERTIES),
                "additionalProperties": False,
            },
        }
    },
    "required": ["values"],
    "additionalProperties": False,
}


# --------------------------------------------------------------------------- prompts

RULES = """You are transcribing a completed clinical trial source document into an
electronic case report form. Accuracy matters more than completeness.

Rules:
- Only report a value you can actually see on the page. Never infer, calculate or
  carry a value over from another field. If a field is blank or you cannot read it,
  return null.
- Corrections. A source document is corrected by striking the old entry through
  (a line, an X or a scribble) and writing the new entry beside it — above, below
  or next to it, often with initials and a date. The struck entry is superseded:
  report the new entry as `value`, the struck one as `struck_value`, and set
  `corrected` true. A struck entry with no replacement is a null `value` with
  `corrected` true. A tick box that has been crossed out is NOT ticked; the option
  ticked beside it is the answer. The initials and date of a correction are never
  a field's value. Where a replacement sits between two rows and you cannot tell
  which one it belongs to, give your best reading, put confidence below 0.5 and
  say why in `evidence`. Otherwise `corrected` is false and `struck_value` null.
- Tick boxes reach you as markers, in two notations:
      [x]  or [yes]   the box IS ticked
      [ ]  or [no]    the box is EMPTY
  `[no]` means an empty box. It does NOT mean the answer "No".
  So `[x] Normal [ ] Abnormal` is "Normal", and `[ ] Yes [x] No` is "No", but
  `[ ] CS [ ] NCS` and `[no] ... [no]` are nothing at all — neither option was
  marked, the field was not recorded, and you must return null.
- An empty tick box is never an answer. Never turn "nothing was ticked" into "No",
  "Not done" or any other value. Report only the option that is actually marked.
- `locator` must be text that is genuinely printed on the page, copied character for
  character — normally the row heading or the field label immediately beside the
  value ("Lymph Nodes", "Pulse rate", "Protocol No."). Never put a description or a
  sentence here, and never invent one. It is what places the value on the page.
- `evidence` may describe what you saw when the value is a tick or a handwritten
  mark rather than printed text. When a value comes from a tick box, `evidence`
  MUST contain the marker exactly as it appears in the text, e.g. "[x] Normal" or
  "[ ] CS [ ] NCS", so the tick can be checked.
- Dates: return `dd-mmm-yyyy` (e.g. `30-Aug-2026`). If the source is ambiguous (e.g. 03/04/2025)
  keep the value but drop confidence below 0.6.
- Partial dates: when the page gives only part of a date (UN, UK, UNK, NK, -- or a blank
  for the day or month, or just a month and year), write `UN` for an unknown day and `UNK`
  for an unknown month — e.g. `UN-Jan-1990`, `UN-UNK-1990`. Never invent the missing part.
- Times: return 24-hour `HH:MM`.
- Numbers: digits only, no units. Record the unit only where a unit field exists.
- Where a field lists allowed options, return one of those options exactly.
- Handwriting, character boxes and tick boxes are common. Where a digit is genuinely
  ambiguous, still give your best reading but set confidence below 0.6.
- Return at most one entry per field address. Omit fields entirely rather than
  guessing."""

HEADER_SCHEMA_NO_BOX = _without_box(HEADER_SCHEMA)
FORM_SCHEMA_NO_BOX = _without_box(FORM_SCHEMA)

# Added when the page images travel with the text. The transcription is good at
# printed labels and loses what a strike-through looks like, so the image wins.
IMAGE_RULES = """
Page images:
- Each page of the source document follows as an image, after the text. The text is
  a machine transcription that helps you find labels and rows; it often merges a
  struck entry with its correction, and may mark a crossed-out tick box as ticked.
  Read every handwritten value and every tick from the IMAGE. Where the text and the
  image disagree, the image is right.
- For a tick box read from the image, write in `evidence` what you see in words
  (e.g. "Normal crossed out, Abnormal ticked") instead of quoting the text markers."""

# Asked of the first read only. The second read is there to check the values,
# and leaving the boxes out of it saves a third of its output.
BOX_RULES = """
Boxes:
- For every value, say where it sits on the image of the page named in `page`,
  as two rectangles in `box`:
    x0,y0,x1,y1      the value itself — the handwritten digits, the ticked option
                     or the characters in the comb boxes, plus any unit printed
                     right after them ("beats/min", "(mmHg)"). For a correction,
                     the replacement you reported, not the struck entry.
    lx0,ly0,lx1,ly1  the printed label the value answers to: the row heading in a
                     table ("Pulse rate"), or the printed question before it.
                     label_found false and the four numbers 0 when there is none.
- Coordinates are integers on a 0 to 1000 grid over that page image, left to right
  and top to bottom: 0,0 is the top-left corner, 1000,1000 the bottom-right. x1 > x0
  and y1 > y0. Keep each rectangle tight to its own text.
- found false, with every number 0, when the value is blank or you cannot point to
  it. A rectangle in the wrong row puts a value against the wrong parameter, so a
  false is better than a guess."""

# Data URLs the browser renders with pdf.js. Anything else is not a page image.
_PAGE_IMAGE = re.compile(r"^data:image/(?:jpeg|png|webp);base64,[A-Za-z0-9+/=]+$")
MAX_PAGE_IMAGES = int(os.getenv("MAX_PAGE_IMAGES") or 12)


def page_images(pages: Optional[dict[str, str]], cap: bool = True) -> list[tuple[int, str]]:
    """The page images worth sending, in page order.

    `cap=False` returns every page: the form read routes pages to CRFs and reads
    in chunks itself, so a long visit loses no pages."""
    out: list[tuple[int, str]] = []
    for number, url in (pages or {}).items():
        try:
            page = int(number)
        except (TypeError, ValueError):
            continue
        if page > 0 and isinstance(url, str) and _PAGE_IMAGE.match(url):
            out.append((page, url))
    out.sort()
    if not cap:
        return out
    if len(out) > MAX_PAGE_IMAGES:
        log.warning("sending %s of %s page images", MAX_PAGE_IMAGES, len(out))
    return out[:MAX_PAGE_IMAGES]


def _with_images(text: str, images: list[tuple[int, str]], detail: str = "high") -> Any:
    if not images:
        return text
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for page, url in images:
        parts.append({"type": "text", "text": f"Page {page}:"})
        parts.append({"type": "image_url", "image_url": {"url": url, "detail": detail}})
    return parts


def _system(images: Optional[list[tuple[int, str]]], with_boxes: bool) -> str:
    if not images:
        return RULES
    return RULES + IMAGE_RULES + (BOX_RULES if with_boxes else "")


def header_prompt(document: str,
                  images: Optional[list[tuple[int, str]]] = None,
                  with_boxes: bool = True) -> list[dict[str, Any]]:
    lines = []
    for group in cronos.HEADER_GROUPS:
        lines.append(f"\n{group['name']}:")
        for field in group["fields"]:
            bits = [f"  - {field['field_id']}: {field['label']} ({field['type']}"]
            if field.get("unit"):
                bits.append(f", unit {field['unit']}")
            if field.get("options"):
                bits.append(f", one of: {', '.join(field['options'])}")
            bits.append(")")
            if field.get("description"):
                bits.append(f" — {field['description']}")
            lines.append("".join(bits))
    return [
        {"role": "system", "content": _system(images, with_boxes)},
        {
            "role": "user",
            "content": _with_images(
                "Read the header block of this source document and return the "
                "identifying fields below.\n"
                f"{chr(10).join(lines)}\n\n"
                "Document:\n\n" + document,
                images or [],
            ),
        },
    ]


def form_prompt(document: str, form: dict[str, Any], header: dict[str, Any],
                images: Optional[list[tuple[int, str]]] = None,
                with_boxes: bool = True) -> list[dict[str, Any]]:
    lines = [f"Form: {form.get('form_name')} ({form.get('form_id')}, "
             f"version {form.get('form_version')})",
             f"Description: {form.get('form_description') or '—'}", ""]

    def describe(field: dict[str, Any]) -> str:
        bits = [f"      - {field['field_id']}: {field['label']} [{field['type']}"]
        if field.get("unit"):
            bits.append(f", unit {field['unit']}")
        if field.get("options"):
            bits.append(f", one of: {' | '.join(field['options'])}")
        if field.get("min") is not None and field.get("max") is not None:
            bits.append(f", expected {field['min']}–{field['max']}")
        if field.get("derived"):
            bits.append(", only if printed on the page — never calculate it")
        bits.append("]")
        return "".join(bits)

    for section in form.get("sections") or []:
        lines.append(f"  Section {section['section_id']} — {section['name']}")
        if section.get("description"):
            lines.append(f"    {section['description']}")
        if section.get("fields"):
            lines.append(f"    Fields (group_id null, instance 1):")
            lines.extend(describe(f) for f in section["fields"])
        group = section.get("group")
        if group:
            if group.get("positional_rows") and group.get("dynamic"):
                # The EDC grows this table to fit: every row written on the
                # page is wanted, not just the rows the EDC has so far.
                counting = (
                    f"one instance per {group['row_label'].lower()} row filled in on "
                    f"the page, numbered by its position in that table — row 1 is "
                    f"instance 1, row 2 is instance 2, and so on. Read EVERY filled "
                    f"row, however many there are (up to {group.get('read_rows') or group['max_instances']}); the "
                    f"same column repeats on each row with that row's own value. If a "
                    f"row is blank, leave that instance out; never renumber the rows "
                    f"that follow it. A row with entries struck through and "
                    f"nothing written in their place is NOT blank: report each struck "
                    f"cell, the row's serial number included, with `value` null, `corrected` true and the struck text in "
                    f"`struck_value`. Judge every cell on its own: an entry is struck only "
                    f"if a line passes through its own writing. A line through the next "
                    f"cell, or one that stops at the cell's edge or box, does not strike "
                    f"it — then report its value as usual with `corrected` false. Check "
                    f"small entries in boxes, such as \"[1]\", especially: one unstruck "
                    f"entry means the row is not crossed out. Dashes written as the entry (\"-----\") are not "
                    f"a strike-through: never mark them `corrected`"
                )
            elif group.get("positional_rows"):
                # The EDC stores these rows by position and gives them no labels,
                # so an instance number is the printed row, not a running count.
                # Skipping a row must leave a hole rather than shift the rest up.
                counting = (
                    f"one instance per {group['row_label'].lower()} row printed on "
                    f"the page, numbered by its position in that table — row 1 is "
                    f"instance 1, row 2 is instance 2, and so on for all "
                    f"{group['max_instances']} rows. If a row is blank, leave that "
                    f"instance out entirely; never renumber the rows that follow it"
                )
            else:
                counting = (
                    f"one instance per {group['row_label'].lower()} actually "
                    f"recorded, numbered from 1, up to {group['max_instances']}"
                )
            lines.append(
                f"    Repeating group {group['label']} — {counting}. "
                f"Address every field below as "
                f"section_id \"{section['section_id']}\", group_id "
                f"\"{group['group_id']}\", instance 1, 2, 3 … "
                f"(section_id stays \"{section['section_id']}\" — it is never "
                f"\"{group['group_id']}\")."
            )
            lines.extend(describe(f) for f in group["fields"])
        lines.append("")

    context = ", ".join(
        f"{cronos.header_field(k)['label'] if cronos.header_field(k) else k}: {v}"
        for k, v in (header or {}).items() if v
    )

    return [
        {"role": "system", "content": _system(images, with_boxes)},
        {
            "role": "user",
            "content": _with_images(
                "Transcribe this source document into the CRF below. Use the exact "
                "section_id, group_id and field_id given. For a repeating group, create one "
                "instance per row of data present on the page — do not pad out empty rows.\n\n"
                "Each section below is a titled block on the page, and the sheet stacks "
                "many of them. Read a section's fields ONLY from inside its own block. "
                "Several blocks ask the same question — more than one carries a date of "
                "assessment — so a value taken from the wrong block is wrong even when it "
                "happens to read the same. If a section's block does not answer a field, "
                "leave it out rather than borrowing from a neighbouring block.\n\n"
                + "\n".join(lines)
                + (f"\nConfirmed header context: {context}\n" if context else "")
                + "\nDocument:\n\n" + document,
                images or [],
            ),
        },
    ]


# --------------------------------------------------------------------------- transport


async def _post(payload: dict[str, Any], timeout: Optional[float] = None) -> dict[str, Any]:
    """One request, retried across transport failures only.

    A dropped socket, a stalled read or a refused connect is retried straight
    away with a short pause; an HTTP status is never retried here, because the
    caller decides what a 400 means. Retrying blindly on status would double
    the cost of every rejected request.
    """
    limit = REQUEST_TIMEOUT if timeout is None else timeout
    timeout_cfg = httpx.Timeout(limit, connect=CONNECT_TIMEOUT, write=15.0, pool=10.0)
    return_value: Optional[httpx.Response] = None
    for attempt in range(TRANSPORT_RETRIES + 1):
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(
                timeout=timeout_cfg,
                http2=False,
                limits=httpx.Limits(max_keepalive_connections=0),
            ) as http:
                return_value = await http.post(
                    f"{API_BASE}/chat/completions",
                    headers={"Authorization": f"Bearer {_api_key()}",
                             "Content-Type": "application/json",
                             "Connection": "close"},
                    json=payload,
                )
            break
        except httpx.TransportError as exc:
            elapsed = time.monotonic() - started
            if attempt >= TRANSPORT_RETRIES:
                log.warning("field extraction transport failure (%s) after %.1fs",
                            type(exc).__name__, elapsed)
                raise
            log.warning("field extraction transport failure (%s) after %.1fs, retrying",
                        type(exc).__name__, elapsed)
            await asyncio.sleep(1.5 * (attempt + 1))
    if return_value is None:
        raise RuntimeError("field extraction request was not sent")
    if return_value.status_code >= 400:
        raise httpx.HTTPStatusError(
            return_value.text, request=return_value.request, response=return_value
        )
    return return_value.json()


def _unsupported(detail: str, *needles: str) -> bool:
    lowered = detail.lower()
    return any(needle in lowered for needle in needles)


async def complete(messages: list[Any], schema: dict[str, Any], schema_name: str,
                   model: Optional[str] = None,
                   timeout: Optional[float] = None,
                   max_tokens: Optional[int] = None) -> dict[str, Any]:
    """A structured completion against any model on the configured account."""
    return await _complete(messages, schema, schema_name, model=model,
                           timeout=timeout, max_tokens=max_tokens)


def _uses_temperature(model: str) -> bool:
    if model in _NO_TEMPERATURE:
        return False
    lowered = model.lower()
    return not any(marker in lowered for marker in _NO_TEMPERATURE_MARKERS)


def _prompt_chars(messages: list[Any]) -> int:
    total = 0
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    total += len(part["text"])
    return total


def _json_object_payload(payload: dict[str, Any], messages: list[Any],
                         schema: dict[str, Any]) -> None:
    payload["response_format"] = {"type": "json_object"}
    payload["messages"] = messages + [{
        "role": "system",
        "content": "Reply with JSON matching this schema exactly:\n" + json.dumps(schema),
    }]


async def _complete(messages: list[Any], schema: dict[str, Any],
                    schema_name: str, model: Optional[str] = None,
                    timeout: Optional[float] = None,
                    max_tokens: Optional[int] = None) -> dict[str, Any]:
    """One completion, degrading gracefully across model families."""
    if not configured():
        raise ExtractionUnavailable(
            "Field extraction isn't configured yet. Please contact your administrator."
        )

    chosen = model or model_name()
    payload: dict[str, Any] = {
        "model": chosen,
        "messages": messages,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": schema_name, "strict": True, "schema": schema},
        },
    }
    if _uses_temperature(chosen):
        payload["temperature"] = 0
    if max_tokens:
        payload["max_tokens"] = max_tokens

    for attempt in range(4):
        try:
            log.info("calling %s on %s (%s chars, attempt %s, timeout=%ss)",
                     schema_name, chosen, _prompt_chars(payload["messages"]),
                     attempt + 1, int(REQUEST_TIMEOUT if timeout is None else timeout))
            data = await _post(payload, timeout=timeout)
            break
        except httpx.TimeoutException as exc:
            log.warning("field extraction timed out on %s/%s", schema_name, chosen)
            fmt = (payload.get("response_format") or {}).get("type")
            if fmt == "json_schema":
                log.warning("retrying %s without strict json_schema", schema_name)
                _json_object_payload(payload, messages, schema)
                continue
            log.error("field extraction transport error (%s): %s",
                      type(exc).__name__, exc or "connection dropped")
            raise ExtractionUnavailable(
                "We couldn't reach the field-extraction service. Please try again."
            ) from exc
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text or ""
            # Reasoning models reject `temperature`; older models reject json_schema.
            if exc.response.status_code == 400 and "temperature" in payload \
                    and _unsupported(detail, "temperature"):
                payload.pop("temperature")
                _NO_TEMPERATURE.add(chosen)
                continue
            if exc.response.status_code == 400 and "max_tokens" in payload \
                    and _unsupported(detail, "max_tokens"):
                payload["max_completion_tokens"] = payload.pop("max_tokens")
                continue
            if exc.response.status_code == 400 and _unsupported(
                detail, "response_format", "json_schema"
            ):
                _json_object_payload(payload, messages, schema)
                continue
            log.error("field extraction rejected (%s): %s", exc.response.status_code, detail[:400])
            if exc.response.status_code in (401, 403):
                raise ExtractionUnavailable(
                    "The field-extraction service rejected our credentials. "
                    "Please contact your administrator."
                ) from exc
            if exc.response.status_code == 429 and _unsupported(
                detail, "insufficient_quota", "credit_balance_exhausted"
            ):
                raise ExtractionUnavailable(
                    "The field-extraction account has run out of credits. "
                    "Please contact your administrator."
                ) from exc
            if exc.response.status_code == 429:
                raise ExtractionUnavailable(
                    "The field-extraction service is busy. Please try again in a moment."
                ) from exc
            raise ExtractionUnavailable("We couldn't read the fields from this document.") from exc
        except httpx.HTTPError as exc:
            # str(exc) is empty for a plain dropped connection; the class name is
            # the only thing that says what happened.
            log.error("field extraction transport error (%s): %s",
                      type(exc).__name__, exc or "connection dropped")
            raise ExtractionUnavailable(
                "We couldn't reach the field-extraction service. Please try again."
            ) from exc
    else:
        raise ExtractionUnavailable("We couldn't read the fields from this document.")

    try:
        choice = data["choices"][0]
        content = choice["message"]["content"] or "{}"
    except (KeyError, IndexError) as exc:
        raise ExtractionUnavailable("We couldn't read the fields from this document.") from exc

    if choice.get("finish_reason") == "length":
        # The JSON is cut mid-object, so nothing can be salvaged from it. Say why,
        # because the fix is a different model rather than a retry.
        log.error("field extraction hit the model output limit (%s)", model_name())
        raise ExtractionUnavailable(
            "This document has more fields than the current reading model can return "
            f"in one go ({model_name()}). Try a model with a larger output limit, or "
            "split the document into fewer pages."
        )

    usage = data.get("usage") or {}
    parsed = _loads(content)
    parsed["_usage"] = {
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "model": data.get("model") or model_name(),
    }
    return parsed


def _loads(content: str) -> dict[str, Any]:
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        pass
    fenced = re.search(r"\{.*\}", content, re.S)  # a stray code fence or preamble
    if fenced:
        try:
            return json.loads(fenced.group(0))
        except json.JSONDecodeError:
            pass
    log.error("field extraction returned unparseable content: %s", content[:300])
    raise ExtractionUnavailable("We couldn't read the fields from this document.")


# --------------------------------------------------------------------------- passes


def _clean(row: dict[str, Any]) -> Optional[dict[str, Any]]:
    field_id = (row.get("field_id") or "").strip()
    if not field_id:
        return None
    value = row.get("value")
    if isinstance(value, str):
        value = value.strip()
        if value.lower() in {"", "null", "none", "n/a", "na", "not recorded", "-", "—"}:
            value = None
    elif value is not None:
        value = str(value)
    evidence = (row.get("evidence") or "").strip() or None
    locator = (row.get("locator") or "").strip() or None
    try:
        confidence = float(row.get("confidence"))
    except (TypeError, ValueError):
        confidence = 0.5
    page = row.get("page")
    struck = row.get("struck_value")
    struck = str(struck).strip() or None if struck is not None else None
    return {
        "field_id": field_id,
        "value": value,
        "evidence": evidence,
        "locator": locator,
        "page": int(page) if isinstance(page, (int, float)) and page else None,
        "confidence": max(0.0, min(1.0, confidence)),
        "corrected": bool(row.get("corrected")) or struck is not None,
        "struck_value": struck,
        "rect": boxes.rect(row.get("box"), field_id) if value is not None else None,
    }


def _header_tokens(model: str) -> int:
    """A reasoning model spends part of its budget thinking; the small cap that
    keeps a chat model from stalling would cut it off mid-answer."""
    return HEADER_MAX_TOKENS if _uses_temperature(model) else HEADER_MAX_TOKENS * 5


async def extract_header(document: str,
                         pages: Optional[dict[str, str]] = None) -> dict[str, Any]:
    images = page_images(pages)
    # An image prompt takes longer to start answering than a page of text.
    timeout = max(HEADER_TIMEOUT, 60.0) if images else HEADER_TIMEOUT
    primary, second_model = read_models(bool(images))
    reads = [_complete(header_prompt(document, images), HEADER_SCHEMA, "crf_header",
                       model=primary, timeout=timeout, max_tokens=_header_tokens(primary))]
    if second_model:
        reads.append(_complete(header_prompt(document, images, with_boxes=False),
                               HEADER_SCHEMA_NO_BOX, "crf_header",
                               model=second_model, timeout=timeout,
                               max_tokens=_header_tokens(second_model)))
    gathered = await asyncio.gather(*reads, return_exceptions=True)
    if isinstance(gathered[0], BaseException):
        raise gathered[0]

    allowed = set(cronos.HEADER_FIELD_IDS)

    def rows_of(result: dict[str, Any]) -> list[dict[str, Any]]:
        rows: dict[str, dict[str, Any]] = {}
        for raw in result.get("values") or []:
            row = _clean(raw)
            if row and row["field_id"] in allowed and row["field_id"] not in rows:
                rows[row["field_id"]] = row
        return list(rows.values())

    second = None
    usages = [gathered[0]]
    if second_model:
        if isinstance(gathered[1], BaseException):
            log.warning("second header read on %s failed: %s", second_model, gathered[1])
        else:
            second = rows_of(gathered[1])
            usages.append(gathered[1])
    return {"values": reconcile(rows_of(gathered[0]), second, prefer_second=False),
            "usage": _merge_usage(usages)}


# --------------------------------------------------------------------------- page headers

STRIP_BOX = {
    "type": "object",
    "properties": {"found": {"type": "boolean"}, "x0": {"type": "integer"},
                   "y0": {"type": "integer"}, "x1": {"type": "integer"},
                   "y1": {"type": "integer"}},
    "required": ["found", "x0", "y0", "x1", "y1"],
    "additionalProperties": False,
}

PAGE_HEADERS_SCHEMA = {
    "type": "object",
    "properties": {
        "pages": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "page": {"type": "integer", "description": "The page number given above the image."},
                    "has_header": {"type": "boolean"},
                    "protocol_no": {"type": ["string", "null"]},
                    "screening_no": {"type": ["string", "null"]},
                    "visit": {"type": ["string", "null"]},
                    "visit_date": {"type": ["string", "null"]},
                    "confidence": {"type": "number"},
                    "protocol_box": STRIP_BOX,
                    "screening_box": STRIP_BOX,
                    "visit_box": STRIP_BOX,
                },
                "required": ["page", "has_header", "protocol_no", "screening_no", "visit",
                             "visit_date", "confidence", "protocol_box", "screening_box",
                             "visit_box"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["pages"],
    "additionalProperties": False,
}

PAGE_HEADERS_RULES = """Each image is the top strip of one page of a clinical trial source
document (a case report form). Most pages print the same header block: protocol number,
screening (subject) number, patient initials, the visit and a visit date.

For every image, return one entry with the page number written above it:
- has_header: true when the strip shows that header block; false for a cover page,
  instructions, a table continuing from the page before, or an empty strip.
- protocol_no: exactly as printed, slashes and dashes included. Null if not shown.
- screening_no: the digits written in the screening number boxes, digits only. Null when
  the boxes are empty or you cannot read every digit.
- visit: the visit text exactly as printed in the header, starting with the word Visit
  and its number when there is one, followed by any title on the same line — for example
  "Visit 3 Treatment Visit: Day 29±3 (Week 4)" or "Unscheduled Visit". If the header says
  the page applies to all visits (e.g. "All Applicable"), return that text. Null if the
  strip shows no visit.
- visit_date: the visit date as written, or null.
- confidence: 0 to 1, how sure you are of the handwritten screening number and visit.
- *_box: where that value sits in this strip, corners on a 0..1000 grid (0,0 top-left).
  found false with zeros when it is not there.
Read every image on its own. Never copy a value from another image: if a page's value is
unreadable, return null for it even when the other pages show it."""


def split_model() -> str:
    """The model that reads header strips: the smaller of the two read models,
    unless OPENAI_SPLIT_MODEL names one. Printed headers don't need the big one."""
    explicit = (os.getenv("OPENAI_SPLIT_MODEL") or "").strip()
    if explicit:
        return explicit
    candidates = [m for m in (model_name(), second_read_model()) if m]
    return min(candidates, key=model_rank) if candidates else model_name()


STRIP_DETAIL = (os.getenv("SPLIT_IMAGE_DETAIL") or "high").strip().lower()
STRIP_RETRIES = 4


def _strip_rect(box: Optional[dict[str, Any]], band: float) -> Optional[dict[str, float]]:
    """A box on the strip as a box on the whole page."""
    if not box or not box.get("found"):
        return None
    found = boxes.sane_grid({**box, "y0": box.get("y0", 0) * band, "y1": box.get("y1", 0) * band})
    return found


async def extract_page_headers(batch: list[tuple[int, str]],
                               band: float = 0.24) -> dict[int, dict[str, Any]]:
    """The header of each page from its strip: one call for the whole batch."""
    parts: list[dict[str, Any]] = [{"type": "text", "text": (
        f"{len(batch)} header strip(s) follow. Return one entry per page.")}]
    for page, url in batch:
        parts.append({"type": "text", "text": f"Page {page}:"})
        parts.append({"type": "image_url", "image_url": {"url": url, "detail": STRIP_DETAIL}})
    messages = [{"role": "system", "content": PAGE_HEADERS_RULES},
                {"role": "user", "content": parts}]
    model = split_model()
    for attempt in range(STRIP_RETRIES):
        try:
            result = await _complete(messages, PAGE_HEADERS_SCHEMA, "page_headers", model=model,
                                     timeout=max(HEADER_TIMEOUT, 60.0),
                                     max_tokens=250 * len(batch) + 200)
            break
        except ExtractionUnavailable as exc:
            # A burst of strips can trip a rate limit; that passes in seconds.
            if "busy" not in str(exc) or attempt == STRIP_RETRIES - 1:
                raise
            await asyncio.sleep(2 * 2 ** attempt)
    wanted = {page for page, _ in batch}
    out: dict[int, dict[str, Any]] = {}
    for row in result.get("pages") or []:
        try:
            page = int(row.get("page"))
        except (TypeError, ValueError):
            continue
        if page not in wanted or page in out:
            continue
        try:
            confidence = max(0.0, min(1.0, float(row.get("confidence"))))
        except (TypeError, ValueError):
            confidence = 0.5
        rects = {name: rect for name, rect in (
            ("protocol_no", _strip_rect(row.get("protocol_box"), band)),
            ("screening_no", _strip_rect(row.get("screening_box"), band)),
            ("visit_label", _strip_rect(row.get("visit_box"), band))) if rect}
        out[page] = {"has_header": bool(row.get("has_header")),
                     "protocol_no": row.get("protocol_no"),
                     "screening_no": row.get("screening_no"),
                     "visit": row.get("visit"), "visit_date": row.get("visit_date"),
                     "confidence": confidence, "rects": rects}
    usage = result.get("_usage") or {}
    out[-1] = {"usage": {**usage, "model": usage.get("model") or model}}
    return out


def _merge_usage(parts: list[dict[str, Any]]) -> dict[str, Any]:
    prompt = completion = 0
    models: list[str] = []
    by_model: dict[str, dict[str, int]] = {}
    for part in parts:
        usage = part.get("_usage") or {}
        # A part can itself be a merge (one per section) that already split by model.
        nested = usage.get("by_model")
        entries = ([{"model": name, **counts} for name, counts in nested.items()]
                   if nested else [usage])
        for inner in entries:
            name = inner.get("model") or model_name()
            tally = by_model.setdefault(name, {"prompt_tokens": 0, "completion_tokens": 0})
            tally["prompt_tokens"] += inner.get("prompt_tokens") or 0
            tally["completion_tokens"] += inner.get("completion_tokens") or 0
        prompt += usage.get("prompt_tokens") or 0
        completion += usage.get("completion_tokens") or 0
        if usage.get("model"):
            models.append(usage["model"])
    return {
        "prompt_tokens": prompt or None,
        "completion_tokens": completion or None,
        "model": models[0] if models else model_name(),
        "by_model": by_model,
    }


def _chunks(images: list[tuple[int, str]]) -> list[list[tuple[int, str]]]:
    """Pages in model-sized groups. An empty list is one call with no images."""
    if not images:
        return [[]]
    size = max(1, MAX_PAGE_IMAGES)
    return [images[i:i + size] for i in range(0, len(images), size)]


def _merge_chunks(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per field across the chunks of a long CRF: a value beats a blank,
    and of two values the surer read stands."""
    best: dict[tuple, dict[str, Any]] = {}
    order: list[tuple] = []
    for result in results:
        for row in result.get("values") or []:
            key = (row.get("section_id"), row.get("group_id"), row.get("instance", 1),
                   row.get("field_id"))
            if key not in best:
                best[key] = row
                order.append(key)
                continue
            held = best[key]
            if held.get("value") in (None, "") and row.get("value") not in (None, ""):
                best[key] = row
            elif row.get("value") not in (None, "") and \
                    float(row.get("confidence") or 0) > float(held.get("confidence") or 0):
                best[key] = row
    return [best[k] for k in order]


async def _extract_sections(document: str, form: dict[str, Any],
                            header: dict[str, Any],
                            images: Optional[list[tuple[int, str]]] = None,
                            model: Optional[str] = None,
                            with_boxes: bool = True,
                            routes: Optional[dict[str, list[int]]] = None) -> dict[str, Any]:
    """One completion per CRF, in parallel — wall clock is the slowest section.

    A visit with two CRFs was a single 70s call. Splitting keeps each prompt to
    one block (which is how the page is printed) so two ~20s calls overlap.

    `routes` gives each CRF only the pages it is printed on; without it every
    CRF sees every page. A CRF spread over more pages than one call takes is
    read in chunks and the chunks merged, so no page is ever dropped.
    """
    sections = form.get("sections") or []
    schema = FORM_SCHEMA if with_boxes else FORM_SCHEMA_NO_BOX
    images = images or []
    by_page = dict(images)

    def pages_for(section: Optional[dict[str, Any]]) -> list[tuple[int, str]]:
        if section is None or not routes or section["section_id"] not in routes:
            return images
        wanted = [(p, by_page[p]) for p in routes[section["section_id"]] if p in by_page]
        return wanted or images

    async def one(section: Optional[dict[str, Any]]) -> dict[str, Any]:
        started = time.monotonic()
        mini = form if section is None else {**form, "sections": [section]}
        mine = pages_for(section)
        parts = await asyncio.gather(*[
            _complete(form_prompt(document, mini, header, chunk, with_boxes),
                      schema, "crf_form", model=model)
            for chunk in _chunks(mine)])
        result = (parts[0] if len(parts) == 1 else
                  {"values": _merge_chunks(list(parts)), "_usage": _merge_usage(list(parts))})
        if section is not None:
            log.info("section %s (%s) read in %.1fs from %s page(s) (%s value(s))",
                     section.get("section_id"), section.get("name"),
                     time.monotonic() - started, len(mine), len(result.get("values") or []))
        return result

    if len(sections) <= 1:
        return await one(sections[0] if sections else None)

    gathered = await asyncio.gather(
        *[one(section) for section in sections], return_exceptions=True
    )
    merged: list[dict[str, Any]] = []
    usages: list[dict[str, Any]] = []
    failed = 0
    for section, item in zip(sections, gathered):
        if isinstance(item, BaseException):
            failed += 1
            log.warning("section %s (%s) failed: %s",
                        section.get("section_id"), section.get("name"), item)
            continue
        merged.extend(item.get("values") or [])
        usages.append(item)
    if not merged and failed:
        raise ExtractionUnavailable("We couldn't read the fields from this document.")
    return {"values": merged, "_usage": _merge_usage(usages)}


FORM_TITLES_SCHEMA = {
    "type": "object",
    "properties": {
        "forms": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string",
                              "description": "The form's printed title, as written."},
                    "page": {"type": "integer",
                             "description": "The page the form starts on, from 1."},
                },
                "required": ["title", "page"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["forms"],
    "additionalProperties": False,
}

FORM_TITLES_RULES = """You list the case report forms (CRFs) printed in a clinical trial
source document. A form is a titled block that collects data, such as "Vital Signs",
"Demographics", "Haematology" or "Physical Examination".
- Return each form once, with its printed title exactly as written and the page it
  starts on.
- Do not list the document header (protocol, subject, visit), page headers or footers,
  sub-headings or table headings inside a form, instructions, or signature blocks.
- If you are unsure whether a heading is a form of its own, leave it out."""


ROUTE_DETAIL = (os.getenv("ROUTE_IMAGE_DETAIL") or "low").strip().lower()
# Visits this short are read whole: a page map would cost about what it saves.
ROUTE_MIN_PAGES = max(1, int(os.getenv("ROUTE_MIN_PAGES") or 3))


async def extract_form_titles(document: str,
                              images: Optional[list[tuple[int, str]]] = None,
                              model: Optional[str] = None,
                              detail: str = "high",
                              spent: Optional[list] = None) -> list[dict[str, Any]]:
    """The forms printed in the document, by title and first page."""
    messages = [
        {"role": "system", "content": FORM_TITLES_RULES},
        {"role": "user", "content": _with_images(
            "List the forms in this source document.\n\nDocument:\n\n" + document,
            images or [], detail)},
    ]
    result = await _complete(messages, FORM_TITLES_SCHEMA, "crf_titles", model=model,
                             max_tokens=1200 + 60 * len(images or []))
    if spent is not None:
        spent.append(result)
    out, seen = [], set()
    for item in result.get("forms") or []:
        title = " ".join(str((item or {}).get("title") or "").split())[:120]
        if not title or title.casefold() in seen:
            continue
        seen.add(title.casefold())
        try:
            page = max(1, int((item or {}).get("page") or 1))
        except (TypeError, ValueError):
            page = 1
        out.append({"title": title, "page": page})
    return out


def second_read_model() -> Optional[str]:
    """The model for the independent second read, or None when it is turned off.

    A second read is what makes a confidence worth trusting: a model's own score
    is poorly calibrated, but two reads that disagree are a fact. A different
    model makes the reads more independent; the same model still catches
    unstable readings of a hard digit.
    """
    configured_model = (os.getenv("OPENAI_SECOND_READ_MODEL") or "").strip()
    if configured_model.lower() in {"off", "none", "0", "false"}:
        return None
    return configured_model or model_name()


# Size words in a model name, smallest first. A name with none of them is the
# family's standard size. Only used to choose a winner when two reads conflict.
_SIZE_RANK = (("nano", 0), ("tiny", 0), ("mini", 1), ("small", 1), ("lite", 1),
              ("flash", 1), ("haiku", 1), ("large", 3), ("pro", 3), ("max", 3),
              ("ultra", 3), ("opus", 3))


def model_rank(model: Optional[str]) -> int:
    name = (model or "").lower()
    ranks = [rank for word, rank in _SIZE_RANK if re.search(rf"(^|[-_.\s]){word}($|[-_.\s\d])", name)]
    return min(ranks) if ranks else 2


def preferred_read() -> str:
    """Which read's value stands when the two reads disagree: "first" or "second".

    The bigger model wins. OPENAI_PREFERRED_READ=first|second says which one that
    is outright; otherwise the size words in the model names decide, and a tie
    goes to the first read (OPENAI_MODEL), the one the deployment chose as primary.
    """
    explicit = (os.getenv("OPENAI_PREFERRED_READ") or "").strip().lower()
    if explicit in {"first", "second"}:
        return explicit
    second = second_read_model()
    if second and model_rank(second) > model_rank(model_name()):
        return "second"
    return "first"


def read_models(with_images: bool = True) -> tuple[str, Optional[str]]:
    """(primary, secondary) for a read. The primary is the bigger model.

    The primary read is the one that also places boxes and whose value stands
    when the two disagree; making it the bigger model means the value shown and
    the box drawn come from the same, stronger read. The other read checks it.
    """
    first, second = model_name(), (second_read_model() if with_images else None)
    if second and second != first and preferred_read() == "second":
        return second, first
    return first, second


# Two reads that disagree, or a value the page shows was corrected, are where a
# reviewer has to look — the score says so even if the model was sure.
DISAGREE_CONFIDENCE = 0.4
CORRECTED_CONFIDENCE = 0.75
# A value only one read could see is shown, because a blank hides it from the
# reviewer entirely, but scored below a plain disagreement.
ONE_READ_CONFIDENCE = 0.3
_COMPARABLE = re.compile(r"[^0-9a-z.]+")


def _same_value(a: Optional[str], b: Optional[str]) -> bool:
    if a is None or b is None:
        return a is None and b is None
    left, right = _COMPARABLE.sub("", a.lower()), _COMPARABLE.sub("", b.lower())
    if left == right:
        return True
    # The same date written two ways ("16 Feb 2026", "16/02/2026") is agreement.
    first, second = mapping.parse_date(a), mapping.parse_date(b)
    if first and second:
        return first == second
    try:
        return float(left) == float(right)
    except ValueError:
        return False


def _address_key(row: dict[str, Any]) -> tuple:
    # Header rows carry only a field id.
    return (row.get("section_id"), row.get("group_id"), row.get("instance", 1),
            row["field_id"])


def reconcile(first: list[dict[str, Any]],
              second: Optional[list[dict[str, Any]]],
              prefer_second: Optional[bool] = None) -> list[dict[str, Any]]:
    """One row per field, scored by whether two independent reads agree.

    Where both reads saw a value and the values conflict, the bigger model's
    value is kept (see `preferred_read`) and the other is carried as
    `second_value` — "the other read's value", whichever read that was.
    """
    if prefer_second is None:
        prefer_second = preferred_read() == "second"
    if second is None:
        for row in first:
            if row["corrected"]:
                row["confidence"] = min(row["confidence"], CORRECTED_CONFIDENCE)
        return first

    others = {_address_key(row): row for row in second}
    out: list[dict[str, Any]] = []
    for row in first:
        other = others.pop(_address_key(row), None)
        other_value = other["value"] if other else None
        row["reads"] = 2
        if row["value"] is None and other_value is None \
                and row["corrected"] != bool(other and other["corrected"]):
            # Only one read saw a strike-through: not enough to clear or
            # deactivate anything in the EDC (visit_forms.cell_struck_out).
            row["struck_unsure"] = True
        if _same_value(row["value"], other_value):
            row["agreed"] = True
            if other:
                row["confidence"] = round((row["confidence"] + other["confidence"]) / 2, 3)
                row["corrected"] = row["corrected"] or other["corrected"]
                row["struck_value"] = row["struck_value"] or other["struck_value"]
        elif row["value"] is None:
            # Only the second read saw something here. Show it rather than a
            # blank, and say so.
            row.update(agreed=False, one_read=True, second_value=None,
                       value=other_value, evidence=other["evidence"] or row["evidence"],
                       page=other["page"] or row["page"], rect=None,
                       corrected=row["corrected"] or other["corrected"],
                       struck_value=row["struck_value"] or other["struck_value"],
                       confidence=min(other["confidence"], ONE_READ_CONFIDENCE))
        elif other_value is not None and prefer_second:
            # Both reads saw a value and they conflict: the bigger model's stands.
            # The other value stays on the row so the reviewer can take it instead.
            row.update(agreed=False, second_value=row["value"], value=other_value,
                       evidence=other["evidence"] or row["evidence"],
                       page=other["page"] or row["page"], chosen_read="second",
                       corrected=row["corrected"] or other["corrected"],
                       struck_value=other["struck_value"] or row["struck_value"],
                       confidence=min(other["confidence"], DISAGREE_CONFIDENCE))
        else:
            row["agreed"] = False
            row["second_value"] = other_value
            if other_value is None:
                row["one_read"] = True
            else:
                row["chosen_read"] = "first"
            row["confidence"] = min(row["confidence"], DISAGREE_CONFIDENCE)
        if row["corrected"]:
            row["confidence"] = min(row["confidence"], CORRECTED_CONFIDENCE)
        out.append(row)

    # A value only the second read found is kept, so it can be checked rather
    # than lost, but it is scored as the disagreement it is.
    for row in others.values():
        if row["value"] is None:
            continue
        out.append({**row, "reads": 2, "agreed": False, "second_value": None,
                    "one_read": True, "rect": None,
                    "confidence": min(row["confidence"], ONE_READ_CONFIDENCE)})
    return out


async def extract_form(document: str, form: dict[str, Any], header: dict[str, Any],
                       pages: Optional[dict[str, str]] = None) -> dict[str, Any]:
    images = page_images(pages, cap=False)
    primary, second_model = read_models(bool(images))
    sections = form.get("sections") or []
    titles: Optional[list[dict[str, Any]]] = None
    routes: Optional[dict[str, list[int]]] = None
    title_spend: list[dict[str, Any]] = []
    # Which forms are on which pages, from one cheap look at every page (small
    # model, low detail). Each CRF is then read from its own pages only, instead
    # of every CRF call carrying the whole visit twice over.
    if images and len(images) >= ROUTE_MIN_PAGES:
        try:
            titles = await extract_form_titles(document, images, model=split_model(),
                                               detail=ROUTE_DETAIL, spent=title_spend)
            import visit_forms
            routes = visit_forms.section_pages(sections, titles, [p for p, _ in images])
            log.info("page routes: %s", {k: v for k, v in (routes or {}).items()})
        except Exception as exc:
            log.warning("form titles could not be read; every CRF sees every page: %s", exc)
            titles, routes = None, None
    reads = [_extract_sections(document, form, header, images, model=primary, routes=routes)]
    if second_model:
        reads.append(_extract_sections(document, form, header, images, model=second_model,
                                       with_boxes=False, routes=routes))
    # On a short visit the titles are read alongside: they only feed a warning,
    # so a failure here never costs the values.
    titles_task = (None if titles is not None or not images else asyncio.ensure_future(
        extract_form_titles(document, images, model=split_model(), detail=ROUTE_DETAIL,
                            spent=title_spend)))
    gathered = await asyncio.gather(*reads, return_exceptions=True)
    if isinstance(gathered[0], BaseException):
        if titles_task is not None:
            titles_task.cancel()
        raise gathered[0]
    if titles_task is not None:
        try:
            titles = await titles_task
        except Exception as exc:
            log.warning("form titles could not be read: %s", exc)
            titles = None

    first = _form_rows(gathered[0], form)
    second: Optional[list[dict[str, Any]]] = None
    usages = [gathered[0]]
    if second_model:
        if isinstance(gathered[1], BaseException):
            # The second read only calibrates the first. Losing it costs the
            # agreement check, never the values.
            log.warning("second read on %s failed: %s", second_model, gathered[1])
        else:
            second = _form_rows(gathered[1], form)["values"]
            usages.append(gathered[1])
    usages.extend(title_spend)

    values = reconcile(first["values"], second, prefer_second=False)
    if second is not None:
        log.info("second read on %s: %s of %s value(s) disagree", second_model,
                 sum(1 for row in values if not row.get("agreed")), len(values))
    return {**first, "values": values, "images": len(images),
            "routes": routes,
            "second_read": second_model if second is not None else None,
            "primary_read": primary,
            "form_titles": titles,
            "usage": _merge_usage(usages)}


def _form_rows(result: dict[str, Any], form: dict[str, Any]) -> dict[str, Any]:
    """The model's rows, addressed to fields the form really has."""
    valid = {
        (section["section_id"], (group or {}).get("group_id"), field["field_id"])
        for section, group, field in cronos.iter_fields(form)
    }
    # Models routinely put the group id in section_id, or omit one of the two.
    # A field id is unique enough within a CRF to recover the full address, so a
    # value is only discarded when nothing in the form could have produced it.
    by_field: dict[str, list[tuple]] = {}
    for address in valid:
        by_field.setdefault(address[2], []).append(address)

    def resolve(section_id: str, group_id: Optional[str],
                field_id: str) -> Optional[tuple]:
        candidates = by_field.get(field_id) or []
        if not candidates:
            return None
        if (section_id, group_id, field_id) in valid:
            return (section_id, group_id, field_id)
        for match in candidates:  # trust the group, correct the section
            if group_id and match[1] == group_id:
                return match
        for match in candidates:  # the group id arrived as the section id
            if section_id and match[1] == section_id:
                return match
        for match in candidates:  # right section, group left blank
            if section_id and match[0] == section_id:
                return match
        return candidates[0] if len(candidates) == 1 else None

    seen: set[tuple] = set()
    rows: list[dict[str, Any]] = []
    dropped = 0
    repaired = 0
    for raw in result.get("values") or []:
        row = _clean(raw)
        if not row:
            continue
        section_id = (raw.get("section_id") or "").strip()
        group_id = (raw.get("group_id") or None) or None
        if isinstance(group_id, str):
            group_id = group_id.strip() or None

        address = resolve(section_id, group_id, row["field_id"])
        if address is None:
            dropped += 1
            continue
        if address != (section_id, group_id, row["field_id"]):
            repaired += 1
        section_id, group_id = address[0], address[1]
        try:
            instance = max(1, int(raw.get("instance") or 1))
        except (TypeError, ValueError):
            instance = 1
        if group_id is None:
            instance = 1
        key = address + (instance,)
        if key in seen:
            continue
        seen.add(key)
        rows.append({**row, "section_id": section_id, "group_id": group_id,
                     "instance": instance})

    if repaired:
        log.info("repaired the address of %s value(s) for %s", repaired, form.get("form_id"))
    if dropped:
        log.info("dropped %s value(s) matching no field in %s", dropped, form.get("form_id"))
    return {"values": rows, "usage": result.get("_usage", {}),
            "dropped": dropped, "repaired": repaired}
