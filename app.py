"""Webo Healthtech — Document Extraction service.

The upstream processing vendor is an implementation detail: every string that can
reach the browser is written in the product's own voice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

# pdf.js ships as .mjs. Python 3.12 (and Windows, which reads MIME types from
# the registry) often has no mapping for that extension, so Starlette serves
# the files as text/plain. Browsers then refuse the ES module and the original
# document pane stays empty. Register it before any FileResponse guesses.
mimetypes.add_type("text/javascript", ".mjs")

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

import llama_cloud
from llama_cloud import AsyncLlamaCloud

import anchors
import api
import audit
import auth
import blobstore
import db
import edc_audit
import esource
import pipeline
import cronos
import cronos_auth
import edc
import fields
import intake
import local_fields
import mapping
import render
import sources
import splits
import splitter
import store
import vision
import visit_forms
from docx_export import build_docx
from pdf_export import build_crf_pdf

load_dotenv()

# Without this the diagnostics below sit at INFO and never reach the console,
# which is exactly when they are wanted. LOG_LEVEL=DEBUG for more.
logging.basicConfig(
    level=(os.getenv("LOG_LEVEL") or "INFO").upper(),
    format="%(levelname)s:     %(name)s: %(message)s",
)
log = logging.getLogger("extraction")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
# A whole scanned case report form (80+ pages at 300 dpi) runs well past 50 MB.
# The upload limits (MAX_UPLOAD_MB, MIN_UPLOAD_KB) live in sources.py so uploads
# and file-server reads agree; they are read from there at each use.
TERMINAL_STATUSES = {"COMPLETED", "FAILED", "CANCELLED"}
HEADER_PAGE_LIMIT = max(1, int(os.getenv("HEADER_PAGE_LIMIT") or 3))
MAX_CONCURRENT_READS = max(1, int(os.getenv("MAX_CONCURRENT_READS") or 3))
API_BASE = (os.getenv("LLAMA_CLOUD_BASE_URL") or "https://api.cloud.llamaindex.ai").rstrip("/")
GENERIC_FAILURE = "We couldn't process this document. Please try again."

PUBLIC_API_PATHS = {"/api/login", "/healthz"}
# Called by other systems with their own API key, checked by the route, not a session.
KEY_API_PATHS = {"/api/edc/audit"}
# The only writes a read-only monitor makes: ending or keeping their own session.
MONITOR_WRITES = {"/api/logout", "/api/session/ping"}

# Who reads the page. "vision" (the default) renders the PDF to page images and
# the field model reads those directly, with no parsing service in between.
# "llamaparse" is the original LlamaCloud parse, kept for comparison.
PARSER = (os.getenv("PARSER") or "vision").strip().lower()
MAX_PAGES = max(1, int(os.getenv("MAX_PAGES") or 30))


def _vision() -> bool:
    return PARSER != "llamaparse"


def _is_vision_job(meta: dict[str, Any]) -> bool:
    return meta.get("parser") == "vision"


def _anchoring(meta: dict[str, Any], index: anchors.PageIndex) -> bool:
    """Whether values can be boxed on the page: by the parser's layout, or by the
    locator looking at the page image."""
    return bool(index) or (_is_vision_job(meta) and vision.configured())


def _allowed_modes() -> set[str]:
    raw = (os.getenv("ALLOWED_MODES") or "").strip()
    if not raw:
        return set()
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


# Extraction modes, described the way a reviewer thinks about them rather than in
# vendor terminology. `id` is the only value that crosses the vendor boundary.
MODES: list[dict[str, Any]] = [
    {
        "id": "quick",
        "name": "Quick Text",
        "tagline": "Words only",
        "description": "Pulls the plain text straight off the page. Tables and layout are not reconstructed.",
        "best_for": "Clean, typed documents where you only need the wording",
        "credits_per_page": 1,
        "speed": "Seconds",
        "accuracy": 1,
    },
    {
        "id": "standard",
        "name": "Standard",
        "tagline": "Everyday documents",
        "description": "Keeps headings, paragraphs and straightforward tables intact. A balanced default for digital PDFs.",
        "best_for": "Protocols, reports and other typed, text-based files",
        "credits_per_page": 3,
        "speed": "Under a minute",
        "accuracy": 2,
    },
    {
        "id": "high",
        "name": "High Accuracy",
        "tagline": "Typed and printed pages",
        "description": "Reads each page carefully, rebuilding complex tables, forms and printed scans. Handwriting can be misread.",
        "best_for": "Typed protocols, reports, lab printouts and clean scans",
        "credits_per_page": 10,
        "speed": "One to two minutes",
        "accuracy": 3,
    },
    {
        "id": "maximum",
        "name": "Maximum Accuracy",
        "tagline": "Handwritten source documents",
        "description": "The most thorough read available. Needed for handwriting and tick boxes — it reads character-box fields correctly where lighter modes drop or misread digits.",
        "best_for": "Completed CRFs, handwritten notes and poor-quality scans",
        "credits_per_page": 45,
        "speed": "Several minutes",
        "accuracy": 4,
        "recommended": True,
    },
]

MODE_IDS = {mode["id"] for mode in MODES}
CREDITS_PER_PAGE = {mode["id"]: mode["credits_per_page"] for mode in MODES}

# The processing vendor's own tier names never leave this module.
TIER_FOR_MODE = {
    "quick": "fast",
    "standard": "cost_effective",
    "high": "agentic",
    "maximum": "agentic_plus",
}
DEFAULT_MODE = "maximum"

_client: Optional[AsyncLlamaCloud] = None
_org_id: Optional[str] = None
_credits_cache: dict[str, Any] = {"at": 0.0, "value": None}
_credits_lock = asyncio.Lock()
_read_sem = asyncio.Semaphore(MAX_CONCURRENT_READS)


def _visible_modes() -> list[dict[str, Any]]:
    allowed = _allowed_modes()
    if not allowed:
        return MODES
    return [mode for mode in MODES if mode["id"] in allowed]


def _production_guard() -> None:
    """Refuse to start when APP_ENV=production and required settings are missing."""
    if not auth.is_production():
        return
    problems: list[str] = []
    edc_url = (os.getenv("EDC_BASE_URL") or "").strip().rstrip("/")
    if not edc_url or edc_url == edc.DEFAULT_BASE_URL.rstrip("/"):
        problems.append("EDC_BASE_URL must be set to the customer's EDC (not the Cronos dev host)")
    if (os.getenv("EDC_FIXTURES") or "").strip():
        problems.append("EDC_FIXTURES must be unset in production")
    if not (os.getenv("REDIS_URL") or "").strip():
        problems.append("REDIS_URL must be set in production")
    if not db.database_url().startswith("postgresql"):
        problems.append("DATABASE_URL must point at PostgreSQL in production")
    if not (os.getenv("AUDIT_HMAC_KEY") or "").strip():
        problems.append("AUDIT_HMAC_KEY must be set so the audit chain can't be recomputed")
    if not vision.configured():
        problems.append("Set OPENAI_VISION_MODEL or install Tesseract (TESSERACT_CMD)")
    if problems:
        raise RuntimeError(
            "Production startup refused:\n  - " + "\n  - ".join(problems)
        )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _production_guard()
    if not await store.ping():
        if auth.is_production():
            raise RuntimeError(f"Redis is unreachable at {store.redis_url()}")
        log.warning("Redis is unreachable at %s — login and job state will fail", store.redis_url())
    await db.init()
    await auth.import_legacy_users()
    if await esource.reconcile_submissions():
        log.warning("Some submissions were interrupted mid-send — marked as unknown")
    if db.is_sqlite() and int(os.getenv("WEB_CONCURRENCY") or 1) > 1:
        log.warning("SQLite is for one process only; set DATABASE_URL to PostgreSQL "
                    "before running several workers")
    if not fields.configured():
        log.warning("OPENAI_API_KEY is missing or still the placeholder in .env — the header "
                    "and CRF fields will NOT be read; reviewers get blank values and "
                    "'Field extraction isn't configured'. Put the real key in .env and restart.")
    if cronos_auth.enabled():
        log.info("Sign-in: Cronos (%s)", cronos_auth.base_url())
    else:
        log.warning("Sign-in: AUTH_MODE=local — only eSource's own accounts can sign in; "
                    "Cronos usernames will get 'Incorrect username or password'. "
                    "Set AUTH_MODE=cronos in .env to sign in with Cronos.")
    async with db.session() as session:
        from sqlalchemy import select as _select
        if not cronos_auth.enabled() and \
                (await session.execute(_select(db.User).limit(1))).scalar() is None:
            log.warning("No accounts yet — create one with: uv run scripts/add_user.py "
                        "<username> --role admin")
    pipeline.start()
    edc_audit.start()
    yield
    await pipeline.stop()
    await edc_audit.stop()
    await store.close()
    await db.close()


app = FastAPI(title="Webo Healthtech Document Extraction", lifespan=lifespan)

_hosts = (os.getenv("ALLOWED_HOSTS") or "").strip()
if _hosts:
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=[h.strip() for h in _hosts.split(",") if h.strip()],
    )


# --------------------------------------------------------------------------- config


def _api_key() -> str:
    return (os.getenv("LLAMA_CLOUD_API_KEY") or "").strip()


def _api_key_configured() -> bool:
    key = _api_key()
    return bool(key) and not key.startswith("llx-...") and key.lower() not in {
        "your_api_key",
        "your-api-key",
        "changeme",
    }


def _require_configured() -> None:
    if not _api_key_configured():
        raise HTTPException(
            status_code=503,
            detail="The extraction service isn't configured yet. Please contact your administrator.",
        )


def get_client() -> AsyncLlamaCloud:
    global _client
    _require_configured()
    if _client is None:
        _client = AsyncLlamaCloud(api_key=_api_key())
    return _client


# --------------------------------------------------------------------------- errors


def _friendly(exc: Exception, fallback: str = GENERIC_FAILURE) -> HTTPException:
    """Map an upstream failure to a message that is safe to show a reviewer."""
    log.exception("upstream failure", exc_info=exc)
    if isinstance(exc, llama_cloud.AuthenticationError):
        return HTTPException(
            status_code=502,
            detail="The extraction service rejected our credentials. Please contact your administrator.",
        )
    if isinstance(exc, llama_cloud.RateLimitError):
        return HTTPException(
            status_code=429,
            detail="The service is busy right now. Please wait a moment and try again.",
        )
    if isinstance(exc, llama_cloud.APIStatusError) and exc.status_code == 404:
        return HTTPException(status_code=404, detail="That extraction could not be found.")
    return HTTPException(status_code=502, detail=fallback)


# --------------------------------------------------------------------------- credits


async def _api_get(path: str) -> Any:
    async with httpx.AsyncClient(timeout=20) as http:
        response = await http.get(
            f"{API_BASE}{path}", headers={"Authorization": f"Bearer {_api_key()}"}
        )
        response.raise_for_status()
        return response.json()


async def _organization_id() -> Optional[str]:
    global _org_id
    if _org_id:
        return _org_id
    configured = (os.getenv("EXTRACTION_ORG_ID") or "").strip()
    if configured:
        _org_id = configured
        return _org_id
    orgs = await _api_get("/api/v1/organizations")
    if isinstance(orgs, list) and orgs:
        _org_id = orgs[0].get("id")
    return _org_id


async def _load_credits() -> dict[str, Any]:
    """Read the real credit balance for the account behind this deployment."""
    org_id = await _organization_id()
    if not org_id:
        return {"available": False}

    data = await _api_get(f"/api/v1/organizations/{org_id}/usage")
    usage = data.get("usage") or {}
    plan = data.get("plan") or {}
    grants = usage.get("active_free_credits_usage") or []

    remaining = sum(g.get("remaining_balance") or 0 for g in grants)
    total = sum(g.get("starting_balance") or 0 for g in grants)

    if not grants:
        # Paid plans bill per use rather than drawing down a grant.
        recurring = plan.get("recurring_credits") or []
        total = sum(r.get("credit_amount") or 0 for r in recurring)
        if not total:
            return {"available": False}
        remaining = total

    period = plan.get("current_billing_period") or {}
    return {
        "available": True,
        "remaining": round(remaining),
        "total": round(total),
        "used": round(max(total - remaining, 0)),
        "renews_on": period.get("end_date") or (grants[0].get("expires_at") if grants else None),
    }


async def _credits(force: bool = False) -> dict[str, Any]:
    """Cached credit lookup so polling never hammers the billing endpoint."""
    if not _api_key_configured():
        return {"available": False}
    async with _credits_lock:
        fresh = time.monotonic() - _credits_cache["at"] < 15
        if _credits_cache["value"] is not None and fresh and not force:
            return _credits_cache["value"]
        try:
            value = await _load_credits()
        except Exception as exc:  # a balance we can't read must not break extraction
            log.warning("credit lookup failed: %s", exc)
            value = _credits_cache["value"] or {"available": False}
        _credits_cache.update(at=time.monotonic(), value=value)
        return value


# --------------------------------------------------------------------------- parsing


def _count_pages(data: bytes) -> Optional[int]:
    """Best-effort page count read straight from the PDF, for the cost estimate."""
    try:
        counts = [
            int(match)
            for match in re.findall(rb"/Type\s*/Pages\b[^>]{0,400}?/Count\s+(\d+)", data, re.S)
        ]
        if counts:
            return max(counts)
        found = len(re.findall(rb"/Type\s*/Page(?![s/\w])", data))
        return found or None
    except Exception:
        return None


def _expand_for(tier: str, with_items: bool = False) -> list[str]:
    expand = ["text_full", "text", "usage"]
    if tier != "fast":
        expand.extend(["markdown_full", "markdown"])
        # `items` carries the per-page layout with bounding boxes, which is what
        # lets a mapped value be drawn back onto the original page. It is far
        # larger than the text and is needed exactly once, so it is never part of
        # a status poll — only of the single fetch the mapping stage makes.
        if with_items:
            expand.append("items")
    return expand


def _job_status(result: Any) -> str:
    job = getattr(result, "job", None) or result
    return str(getattr(job, "status", "") or "").upper()


def _job_error(result: Any) -> Optional[str]:
    job = getattr(result, "job", None) or result
    return getattr(job, "error_message", None) or getattr(job, "error", None)


# The reader escapes emphasis markers it did not intend as literal text, so a bold
# form label arrives as "\\*\\*Protocol No.\\*\\*" and would render with visible asterisks.
_OVER_ESCAPED = re.compile(r"\\([*_])")


def _tidy(markdown: Optional[str]) -> str:
    return _OVER_ESCAPED.sub(r"\1", markdown or "")


def _pages_from(container: Any, field: str) -> list[dict[str, Any]]:
    if not container:
        return []
    out = []
    for index, page in enumerate(getattr(container, "pages", None) or []):
        content = _tidy(getattr(page, field, None))
        if not content and getattr(page, "error", None):
            content = f"_This page could not be read._"
        out.append(
            {
                "page_number": getattr(page, "page_number", None) or index + 1,
                "content": content,
            }
        )
    return out


def _layout_pages(result: Any, job_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Plain-dict view of the parser's layout items, bounding boxes included."""
    container = getattr(result, "items", None)
    out: list[dict[str, Any]] = []
    for page in getattr(container, "pages", None) or []:
        dump = getattr(page, "model_dump", None)
        try:
            out.append(dump(mode="json") if dump else dict(page))
        except Exception as exc:  # a page we cannot read simply cannot be anchored
            log.warning("layout page skipped: %s", exc)
    _dump_layout(out, job_id)
    return out


