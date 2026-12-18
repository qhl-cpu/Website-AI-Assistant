import asyncio
from contextlib import asynccontextmanager, suppress
import logging
import math

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.admin.knowledge import router as knowledge_admin_router, require_admin
from app.admin.inquiries import router as inquiries_admin_router
from app.admin.analytics import router as analytics_admin_router
from app.core.config import (
    ALLOWED_ORIGINS,
    CHAT_IP_DAILY_REQUESTS,
    CHAT_IP_DAILY_WINDOW_SECONDS,
    CHAT_IP_SUSTAINED_REQUESTS,
    CHAT_IP_SUSTAINED_WINDOW_SECONDS,
    CHAT_RATE_LIMIT_ENABLED,
    CHAT_VISITOR_BURST_REQUESTS,
    CHAT_VISITOR_BURST_WINDOW_SECONDS,
    CHAT_VISITOR_DAILY_REQUESTS,
    CHAT_VISITOR_DAILY_WINDOW_SECONDS,
    CHAT_VISITOR_SUSTAINED_REQUESTS,
    CHAT_VISITOR_SUSTAINED_WINDOW_SECONDS,
    ENABLE_DIAGNOSTIC_ENDPOINTS,
    IS_PRODUCTION,
    TRUST_X_FORWARDED_FOR,
)
from app.internal.router import (
    router as internal_router, require_staff, current_internal_knowledge_version,
)
from app.knowledge.index import knowledge_version, require_knowledge_indexes
from app.portal import router as portal_router
from app.schemas import (
    ChatRequest,
    ChatResponse,
    FollowUpRequest,
    FollowUpResponse,
    SearchRequest,
    SearchResponse,
)
from app.services.rag_service import answer_question, debug_search
from app.services import chat_analytics
from app.services.follow_up_service import save_follow_up, list_follow_ups
from app.services.inquiry_email_service import deliver_pending_notifications, notification_worker
from app.services.rate_limiter import (
    InMemorySlidingWindowRateLimiter,
    RateLimitRule,
)
from app.services.vector_store import get_collection_point_count, get_qdrant_client


logger = logging.getLogger(__name__)


chat_rate_limiter = InMemorySlidingWindowRateLimiter(
    visitor_rules=(
        RateLimitRule(
            "burst",
            CHAT_VISITOR_BURST_REQUESTS,
            CHAT_VISITOR_BURST_WINDOW_SECONDS,
        ),
        RateLimitRule(
            "sustained",
            CHAT_VISITOR_SUSTAINED_REQUESTS,
            CHAT_VISITOR_SUSTAINED_WINDOW_SECONDS,
        ),
        RateLimitRule(
            "daily",
            CHAT_VISITOR_DAILY_REQUESTS,
            CHAT_VISITOR_DAILY_WINDOW_SECONDS,
        ),
    ),
    ip_rules=(
        RateLimitRule(
            "sustained",
            CHAT_IP_SUSTAINED_REQUESTS,
            CHAT_IP_SUSTAINED_WINDOW_SECONDS,
        ),
        RateLimitRule(
            "daily",
            CHAT_IP_DAILY_REQUESTS,
            CHAT_IP_DAILY_WINDOW_SECONDS,
        ),
    ),
    enabled=CHAT_RATE_LIMIT_ENABLED,
)

