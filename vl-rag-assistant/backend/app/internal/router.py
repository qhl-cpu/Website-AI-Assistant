"""Staff-only access and an isolated, additive knowledge library."""

import hashlib
import logging
import secrets
from pathlib import Path
from urllib.parse import unquote
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from app.admin.knowledge import PageInput, knowledge_page
from app.core.config import (
    INTERNAL_KNOWLEDGE_ADMIN_TOKEN,
    INTERNAL_QDRANT_COLLECTION_NAME,
    INTERNAL_STAFF_TOKEN,
    KNOWLEDGE_ADMIN_TOKEN,
    QDRANT_COLLECTION_NAME,
)
from app.knowledge.index import KnowledgeIndexesRequired, knowledge_version, require_knowledge_indexes
from app.knowledge.managed_content import ContentError, MAX_UPLOAD_BYTES
from app.services import knowledge_service as knowledge
from app.services.vector_store import get_qdrant_client

router = APIRouter(include_in_schema=False)
logger = logging.getLogger(__name__)
NO_STORE = {"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"}
ADMIN = "/admin/internal/knowledge"


def require_internal_storage():
    if not INTERNAL_QDRANT_COLLECTION_NAME:
        raise HTTPException(404, "Not found.")
    if INTERNAL_QDRANT_COLLECTION_NAME == QDRANT_COLLECTION_NAME:
        raise HTTPException(503, "Internal knowledge must use a separate collection.")
    tokens = [value for value in (
        KNOWLEDGE_ADMIN_TOKEN, INTERNAL_STAFF_TOKEN, INTERNAL_KNOWLEDGE_ADMIN_TOKEN,
    ) if value]
    if len(set(tokens)) != len(tokens):
        raise HTTPException(503, "Public admin, internal admin and staff tokens must be different.")


def require_staff_enabled():
    require_internal_storage()
    if not INTERNAL_STAFF_TOKEN:
        raise HTTPException(404, "Not found.")


def require_internal_admin_enabled():
    require_internal_storage()
    if not INTERNAL_KNOWLEDGE_ADMIN_TOKEN:
        raise HTTPException(404, "Not found.")


def require_staff(authorization: str = Header(default="")):
    require_staff_enabled()
    if not secrets.compare_digest(authorization.encode(), f"Bearer {INTERNAL_STAFF_TOKEN}".encode()):
        raise HTTPException(401, "Enter the employee access token.")


def require_internal_admin(authorization: str = Header(default="")):
    require_internal_admin_enabled()
    expected = f"Bearer {INTERNAL_KNOWLEDGE_ADMIN_TOKEN}".encode()
    if not secrets.compare_digest(authorization.encode(), expected):
        raise HTTPException(401, "Enter the internal administrator access token.")


def current_internal_knowledge_version() -> str:
    client = get_qdrant_client()
    versions = [
        knowledge_version(client),
        knowledge_version(client, collection_name=INTERNAL_QDRANT_COLLECTION_NAME),
    ]
    return hashlib.sha256("/".join(versions).encode()).hexdigest()


@router.get("/internal", dependencies=[Depends(require_staff_enabled)])
def staff_page():
    nonce = secrets.token_urlsafe(24)
    return HTMLResponse(
        Path(__file__).with_name("staff.html").read_text().replace("__CSP_NONCE__", nonce),
        headers={
            **NO_STORE,
            "Content-Security-Policy": (
                f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
                "connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"
            ),
            "Referrer-Policy": "no-referrer",
        },
    )


@router.get("/internal/knowledge/version", dependencies=[Depends(require_staff)])
def internal_version():
    try:
        return JSONResponse({"knowledge_version": current_internal_knowledge_version()}, headers=NO_STORE)
    except Exception:
        logger.exception("Could not read internal knowledge version")
        raise HTTPException(503, "Internal knowledge is temporarily unavailable.") from None


@router.get(ADMIN, dependencies=[Depends(require_internal_admin_enabled)])
def internal_admin_page():
    return knowledge_page(internal=True)


@router.get(ADMIN + "/sources", dependencies=[Depends(require_internal_admin)])
def internal_sources():
    try:
        client = get_qdrant_client()
        public = [
            {**row, "id": "public:" + row["id"], "scope": "public", "read_only": True}
            for row in knowledge.list_sources(client)
        ]
        internal = [
            {**row, "scope": "internal", "read_only": False}
            for row in knowledge.list_sources(client, collection_name=INTERNAL_QDRANT_COLLECTION_NAME)
        ]
        return JSONResponse({"sources": public + internal}, headers=NO_STORE)
    except Exception:
        logger.exception("Could not list internal knowledge")
        raise HTTPException(502, "Could not load the knowledge list.") from None


def run_internal_change(operation, *args):
    if not knowledge.mutation_lock.acquire(blocking=False):
        raise HTTPException(409, "Another knowledge change is in progress. Try again shortly.")
    try:
        client = get_qdrant_client()
        require_knowledge_indexes(client, collection_name=INTERNAL_QDRANT_COLLECTION_NAME)
        warning = operation(client, *args, collection_name=INTERNAL_QDRANT_COLLECTION_NAME)
        return JSONResponse({"warning": warning}, headers=NO_STORE)
    except KnowledgeIndexesRequired as error:
        raise HTTPException(503, f"{error}. Run python -m scripts.setup_internal_knowledge --apply.") from error
    except ContentError as error:
        raise HTTPException(422, str(error)) from error
    except Exception:
        logger.exception("Internal knowledge change failed")
        raise HTTPException(502, "The change could not be confirmed. Reload the list before retrying.") from None
    finally:
        knowledge.mutation_lock.release()


@router.post(ADMIN + "/pages", dependencies=[Depends(require_internal_admin)])
def add_internal_page(body: PageInput):
    return run_internal_change(knowledge.add_page, body.url)


def refresh_one(client, key, *, collection_name):
    records, ids = knowledge.catalog(client, collection_name=collection_name)
    return knowledge.update_page(client, key, records, ids, collection_name=collection_name)


@router.post(ADMIN + "/sources/{key}/refresh", dependencies=[Depends(require_internal_admin)])
def refresh_internal_page(key: UUID):
    return run_internal_change(refresh_one, str(key))


@router.post(ADMIN + "/files", dependencies=[Depends(require_internal_admin)])
async def upload_internal_file(
    request: Request,
    key: UUID | None = None,
    x_knowledge_filename: str = Header(default=""),
):
    if not x_knowledge_filename or len(x_knowledge_filename) > 2048:
        raise HTTPException(422, "A valid filename is required.")
    body = bytearray()
    async for part in request.stream():
        if len(body) + len(part) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "Files must be 10 MB or smaller.")
        body.extend(part)
    return await run_in_threadpool(
        run_internal_change, knowledge.upload_file, unquote(x_knowledge_filename), bytes(body),
        str(key) if key else None,
    )


def remove_one(client, key, *, collection_name):
    records, ids = knowledge.catalog(client, collection_name=collection_name)
    return knowledge.remove_source(client, key, records, ids, collection_name=collection_name)


@router.delete(ADMIN + "/sources/{key}", dependencies=[Depends(require_internal_admin)])
def remove_internal_source(key: UUID):
    return run_internal_change(remove_one, str(key))