def _debug_layout_dir() -> Optional[str]:
    if auth.is_production():
        return None
    return (os.getenv("DEBUG_LAYOUT_DIR") or "").strip() or None


def _dump_layout(pages: list[dict[str, Any]], job_id: Optional[str] = None) -> None:
    """Write the raw layout to disk when DEBUG_LAYOUT_DIR is set (never in production)."""
    directory = _debug_layout_dir()
    if not directory or not pages:
        return
    try:
        target = Path(directory)
        target.mkdir(parents=True, exist_ok=True)
        name = f"layout-{job_id}.json" if job_id else "layout.json"
        path = target / name
        path.write_text(json.dumps(pages, indent=2, ensure_ascii=False), encoding="utf-8")
        log.info("layout written to %s", path)
    except Exception as exc:
        log.warning("could not write layout dump: %s", exc)


def _serialize(result: Any, meta: dict[str, Any]) -> dict[str, Any]:
    job = getattr(result, "job", None)
    usage = getattr(job, "usage", None) if job is not None else None
    markdown_full = _tidy(getattr(result, "markdown_full", None))
    text_full = getattr(result, "text_full", None) or ""
    markdown_pages = _pages_from(getattr(result, "markdown", None), "markdown")
    text_pages = _pages_from(getattr(result, "text", None), "text")

    if not markdown_full and markdown_pages:
        markdown_full = "\n\n".join(p["content"] for p in markdown_pages if p["content"])
    if not text_full and text_pages:
        text_full = "\n\n".join(p["content"] for p in text_pages if p["content"])

    status = _job_status(result) or "UNKNOWN"
    error = _job_error(result)
    return {
        "job_id": meta.get("job_id") or getattr(job, "id", None),
        "status": status,
        "filename": meta.get("filename"),
        "mode": meta.get("mode"),
        "error": GENERIC_FAILURE if error else None,
        "page_count": len(markdown_pages) or len(text_pages),
        "credits_used": getattr(usage, "credits", None) if usage is not None else None,
        "markdown": markdown_full,
        "text": text_full,
        "pages": markdown_pages or text_pages,
    }