follow_up_rate_limiter = InMemorySlidingWindowRateLimiter(
    visitor_rules=(RateLimitRule("submission", 3, 600),),
    ip_rules=(RateLimitRule("submission", 20, 600),),
    enabled=CHAT_RATE_LIMIT_ENABLED,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    workers = (
        asyncio.create_task(notification_worker()),
        asyncio.create_task(chat_analytics.retention_worker()),
    )
    try:
        yield
    finally:
        for worker in workers:
            worker.cancel()
        for worker in workers:
            with suppress(asyncio.CancelledError):
                await worker
        if chat_analytics.document_store is not None:
            await asyncio.to_thread(chat_analytics.document_store.close)


app = FastAPI(
    title="Vancouver Laser RAG Assistant API",
    version="0.1.0",
    docs_url=None if IS_PRODUCTION else "/docs",
    redoc_url=None if IS_PRODUCTION else "/redoc",
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
    lifespan=lifespan,
)

app.include_router(knowledge_admin_router)
app.include_router(inquiries_admin_router)
app.include_router(analytics_admin_router)
app.include_router(internal_router)
app.include_router(portal_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["POST", "GET", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)


def require_diagnostic_endpoints() -> None:
    if not ENABLE_DIAGNOSTIC_ENDPOINTS:
        raise HTTPException(status_code=404, detail="Not found.")


@app.get("/")
def root():
    return {
        "message": "Vancouver Laser RAG Assistant API is running."
    }


@app.get("/health")
def health_check():
    return {
        "status": "ok"
    }


@app.get("/ready")
def readiness_check():
    """
    Confirm that Qdrant is reachable and supports the application's filters.
    """
    try:
        require_knowledge_indexes(get_qdrant_client())

    except Exception:
        logger.exception("Readiness check failed")

        raise HTTPException(
            status_code=503,
            detail="Service is not ready.",
        ) from None

    return {
        "status": "ready"
    }


def current_knowledge_version() -> str:
    return knowledge_version(get_qdrant_client())


@app.get("/knowledge/version")
def knowledge_revision():
    try:
        version = current_knowledge_version()
    except Exception:
        logger.exception("Could not read knowledge version")
        raise HTTPException(503, "Knowledge is temporarily unavailable.") from None
    return JSONResponse({"knowledge_version": version}, headers={"Cache-Control": "no-store"})


@app.get(
    "/stats",
    dependencies=[Depends(require_diagnostic_endpoints)],
    include_in_schema=ENABLE_DIAGNOSTIC_ENDPOINTS,
)
def stats():
    """
    Check how many embedded chunks are stored in Qdrant.
    """
    return {
        "embedded_chunks_loaded": get_collection_point_count()
    }


@app.post(
    "/search",
    response_model=SearchResponse,
    dependencies=[Depends(require_diagnostic_endpoints)],
    include_in_schema=ENABLE_DIAGNOSTIC_ENDPOINTS,
)
def search(request: SearchRequest):
    """
    Debug endpoint for retrieval only.
    This does not call the chat model.
    """
    try:
        results = debug_search(
            query=request.query,
            top_k=request.top_k,
        )

        return {
            "results": results
        }

    except Exception:
        logger.exception("Search request failed")

        raise HTTPException(
            status_code=500,
            detail="Search is temporarily unavailable.",
        ) from None


@app.post(
    "/chat",
    response_model=ChatResponse,
    responses={429: {"description": "Chat rate limit exceeded."}},
)
def chat(request: ChatRequest, http_request: Request, background_tasks: BackgroundTasks):
    return run_chat(request, http_request, background_tasks=background_tasks)


@app.post("/follow-ups", response_model=FollowUpResponse)
def submit_follow_up(request: FollowUpRequest, http_request: Request, background_tasks: BackgroundTasks):
    client_ip = get_client_ip(http_request)
    result = follow_up_rate_limiter.check(f"{client_ip}:{request.session_id}", client_ip)
    if not result.allowed:
        raise HTTPException(
            429, "Please wait before submitting again.",
            headers={"Retry-After": str(max(1, math.ceil(result.retry_after_seconds)))},
        )
    try:
        save_follow_up(request)
    except Exception:
        logger.error("Follow-up storage unavailable")
        raise HTTPException(503, "Your details could not be saved. Please try again.") from None
    background_tasks.add_task(deliver_pending_notifications, session_id=request.session_id, limit=1)
    return JSONResponse({"saved": True}, headers={"Cache-Control": "no-store"})


@app.get("/admin/follow-ups", dependencies=[Depends(require_admin)], include_in_schema=False)
def follow_up_records(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
):
    try:
        records = list_follow_ups(limit, offset)
    except Exception:
        logger.error("Follow-up storage unavailable")
        raise HTTPException(503, "Follow-up records are temporarily unavailable.") from None
    return JSONResponse({"follow_ups": records}, headers={"Cache-Control": "no-store"})


@app.post("/internal/chat", response_model=ChatResponse, dependencies=[Depends(require_staff)])
def internal_chat(request: ChatRequest, http_request: Request):
    result = run_chat(request, http_request, internal=True)
    if isinstance(result, JSONResponse):
        result.headers["Cache-Control"] = "no-store"
        return result
    return JSONResponse(result.model_dump(), headers={"Cache-Control": "no-store"})


def run_chat(
    request: ChatRequest, http_request: Request, *, internal: bool = False,
    background_tasks: BackgroundTasks | None = None,
):
    """Handle a validated chat request and enforce visitor and IP limits.

    Args:
        request: ChatRequest validated by FastAPI, including a question,
            optional session ID, and bounded conversation history.
        http_request: HTTP request used to resolve the visitor's client IP.

    Returns:
        ChatResponse containing answer text, sources, and inline links. Returns
        a JSONResponse with status 429 and retry timing when a limit is reached.

    Raises:
        HTTPException: Status 500 when answer generation or response validation
            fails inside the endpoint's error handler.

    Notes:
        Requires configured model and vector services for accepted requests.
        Updates the in-memory rate limiter, calls the answer service, and logs
        failures before returning the public error message.
    """
    client_ip = get_client_ip(http_request)
    if internal:
        client_ip = "internal:" + client_ip
    visitor_id = f"{client_ip}:{request.session_id or 'anonymous'}"
    rate_limit = chat_rate_limiter.check(visitor_id, client_ip)

    if not rate_limit.allowed:
        retry_after = max(1, math.ceil(rate_limit.retry_after_seconds))
        is_daily_limit = bool(
            rate_limit.rule_name
            and rate_limit.rule_name.endswith("_daily")
        )
        detail = (
            "You've reached the daily chat limit. Please try again later "
            "or contact the clinic directly."
            if is_daily_limit
            else "You're sending messages a little quickly. Please wait "
            "before trying again."
        )

        return JSONResponse(
            status_code=429,
            content={
                "detail": detail,
                "retry_after_seconds": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )

    analytics_id = request.analytics_id if not internal and background_tasks is not None else None
    analytics_day = chat_analytics.today() if analytics_id is not None else None
    try:
        get_version = current_internal_knowledge_version if internal else current_knowledge_version
        version = get_version()
        history = [message.model_dump() for message in request.history]
        history_reset = request.knowledge_version != version
        if history_reset:
            history = []

        # Do not return a stale answer if an administrator publishes a change
        # during retrieval or generation. Retry once against the new knowledge.
        for _ in range(2):
            options = {"internal": True} if internal else {}
            if not internal and request.contact_status != "available":
                options["contact_status"] = request.contact_status
            if not internal and not history_reset and history and request.follow_up_offered:
                options["follow_up_offered"] = True
            if analytics_id is not None:
                options["collect_analytics"] = True
            result = answer_question(request.message, history=history, **options)
            latest_version = get_version()
            if latest_version == version:
                analytics_topics = result.pop("analytics_topics", ())
                response = ChatResponse(
                    **result, knowledge_version=version, history_reset=history_reset,
                )
                if analytics_id is not None and analytics_topics:
                    background_tasks.add_task(chat_analytics.record_turn, analytics_id, analytics_day, analytics_topics)
                return response
            version = latest_version
            history = []
            history_reset = True

        raise HTTPException(503, "Knowledge is being updated. Please try again shortly.")

    except HTTPException:
        raise
    except Exception:
        logger.exception("Chat request failed")

        raise HTTPException(
            status_code=500,
            detail="The assistant is temporarily unavailable.",
        ) from None
    
@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)


def get_client_ip(request: Request) -> str:
    if TRUST_X_FORWARDED_FOR:
        forwarded_for = request.headers.get("x-forwarded-for")

        if forwarded_for:
            # Use the address appended by the trusted ingress rather than a
            # potentially spoofed left-most value supplied by the client.
            candidate = forwarded_for.rsplit(",", maxsplit=1)[-1].strip()

            if candidate:
                return candidate

    if request.client and request.client.host:
        return request.client.host

    return "unknown"