# --------------------------------------------------------------------------- auth / job ownership


class _AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/") and path not in PUBLIC_API_PATHS \
                and path not in KEY_API_PATHS:
            token = request.cookies.get(auth.COOKIE_NAME)
            # Background polling (GET) must not keep an idle session alive; a
            # write or an explicit ping is the reviewer actually working.
            touch = request.method != "GET"
            info, lookup_failed = None, False
            for attempt in (1, 2):
                try:
                    info = await auth.session_info(store.get_redis(), token, touch=touch)
                    lookup_failed = False
                    break
                except Exception as exc:
                    # A dead pooled connection ("handler is closed") is not a
                    # signed-out person: reconnect and ask once more.
                    lookup_failed = True
                    log.warning("session lookup failed (attempt %s): %s", attempt, exc)
                    await store.reset()
            if lookup_failed:
                # Never answer 401 for our own fault: the browser would show the
                # sign-in screen to someone who just signed in.
                return JSONResponse(
                    {"detail": "We couldn't check your session just now. Please try again."},
                    status_code=503,
                )
            user = await auth.get_user(info["u"]) if info else None
            if not info or user is None or not user.active:
                return JSONResponse(
                    {"detail": "Your session has ended. Please sign in again."},
                    status_code=401,
                )
            if user.role == "monitor" and request.method not in ("GET", "HEAD") \
                    and path not in MONITOR_WRITES and not path.endswith("/preflight"):
                return JSONResponse(
                    {"detail": "Your role can view records but not change them."},
                    status_code=403,
                )
            request.state.user = user.username
            request.state.role = user.role
            request.state.expires_in = info["expires_in"]
            if auth.is_cronos(user):
                # So a background read, which has no request, can still find them.
                await cronos_auth.remember_user(
                    store.get_redis(), token, user.username,
                    info.get("expires_in") or auth.max_seconds())
            if auth.is_cronos(user) and cronos_auth.edc_as_user():
                # EDC calls made while serving this person carry their own Cronos token.
                edc.use_token(lambda: cronos_auth.access_token(
                    store.get_redis(), token, auth.max_seconds()))
        return await call_next(request)


app.add_middleware(_AuthMiddleware)
app.include_router(api.router)


@app.exception_handler(cronos_auth.CronosAuthError)
async def _cronos_error(request: Request, exc: cronos_auth.CronosAuthError) -> JSONResponse:
    """A Cronos refusal reaches the browser as a sentence. When Cronos has ended the
    person's session, the eSource session ends with it."""
    response = JSONResponse({"detail": exc.message, "code": exc.code}, status_code=exc.status)
    if exc.status == 401:
        token = request.cookies.get(auth.COOKIE_NAME)
        redis = store.get_redis()
        await auth.destroy_session(redis, token)
        await cronos_auth.drop_grant(redis, token)
        response.delete_cookie(auth.COOKIE_NAME, path="/")
        username = getattr(request.state, "user", None)
        if username:
            await audit.record_now("auth.session_expired", username=username,
                                   client_ip=_client_ip(request),
                                   details={"via": "cronos", "why": exc.code})
    return response


async def _current_user(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in to continue.")
    return user


async def _owned_job(job_id: str, username: str,
                     request: Optional[Request] = None) -> dict[str, Any]:
    """The job's working meta, if this user may work on it.

    A job tied to a document (every upload and batch run now is) is shared work:
    any active account may open it; monitors are kept read-only by the
    middleware. When Redis has let the working copy lapse, it is rebuilt from
    the database and the stored original.
    """
    meta = await store.get_job(job_id)
    if meta is None:
        meta = await esource.restore_job(job_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="That extraction could not be found.")
    if meta.get("owner") != username and not meta.get("document_id"):
        raise HTTPException(status_code=404, detail="That extraction could not be found.")
    if meta.get("document_id") and meta.get("owner") != username:
        # Shared work, but only within the person's study/site scope.
        import access
        user = await auth.get_user(username)
        async with db.session() as session:
            document = await session.get(db.Document, str(meta["document_id"]))
        if user is None or document is None or \
                not access.scope_for(user).sees_document(document):
            raise HTTPException(status_code=404, detail="That extraction could not be found.")
    return meta


# --------------------------------------------------------------------------- routes


_ASSET_REF = re.compile(r'(src|href)="(/static/[^"?]+)"')


def _asset_stamp() -> str:
    """A token that changes whenever any local asset does."""
    newest = 0.0
    for path in STATIC_DIR.rglob("*"):
        if path.is_file():
            newest = max(newest, path.stat().st_mtime)
    return f"{int(newest)}"


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    redis_ok, db_ok = await store.ping(), await db.ping()
    if not (redis_ok and db_ok):
        return JSONResponse({"ok": False, "redis": redis_ok, "database": db_ok}, status_code=503)
    return {"ok": True, "redis": True, "database": True}


class LoginRequest(BaseModel):
    username: str
    password: str


def _client_ip(request: Optional[Request]) -> Optional[str]:
    return api.client_ip(request) if request is not None else None


@app.post("/api/login")
async def login(body: LoginRequest, response: Response, request: Request) -> dict[str, Any]:
    username = (body.username or "").strip()
    if username and not auth.uses_local_login(await auth.get_user(username)):
        if not body.password:
            raise HTTPException(status_code=401, detail="Incorrect username or password.")
        try:
            user, grant = await auth.sign_in_with_cronos(username, body.password,
                                                         client_ip=_client_ip(request))
        except cronos_auth.CronosAuthError as exc:
            raise HTTPException(status_code=exc.status, detail=exc.message) from exc
        redis = store.get_redis()
        token = await auth.create_session(redis, user.username)
        await cronos_auth.save_grant(redis, token, grant, auth.max_seconds())
        response.set_cookie(value=token, **auth.cookie_kwargs())
        log.info("login via cronos: %s", user.username)
        return {**_me(user), "expires_in": auth.idle_seconds()}
    try:
        user = await auth.authenticate(username, body.password or "",
                                       client_ip=_client_ip(request)) if username else None
    except auth.Locked as exc:
        raise HTTPException(
            status_code=423,
            detail=f"This account is locked after too many attempts. Try again after "
                   f"{exc.until.strftime('%H:%M UTC')}, or ask an administrator to unlock it.",
        ) from exc
    if user is None:
        raise HTTPException(status_code=401, detail="Incorrect username or password.")
    token = await auth.create_session(store.get_redis(), user.username)
    response.set_cookie(value=token, **auth.cookie_kwargs())
    log.info("login: %s", user.username)
    return {**_me(user), "expires_in": auth.idle_seconds()}


def _me(user: Any) -> dict[str, Any]:
    return {"username": user.username, "full_name": user.full_name, "role": user.role,
            "idle_seconds": auth.idle_seconds(),
            "auth_source": "cronos" if auth.is_cronos(user) else "local"}


@app.post("/api/logout")
async def logout(request: Request, response: Response) -> dict[str, Any]:
    token = request.cookies.get(auth.COOKIE_NAME)
    username = getattr(request.state, "user", None)
    await auth.destroy_session(store.get_redis(), token)
    await cronos_auth.drop_grant(store.get_redis(), token)
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    if username:
        await audit.record_now("auth.logout", username=username, client_ip=_client_ip(request))
    return {"ok": True}


@app.get("/api/me")
async def me(request: Request) -> dict[str, Any]:
    user = await auth.get_user(await _current_user(request))
    out = {**_me(user), "expires_in": getattr(request.state, "expires_in", None)}
    if auth.is_cronos(user):
        grant = await cronos_auth.load_grant(store.get_redis(),
                                             request.cookies.get(auth.COOKIE_NAME))
        out["cronos"] = ({"user_id": grant.user_id, "roles": grant.roles,
                          "assignments": grant.assignments} if grant else None)
    return out


@app.post("/api/session/ping")
async def session_ping(request: Request) -> dict[str, Any]:
    await _current_user(request)
    return {"expires_in": getattr(request.state, "expires_in", None)}


class _RedactCredentials(logging.Filter):
    """Keep a username or password in a query string out of the access log."""

    _SECRET = re.compile(r"([?&](?:username|password)=)[^&\s]*", re.IGNORECASE)

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(self._SECRET.sub(r"\1***", a) if isinstance(a, str) else a
                                for a in record.args)
        return True


logging.getLogger("uvicorn.access").addFilter(_RedactCredentials())


@app.api_route("/", methods=["GET", "POST"])
async def index(request: Request) -> Response:
    # A sign-in belongs to /api/login. One that lands here (the form sent before
    # its script was ready, or an old link holding a password) gets a clean page.
    if request.method == "POST" or {"username", "password"} & set(request.query_params):
        return Response(status_code=303, headers={"Location": "/", "Cache-Control": "no-store"})
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    stamp = _asset_stamp()
    html = _ASSET_REF.sub(rf'\1="\2?v={stamp}"', html)
    # The same stamp on `window`, so a review saved by an older build is not
    # restored as if it were current.
    html = html.replace("<head>", f"<head><script>window.APP_BUILD={stamp!r};</script>", 1)
    return Response(
        content=html,
        media_type="text/html",
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/api/session")
async def session() -> dict[str, Any]:
    """Everything the page needs on load: readiness, modes and the credit balance."""
    connector = cronos.get_connector()
    return {
        "ready": fields.configured() if _vision() else _api_key_configured(),
        "modes": _visible_modes(),
        "credits": {"available": False} if _vision() else await _credits(),
        "reader": {
            "kind": "vision" if _vision() else "llamaparse",
            "model": fields.read_models(True)[0],
            "second_read": fields.read_models(True)[1],
            "preferred": fields.preferred_read(),
        },
        "features": {"auth": "cronos" if cronos_auth.enabled() else "local",
                     "duties_enforced": cronos_auth.enforce_duties(),
                     "sources": bool(sources.load()),
                     "audit_delivery": "live" if edc_audit.endpoint() else "held"},
        "max_file_mb": sources.MAX_FILE_BYTES // (1024 * 1024),
        "min_file_kb": sources.MIN_FILE_BYTES // 1024,
        "mapping": {
            "ready": fields.configured(),
            "model": fields.model_name() if fields.configured() else None,
            "cronos": {"connector": connector.name,
                       "live": getattr(connector, "live", False)},
        },
    }


@app.get("/api/credits")
async def credits(refresh: bool = False) -> dict[str, Any]:
    if _vision():
        return {"available": False}
    return await _credits(force=refresh)


@app.post("/api/documents")
async def create_extraction(
    request: Request,
    file: UploadFile = File(...),
    mode: str = Form(DEFAULT_MODE),
) -> dict[str, Any]:
    username = await _current_user(request)
    # Always Maximum Accuracy — the mode picker was removed from the UI.
    mode = DEFAULT_MODE
    tier = TIER_FOR_MODE[mode]

    filename = file.filename or "document.pdf"
    if not intake.is_supported(filename):
        raise HTTPException(status_code=400,
                            detail=f"Please upload a {intake.FORMATS_LABEL} file.")

    contents = await file.read()
    if not contents:
        raise HTTPException(status_code=400, detail="That file appears to be empty.")
    if len(contents) > sources.MAX_FILE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Files must be {sources.MAX_FILE_BYTES // (1024 * 1024)} MB or smaller.",
        )
    if len(contents) < sources.MIN_FILE_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"Files must be at least {sources.MIN_FILE_BYTES // 1024} KB. This one is "
                   f"{max(1, len(contents) // 1024)} KB — check it isn't blank or cut short.",
        )

    # An image becomes a PDF here; everything after this point reads PDFs.
    try:
        pdf, converted = await asyncio.to_thread(intake.as_pdf, filename, contents)
    except intake.IntakeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if converted is not None:
        # The photo as received is kept too, and named in the audit trail.
        converted["original_sha256"], _ = await blobstore.put(contents)
    contents = pdf

    if _vision():
        return await _create_vision_job(username, filename, contents, request,
                                        converted=converted)

    client = get_client()
    try:
        job = await client.parsing.create(
            # Always the PDF: an image was converted above, under a .pdf name.
            upload_file=(intake.pdf_name(filename) if converted else filename, contents,
                         "application/pdf" if converted else (file.content_type or "application/pdf")),
            tier=tier,
            version="latest",
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise _friendly(exc, "We couldn't start the extraction. Please try again.") from exc

    pages = _count_pages(contents)
    meta = {
        "job_id": job.id,
        "filename": filename,
        "mode": mode,
        "tier": tier,
        "pages": pages,
        "owner": username,
    }
    await store.put_job(job.id, meta)
    return {
        "job_id": job.id,
        "filename": filename,
        "mode": mode,
        "page_count": pages,
        "status": getattr(job, "status", "PENDING") or "PENDING",
    }


async def _create_vision_job(username: str, filename: str, contents: bytes,
                             request: Optional[Request] = None,
                             converted: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Render the pages now. There is nothing to wait for after this."""
    if not fields.configured():
        raise HTTPException(
            status_code=503,
            detail="The extraction service isn't configured yet. Please contact your administrator.",
        )
    started = time.monotonic()
    try:
        count = await asyncio.to_thread(render.page_count, contents)
    except render.RenderError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if count > splits.MAX_SPLIT_PAGES:
        raise HTTPException(status_code=400, detail=(
            f"This PDF has {count} pages. Files can have at most {splits.MAX_SPLIT_PAGES}; "
            "split it into smaller files and upload those."))
    job_id = uuid.uuid4().hex
    ids = await esource.register_upload(username, filename, contents, count, job_id,
                                        client_ip=_client_ip(request), converted=converted)

    # Which visits does the file hold? Read from the page headers: free for a typed
    # PDF, one small call per dozen pages for a scan.
    only: Optional[list[int]] = None
    seed: dict[str, Any] = {}
    try:
        async with db.session() as session:
            document = await session.get(db.Document, ids["document_id"])
            version_no, sha = document.current_version, blobstore.sha256_of(contents)
        split = await splits.scan(ids["document_id"], version_no, sha, contents, username)
        result = split.plan or {}
        decision = splits.decide(result, MAX_PAGES)
    except render.RenderError as exc:
        await esource.abandon_upload(ids["extraction_id"], str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except fields.ExtractionUnavailable as exc:
        # Without the headers the file is read the way it always was, if it can be.
        log.warning("visit scan of %s unavailable: %s", filename, exc)
        if count > MAX_PAGES:
            await esource.abandon_upload(ids["extraction_id"], str(exc))
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        decision, result = "whole", {}

    if decision == "review":
        message = await esource.park_upload(ids["document_id"], ids["extraction_id"], split)
        log.info("%s holds several visits; waiting for the split to be confirmed", filename)
        return {"job_id": job_id, "filename": filename, "mode": "vision", "page_count": count,
                "status": "SPLIT", "split": {"document_id": ids["document_id"],
                                             "message": message,
                                             "visits": len(result.get("segments") or [])},
                **ids}
    if decision == "single":
        segment = result["segments"][0]
        only = splits.single_pages(result)
        seed = {"header_rows": splitter.header_seed(result, segment), "header_usage": {},
                "edc_names": segment["edc_names"]}
        await esource.mark_single(ids["document_id"], only, segment)

    try:
        images = await render.page_images(contents, MAX_PAGES, only=only)
    except render.RenderError as exc:
        await esource.abandon_upload(ids["extraction_id"], str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    meta = {
        "job_id": job_id,
        "filename": filename,
        "mode": "vision",
        "parser": "vision",
        "pages": len(images),
        "owner": username,
        **seed,
    }
    await store.put_parse(job_id, {
        "markdown": "",
        "pages": [{"page_number": int(n), "content": ""} for n in images],
        "items": [],
        "images": images,
    })
    meta.update(ids)
    await store.put_job(job_id, meta)
    log.info("rendered %s page(s) of %s for %s in %.1fs", len(images), filename,
             job_id, time.monotonic() - started)
    return {"job_id": job_id, "filename": filename, "mode": "vision",
            "page_count": count, "status": "COMPLETED", **ids}


def _vision_status(meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": meta["job_id"],
        "document_id": meta.get("document_id"),
        "extraction_id": meta.get("extraction_id"),
        "status": "COMPLETED",
        "filename": meta.get("filename"),
        "mode": "vision",
        "parser": "vision",
        "error": None,
        "page_count": meta.get("pages"),
        "credits_used": None,
        "markdown": "",
        "text": "",
        "pages": [],
    }


async def _job_images(job_id: str, limit: Optional[int] = None) -> dict[str, str]:
    """The page images rendered at upload, for a vision job."""
    parse = await store.get_parse(job_id) or {}
    images = parse.get("images") or {}
    if limit:
        images = {n: url for n, url in images.items() if int(n) <= limit}
    return images


@app.get("/api/documents/{job_id}")
async def extraction_status(job_id: str, request: Request) -> dict[str, Any]:
    username = await _current_user(request)
    meta = await _owned_job(job_id, username)
    if _is_vision_job(meta):
        return _vision_status(meta)
    tier = meta.get("tier") or TIER_FOR_MODE[DEFAULT_MODE]
    client = get_client()

    try:
        result = await client.parsing.get(job_id=job_id, expand=_expand_for(tier))
    except llama_cloud.NotFoundError as exc:
        raise HTTPException(status_code=404, detail="That extraction could not be found.") from exc
    except llama_cloud.APIStatusError as exc:
        if tier == "fast":
            raise _friendly(exc) from exc
        try:  # some modes return no markdown; fall back to text only
            result = await client.parsing.get(job_id=job_id, expand=["text_full", "text", "usage"])
        except Exception as inner:
            raise _friendly(inner) from inner
    except Exception as exc:
        raise _friendly(exc) from exc

    payload = _serialize(result, meta)
    if payload["status"] != "COMPLETED":
        payload.update(markdown="", text="", pages=[], page_count=0)
        if meta.get("pages"):
            payload["page_count"] = meta["pages"]
    return payload


class WordExport(BaseModel):
    filename: str = "document"
    markdown: str = ""


@app.post("/api/exports/word")
async def export_word(payload: WordExport) -> Response:
    stem = re.sub(r"[\\/:*?\"<>|]+", "", Path(payload.filename or "document").stem).strip()
    stem = stem or "document"
    try:
        data = build_docx(payload.markdown, stem)
    except Exception as exc:
        log.exception("word export failed", exc_info=exc)
        raise HTTPException(status_code=500, detail="We couldn't build the Word file.") from exc
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"{stem}.docx\"; "
                f"filename*=UTF-8''{quote(stem)}.docx"
            )
        },
    )


# ----------------------------------------------------------------- field mapping


def _document_meta(job_id: str, meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "filename": meta.get("filename"),
        "page_count": meta.get("pages"),
        "mode": meta.get("mode"),
    }


async def _fetch(job_id: str, meta: dict[str, Any], with_items: bool) -> Any:
    tier = meta.get("tier") or TIER_FOR_MODE[DEFAULT_MODE]
    client = get_client()
    started = time.monotonic()
    try:
        result = await client.parsing.get(
            job_id=job_id, expand=_expand_for(tier, with_items=with_items)
        )
    except llama_cloud.NotFoundError as exc:
        raise HTTPException(status_code=404, detail="That extraction could not be found.") from exc
    except Exception as exc:
        raise _friendly(exc) from exc

    if _job_status(result) != "COMPLETED":
        raise HTTPException(
            status_code=409,
            detail="That document hasn't finished extracting yet. Please try again.",
        )
    log.info("fetched %s (items=%s) in %.1fs", job_id, with_items,
             time.monotonic() - started)
    return result


async def _parse_artifacts(job_id: str, username: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Text and page layout for a finished job, fetched once and kept in Redis."""
    meta = await _owned_job(job_id, username)
    cached = await store.get_parse(job_id)
    if cached:
        return meta, cached

    if _is_vision_job(meta):
        # Rendered at upload; gone only once the job itself has expired.
        raise HTTPException(status_code=404, detail="That extraction could not be found.")

    async with store.lock(f"parse:{job_id}"):
        cached = await store.get_parse(job_id)
        if cached:
            return meta, cached

        result = await _fetch(job_id, meta, with_items=True)
        started = time.monotonic()
        payload = _serialize(result, meta)
        parse = {
            "markdown": payload["markdown"],
            "pages": payload["pages"],
            "items": _layout_pages(result, job_id),
        }
        await store.put_parse(job_id, parse)
        log.info(
            "cached parse for %s: %s page(s), %s layout page(s), prepared in %.1fs",
            job_id, len(parse["pages"]), len(parse["items"]),
            time.monotonic() - started,
        )
        return meta, parse


async def _header_pages(job_id: str, meta: dict[str, Any]) -> list[dict[str, Any]]:
    """The first few pages of text — all the header block can be on."""
    cached = await store.get_parse(job_id)
    if cached:
        return (cached.get("pages") or [])[:HEADER_PAGE_LIMIT]

    result = await _fetch(job_id, meta, with_items=False)
    pages = _pages_from(getattr(result, "markdown", None), "markdown") \
        or _pages_from(getattr(result, "text", None), "text")
    if not pages:
        whole = _tidy(getattr(result, "markdown_full", None)) \
            or getattr(result, "text_full", None) or ""
        pages = [{"page_number": 1, "content": whole}]
    return pages[:HEADER_PAGE_LIMIT]


def _header_response(job_id: str, meta: dict[str, Any], header: dict[str, Any],
                     parse: dict[str, Any], document: str, pages: list[dict[str, Any]],
                     usage: dict[str, Any]) -> dict[str, Any]:
    index = anchors.PageIndex(parse.get("items") or [])
    return {
        "document": _document_meta(job_id, meta),
        "header": header,
        "highlights": mapping.highlights(header),
        "summary": header["summary"],
        "anchoring": _anchoring(meta, index),
        "truncated": fields.was_truncated(document),
        "header_pages_read": len(pages),
        "usage": usage,
        # Set when the AI read failed and the values come from the plain-text
        # fallback (often blank on a scan): the screen says why.
        "ai_unavailable": meta.get("header_ai_error"),
    }


async def _read_header(job_id: str, username: str) -> dict[str, Any]:
    """Step one: what we believe the document's header block says."""
    started = time.monotonic()

    async with store.lock(f"header:{job_id}"):
        meta = await _owned_job(job_id, username)
        parse = await store.get_parse(job_id)
        # A read that fell back because the AI was unavailable (no key, outage)
        # is not reused: once the key is fixed the header is read properly.
        if "header_rows" in meta and parse and not meta.get("header_ai_error"):
            pages = (parse.get("pages") or [])[:HEADER_PAGE_LIMIT]
            document = fields.document_for_model(pages, "")
            header = mapping.build_header(
                meta["header_rows"], anchors.PageIndex(parse.get("items") or [])
            )
            log.info("header cache hit for %s", job_id)
            return _header_response(
                job_id, meta, header, parse, document, pages, meta.get("header_usage") or {}
            )

        layout = asyncio.create_task(_parse_artifacts(job_id, username))
        try:
            pages = await _header_pages(job_id, meta)
            document = fields.document_for_model(pages, "")
            log.info("header prompt for %s: %s page(s), %s chars",
                     job_id, len(pages), len(document))

            read_started = time.monotonic()
            ai_error = None
            try:
                images = (await _job_images(job_id, HEADER_PAGE_LIMIT)
                          if _is_vision_job(meta) else None)
                async with _read_sem:
                    result = await fields.extract_header(document, images)
            except fields.ExtractionUnavailable as exc:
                # The reviewer confirms these three identifiers by hand, so a
                # reading from the parsed text is still worth showing them.
                log.warning("header read fell back to the parsed text: %s", exc)
                ai_error = str(exc)
                result = local_fields.extract_header(document)
            log.info("header read for %s in %.1fs", job_id, time.monotonic() - read_started)

            meta, parse = await layout
        except BaseException:
            layout.cancel()
            raise

        header = mapping.build_header(
            result["values"], anchors.PageIndex(parse.get("items") or [])
        )
        meta["header_rows"] = result["values"]
        meta["header_usage"] = result.get("usage", {})
        if ai_error:
            meta["header_ai_error"] = ai_error
        else:
            meta.pop("header_ai_error", None)
        await store.put_job(job_id, meta)
        log.info("header stage for %s took %.1fs", job_id, time.monotonic() - started)

        return _header_response(
            job_id, meta, header, parse, document, pages, result.get("usage", {})
        )


@app.post("/api/documents/{job_id}/header")
async def read_header(job_id: str, request: Request) -> dict[str, Any]:
    username = await _current_user(request)
    response = await _read_header(job_id, username)
    await _remember_stage(job_id, "header", response, username)
    return response


async def _remember_stage(job_id: str, kind: str, value: dict[str, Any], username: str) -> None:
    """Keep what an interactive step produced with its extraction run."""
    try:
        await esource.remember_stage(job_id, kind, value, username, await store.get_job(job_id))
    except Exception as exc:
        log.warning("could not record the %s stage for %s: %s", kind, job_id, exc)


@app.get("/api/cronos/forms")
async def cronos_forms(protocol_no: Optional[str] = None) -> dict[str, Any]:
    connector = cronos.get_connector()
    try:
        forms = await connector.list_forms(protocol_no)
    except cronos.CronosUnavailable as exc:
        raise HTTPException(
            status_code=502, detail="We couldn't reach Cronos. Please try again."
        ) from exc
    return {"connector": connector.name, "live": getattr(connector, "live", False),
            "protocol_no": protocol_no, "forms": forms}


@app.get("/api/cronos/forms/{form_id}")
async def cronos_form(form_id: str) -> dict[str, Any]:
    try:
        form = await cronos.get_connector().get_form(form_id)
    except cronos.CronosUnavailable as exc:
        raise HTTPException(
            status_code=502, detail="We couldn't reach Cronos. Please try again."
        ) from exc
    if not form:
        raise HTTPException(status_code=404, detail="That form could not be found in Cronos.")
    return form


class MapRequest(BaseModel):
    form_id: str
    header: dict[str, Any] = {}
    # Page number -> data URL of the rendered page, so handwriting and
    # strike-throughs are read from the image rather than the transcription.
    pages: dict[str, str] = {}


def _apply_header_edits(header: dict[str, Any], confirmed: dict[str, Any]) -> None:
    """Overlay the reviewer's confirmed header onto what was extracted."""
    for group in header.get("groups") or []:
        for field in group.get("fields") or []:
            if field["field_id"] not in confirmed:
                continue
            value = confirmed[field["field_id"]]
            value = value.strip() if isinstance(value, str) else value
            value = None if value in ("", None) else value
            if str(value) == str(field.get("value")):
                continue
            field["value"] = value
            field["status"] = "manual" if field.get("value") is None else "edited"


@app.post("/api/documents/{job_id}/map")
async def map_to_form(job_id: str, request: MapRequest, http_request: Request) -> dict[str, Any]:
    """Step two: read the document against the chosen Cronos form."""
    username = await _current_user(http_request)
    meta, parse = await _parse_artifacts(job_id, username)

    try:
        form = await cronos.get_connector().get_form(request.form_id)
    except cronos.CronosUnavailable as exc:
        raise HTTPException(
            status_code=502, detail="We couldn't reach Cronos. Please try again."
        ) from exc
    if not form:
        raise HTTPException(status_code=404, detail="That form could not be found in Cronos.")

    document = fields.document_for_model(parse.get("pages") or [], parse.get("markdown") or "")
    index = anchors.PageIndex(parse.get("items") or [])
    log.info("form prompt for %s: %s page(s), %s chars",
             job_id, len(parse.get("pages") or []), len(document))

    header = mapping.build_header(meta.get("header_rows") or [], index)
    _apply_header_edits(header, request.header)
    confirmed = mapping.header_values(header["groups"])

    started = time.monotonic()
    try:
        async with _read_sem:
            result = await fields.extract_form(document, form, confirmed,
                                               parse.get("images") or request.pages)
    except fields.ExtractionUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    log.info("form read for %s in %.1fs (%s value(s), %s repaired, %s dropped)",
             job_id, time.monotonic() - started, len(result["values"]),
             result.get("repaired", 0), result.get("dropped", 0))

    payload = {
        "document": _document_meta(job_id, meta),
        "header": header,
        "form": mapping.build_form(form, result["values"], index),
    }
    mapping.revalidate(payload)
    payload["anchoring"] = _anchoring(meta, index)
    payload["truncated"] = fields.was_truncated(document)
    payload["dropped"] = result.get("dropped", 0)
    payload["usage"] = result.get("usage", {})
    payload["reading"] = {"page_images": result.get("images", 0),
                          "second_read": result.get("second_read")}
    return payload


# --------------------------------------------------------------------------- EDC visit


class VisitRequest(BaseModel):
    protocol_no: str
    screening_no: str
    visit_name: str


def _visit_view(definition: dict[str, Any]) -> dict[str, Any]:
    """The definition as the browser needs it — without the write-back map."""
    return {
        "form_id": definition["form_id"],
        "form_name": definition["form_name"],
        "form_description": definition["form_description"],
        "visit": definition["visit"],
        "sections": definition["sections"],
        "crfs": [
            {"crfId": crf["crfId"], "crfName": crf["crfName"],
             "section_id": crf["section_id"], "field_count": len(crf["fields"]),
             "row_count": len(crf["rows"]), "matched": crf["matched"],
             "matched_form": crf["matched_form"], "match_score": crf["match_score"]}
            for crf in definition["edc"]["crfs"]
        ],
    }


@app.post("/api/documents/{job_id}/visit")
async def load_visit(job_id: str, request: VisitRequest, http_request: Request) -> dict[str, Any]:
    """Step two: the CRFs the EDC holds for the confirmed visit."""
    username = await _current_user(http_request)
    meta = await _owned_job(job_id, username)
    # The visit as printed first, then the short name the EDC may know it by.
    names = splitter.edc_names(request.visit_name) + [
        n for n in meta.get("edc_names") or []
        if splitter.visit_key(n) == splitter.visit_key(request.visit_name)]
    try:
        visit, visit_name = await edc.find_visit(request.protocol_no, request.screening_no,
                                                 names or [request.visit_name])
    except edc.EdcUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    request.visit_name = visit_name
    problem = await esource.check_relink(job_id, {
        "protocol_no": request.protocol_no, "screening_no": request.screening_no,
        "visit_name": cronos.format_visit_name(request.visit_name)})
    if problem:
        raise HTTPException(status_code=409, detail=problem)

    definition = visit_forms.build_definition(visit, cronos.local_forms())
    meta["visit_definition"] = definition
    await store.put_job(job_id, meta)
    log.info("visit %s/%s/%s: %s CRF(s)", request.protocol_no, request.screening_no,
             request.visit_name, len(definition["sections"]))
    response = {"document": _document_meta(job_id, meta), "form": _visit_view(definition),
                "unsaveable": visit_forms.unsaveable(definition)}
    await _remember_stage(job_id, "visit", {**response, "_triple": {
        "protocol_no": request.protocol_no, "screening_no": request.screening_no,
        "visit_name": cronos.format_visit_name(request.visit_name)}}, username)
    return response


class VisitMapRequest(BaseModel):
    header: dict[str, Any] = {}
    pages: dict[str, str] = {}


@app.post("/api/documents/{job_id}/visit/map")
async def map_to_visit(job_id: str, request: VisitMapRequest,
                       http_request: Request) -> dict[str, Any]:
    """Step three: read the document against the CRFs the EDC returned."""
    username = await _current_user(http_request)
    await _owned_job(job_id, username, http_request)
    payload = await _map_job(job_id, request.header, request.pages)
    await _remember_stage(job_id, "payload", payload, username)
    return payload


async def _map_job(job_id: str, header_edits: dict[str, Any],
                   pages: Optional[dict[str, str]] = None) -> dict[str, Any]:
    """Read a job's document into its EDC visit. Shared by the route and the batch worker."""
    meta = await store.get_job(job_id)
    if meta is None:
        raise HTTPException(status_code=404, detail="That extraction could not be found.")
    meta, parse = await _parse_artifacts(job_id, meta["owner"])
    definition = meta.get("visit_definition")
    if not definition:
        raise HTTPException(
            status_code=409,
            detail="Load the visit from the EDC before mapping the document.",
        )

    document = fields.document_for_model(parse.get("pages") or [], parse.get("markdown") or "")
    index = anchors.PageIndex(parse.get("items") or [])

    header = mapping.build_header(meta.get("header_rows") or [], index)
    _apply_header_edits(header, header_edits or {})
    confirmed = mapping.header_values(header["groups"])

    started = time.monotonic()
    try:
        async with _read_sem:
            result = await fields.extract_form(document, definition, confirmed,
                                               parse.get("images") or pages or {})
    except fields.ExtractionUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    log.info("visit read for %s in %.1fs (%s value(s), %s page image(s), second read %s)",
             job_id, time.monotonic() - started, len(result["values"]),
             result.get("images", 0), result.get("second_read") or "off")

    payload = {
        "document": _document_meta(job_id, meta),
        "header": header,
        "form": mapping.build_form(definition, result["values"], index),
    }
    mapping.revalidate(payload)
    payload["anchoring"] = _anchoring(meta, index)
    payload["truncated"] = fields.was_truncated(document)
    payload["usage"] = result.get("usage", {})
    payload["reading"] = {"page_images": result.get("images", 0),
                          "primary_read": result.get("primary_read"),
                          "second_read": result.get("second_read")}
    # Forms on the scan that the EDC visit doesn't have: their values have nowhere
    # to go, so the reviewer is told rather than the form quietly disappearing.
    titles = result.get("form_titles")
    payload["missing_forms"] = visit_forms.missing_forms(titles, definition) if titles else []
    if payload["missing_forms"]:
        log.info("forms on %s not in the EDC visit: %s", job_id,
                 ", ".join(f["title"] for f in payload["missing_forms"]))
    return payload


class VisitSaveRequest(BaseModel):
    payload: dict[str, Any]
    # Field key -> {"base64Data": ..., "contentType": ...}: the crop of the page
    # the value was read from, cut client-side where the rendered PDF already is.
    crops: dict[str, dict[str, Any]] = {}
    dry_run: bool = False


def _visit_triple_from_payload(payload: dict[str, Any]) -> Optional[tuple[str, str, str]]:
    form = payload.get("form") or {}
    edc_meta = form.get("edc") or {}
    protocol = edc_meta.get("protocolNo") or (payload.get("header") or {}).get("protocol_no")
    screening = edc_meta.get("screeningNo") or (payload.get("header") or {}).get("subject_no")
    visit = edc_meta.get("visitName") or form.get("visit") or (payload.get("header") or {}).get("visit_name")
    # Header values may be nested in groups after revalidate.
    if not all([protocol, screening, visit]):
        header_vals = {
            field["field_id"]: field.get("value")
            for group in (payload.get("header") or {}).get("groups") or []
            for field in group.get("fields") or []
        }
        protocol = protocol or header_vals.get("protocol_no")
        screening = screening or header_vals.get("subject_no")
        visit = visit or header_vals.get("visit_name")
    if protocol and screening and visit:
        return str(protocol), str(screening), str(visit)
    return None


async def _ensure_visit_definition(meta: dict[str, Any], job_id: str,
                                   payload: dict[str, Any]) -> dict[str, Any]:
    definition = meta.get("visit_definition")
    if definition:
        return definition
    triple = _visit_triple_from_payload(payload)
    if not triple:
        raise HTTPException(
            status_code=409, detail="Load the visit from the EDC before saving."
        )
    protocol, screening, visit_name = triple
    try:
        visit = await edc.get_visit(protocol, screening, visit_name)
    except edc.EdcUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    definition = visit_forms.build_definition(visit, cronos.local_forms())
    meta["visit_definition"] = definition
    await store.put_job(job_id, meta)
    log.info("visit definition rebuilt for %s from %s/%s/%s",
             job_id, protocol, screening, visit_name)
    return definition


def _refuse_unsigned_write() -> None:
    """These older routes write to the EDC with no signature and no duty check. While
    Cronos duties are enforced, only the signed submit (/api/docs/{id}/submit) may."""
    if cronos_auth.enforce_duties():
        raise HTTPException(status_code=410, detail="Submit from the review screen: sending "
                                                    "to the EDC needs your signature and a "
                                                    "Cronos duty.")


@app.post("/api/documents/{job_id}/visit/save")
async def save_visit(job_id: str, request: VisitSaveRequest,
                     http_request: Request) -> dict[str, Any]:
    """Step four: send the reviewed values, and their source crops, to the EDC."""
    username = await _current_user(http_request)
    meta = await _owned_job(job_id, username)
    reviewed = mapping.revalidate(request.payload)
    definition = await _ensure_visit_definition(meta, job_id, reviewed)

    body, warnings = visit_forms.build_save(definition, reviewed.get("form") or {},
                                            request.crops)
    delta = body.pop("_delta", {"changes": [], "skipped": []})

    refused = edc.check_images(body["crfs"])
    if refused:
        raise HTTPException(status_code=400, detail=refused)

    counts = {
        "fields": sum(len(c["fields"]) for c in body["crfs"]),
        "values": sum(1 for c in body["crfs"] for f in c["fields"] if f["value"]),
        "images": sum(len(c["images"]) for c in body["crfs"]),
    }
    log.info("visit save for %s by %s: %s crop(s) received, %s image(s) attached, %s value(s)",
             job_id, username, len(request.crops), counts["images"], counts["values"])
    if request.crops and not counts["images"]:
        log.warning("visit save for %s: crop keys did not match any field: %s",
                    job_id, list(request.crops)[:20])
    counts["unchanged"] = len(delta["skipped"])
    if request.dry_run:
        log.info("visit save for %s: dry run, nothing sent", job_id)
        return {"sent": False, "dry_run": True, "counts": counts, "delta": delta,
                "warnings": warnings, "payload": body}
    raise HTTPException(
        status_code=410,
        detail="Submitting to the EDC needs your electronic signature now. Use Submit to EDC.",
    )


class LocateRequest(BaseModel):
    # Page number -> a data URL of that page rendered as an image. The browser
    # renders them, because the PDF never reaches the server after the parse.
    pages: dict[str, str] = {}
    targets: list[dict[str, Any]] = []


@app.post("/api/documents/{job_id}/locate")
async def locate_fields(job_id: str, request: LocateRequest,
                        http_request: Request) -> dict[str, Any]:
    """Place values on the page (OpenAI vision or Tesseract)."""
    await _owned_job(job_id, await _current_user(http_request))
    if not vision.configured():
        raise HTTPException(
            status_code=503,
            detail=(
                "No box locator is configured on this server. Set "
                "OPENAI_VISION_MODEL in .env, or install Tesseract and set "
                "TESSERACT_CMD to its path."
            ),
        )
    started = time.monotonic()
    dump = _debug_layout_dir()
    if dump:
        try:
            Path(dump).mkdir(parents=True, exist_ok=True)
            (Path(dump) / f"locate_pages-{job_id}.json").write_text(json.dumps(request.pages))
            (Path(dump) / f"locate_targets-{job_id}.json").write_text(json.dumps(request.targets))
        except Exception as exc:
            log.warning("could not dump locate request: %s", exc)
    async with _read_sem:
        found = await vision.locate(request.pages, request.targets)
    log.info("%s locate for %s: %s/%s in %.1fs", vision.model_name(), job_id,
             len(found), len(request.targets), time.monotonic() - started)
    return {"model": vision.model_name(), "located": found,
            "requested": len(request.targets)}


class CrfExport(BaseModel):
    payload: dict[str, Any]
    filename: str = "case-report-form"


def _export_stem(name: str, payload: dict[str, Any]) -> str:
    header = {
        field["field_id"]: field.get("value")
        for group in (payload.get("header") or {}).get("groups") or []
        for field in group.get("fields") or []
    }
    parts = [header.get("protocol_no"), header.get("subject_no"), header.get("visit_name")]
    stem = "-".join(str(p) for p in parts if p) or Path(name or "case-report-form").stem
    return re.sub(r"[\\/:*?\"<>|]+", "", stem).strip() or "case-report-form"


@app.post("/api/exports/crf-pdf")
async def export_crf_pdf(request: CrfExport) -> Response:
    payload = mapping.revalidate(request.payload)
    stem = _export_stem(request.filename, payload)
    try:
        data = build_crf_pdf(payload)
    except Exception as exc:
        log.exception("crf pdf export failed", exc_info=exc)
        raise HTTPException(status_code=500, detail="We couldn't build the PDF.") from exc
    return Response(
        content=data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{stem}.pdf"; '
                f"filename*=UTF-8''{quote(stem)}.pdf"
            )
        },
    )


@app.post("/api/exports/crf-json")
async def export_crf_json(request: CrfExport) -> Response:
    payload = mapping.revalidate(request.payload)
    stem = _export_stem(request.filename, payload)
    data = json.dumps(mapping.for_export(payload), indent=2, ensure_ascii=False)
    return Response(
        content=data,
        media_type="application/json",
        headers={
            "Content-Disposition": (
                f'attachment; filename="{stem}.json"; '
                f"filename*=UTF-8''{quote(stem)}.json"
            )
        },
    )


class Submission(BaseModel):
    form_id: str
    payload: dict[str, Any]


@app.post("/api/cronos/submissions")
async def submit_to_cronos(request: Submission) -> dict[str, Any]:
    _refuse_unsigned_write()
    payload = mapping.revalidate(request.payload)
    try:
        return await cronos.get_connector().submit(
            request.form_id, mapping.for_export(payload)
        )
    except cronos.CronosUnavailable as exc:
        raise HTTPException(
            status_code=502, detail="Cronos didn't accept the submission. Please try again."
        ) from exc


@app.middleware("http")
async def _no_stale_assets(request, call_next):
    """Keep the browser off a cached build of the app outside production.

    The served file and the one on disk drifting apart is indistinguishable from
    a bug in the app itself — an old bundle shows an old flow and nothing says
    why. Railway serves behind a CDN where caching is wanted, so the header only
    goes on locally.
    """
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static/") and path.endswith(".mjs"):
        response.headers["content-type"] = "text/javascript; charset=utf-8"
    if path.startswith("/static/") and not os.getenv("RAILWAY_ENVIRONMENT"):
        response.headers["Cache-Control"] = "no-store, must-revalidate"
    return response


@app.get("/static/vendor/pdf.min.mjs")
async def _pdfjs_lib() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "vendor" / "pdf.min.mjs",
        media_type="text/javascript",
    )


@app.get("/static/vendor/pdf.worker.min.mjs")
async def _pdfjs_worker() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "vendor" / "pdf.worker.min.mjs",
        media_type="text/javascript",
    )


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    production = auth.is_production() or bool(os.getenv("RAILWAY_ENVIRONMENT"))
    workers = max(1, int(os.getenv("WEB_CONCURRENCY") or (2 if production else 1)))
    uvicorn.run(
        "app:app",
        host="0.0.0.0",
        port=port,
        reload=not production and workers == 1,
        workers=workers if not (not production and workers == 1) else None,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
