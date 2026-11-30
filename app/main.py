"""
FastAPI Application Gateway & Web Interface
Enterprise Voice & Text-Controlled AI Appointment & Support Agent

Features:
- FastAPI gateway with lifespan management (DB initialization and shared Agent).
- Security middleware: CORS restricted to localhost, secure headers (nosniff, DENY, strict-origin).
- Global exception handler shielding stack traces.
- POST /chat with Pydantic validation, sliding window rate limiter, prompt injection defense,
  verification lockout tracking, and booking summary extraction.
- Public slot inspection endpoint (GET /slots/{date}) and health check (GET /health).
- Protected admin endpoints (GET /admin/*) via X-Admin-Password or Basic Auth with PII masking.
- Static file serving for pure HTML/CSS/JS web UI.
"""

import base64
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware

from app.agent import Agent
from app.database import (
    create_security_event,
    get_admin_stats,
    get_all_appointments,
    get_call_logs,
    get_db,
    get_security_events,
    get_utc_now,
    init_db,
)
from app.schemas import ChatRequest, ChatResponse, HealthResponse, UUID4_PATTERN

logger = logging.getLogger("app.main")
from app.security import (
    detect_prompt_injection,
    rate_limiter,
    verification_lockout,
    verify_admin,
)
from app.tools import (
    GENERIC_MISMATCH_MSG,
    check_available_slots,
    get_now_pkt,
    mask_email,
    mask_phone,
)

# Voice pipeline — module-level imports so tests can monkeypatch app.main.*
from app.voice import synthesize_speech, transcribe_audio, validate_audio_upload
from app.agent import mask_pii_in_text as _mask_pii  # alias to avoid name clash
from app.database import create_call_log


# ==============================================================================
# Application Lifespan
# ==============================================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize database and instantiate shared Agent instance on startup."""
    init_db()
    app.state.agent = Agent()
    yield


# ==============================================================================
# FastAPI App Initialization
# ==============================================================================
app = FastAPI(
    title="AI Appointment & Support Agent",
    version="1.0.0",
    description="Enterprise Voice & Text-Controlled AI Appointment & Support Agent Gateway",
    lifespan=lifespan,
)


# ==============================================================================
# Security Middleware & Headers
# ==============================================================================
# CORS restricted to localhost origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost",
        "http://localhost:8000",
        "http://127.0.0.1",
        "http://127.0.0.1:8000",
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Enforces standard security headers on every response."""

    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response


app.add_middleware(SecurityHeadersMiddleware)


# ==============================================================================
# Global Exception Handler (Zero Stack Trace Leakage)
# ==============================================================================
@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Catch-all unhandled exception handler that never leaks stack traces."""
    logger.exception(f"Unhandled exception on {request.method} {request.url.path}: {exc}")
    # Capture client IP
    client_ip = request.client.host if request.client else "127.0.0.1"
    try:
        create_security_event(
            event_type="invalid_input",
            ip=client_ip,
            detail=f"Unhandled internal server exception: {type(exc).__name__}",
        )
    except Exception:
        pass

    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal server error. Please try again later."},
    )


# ==============================================================================
# Shared Security & Verification Helpers
# ==============================================================================
MODIFYING_KEYWORDS = ("cancel", "reschedule", "mansookh", "badal", "change")


def check_verification_lockout(session_id: str, client_ip: str, message: str) -> Optional[str]:
    """
    Check if session/IP is locked out for appointment modification requests.
    Returns lockout reply text if blocked, or None if allowed.
    """
    is_locked, lockout_retry = verification_lockout.is_locked(session_id, client_ip)
    if is_locked:
        msg_lower = message.lower()
        if any(kw in msg_lower for kw in MODIFYING_KEYWORDS):
            return (
                "Verification is temporarily locked due to multiple failed attempts. "
                f"Please try again in {lockout_retry} seconds or contact our team directly."
            )
    return None


def handle_verification_outcome(session_id: str, client_ip: str, reply: str) -> None:
    """Record verification failure if agent reply contains generic mismatch message."""
    if GENERIC_MISMATCH_MSG in reply:
        verification_lockout.record_failure(session_id, client_ip)


def _resolve_session_id(session_id: Optional[str]) -> str:
    """Validate incoming session_id as UUID4; generate a fresh UUID4 if missing or invalid."""
    if session_id:
        clean = str(session_id).strip().lower()
        if UUID4_PATTERN.match(clean):
            return clean
    return str(uuid.uuid4())


# ==============================================================================
# Dependency Injection Providers
# ==============================================================================
def get_agent(request: Request) -> Agent:
    """Dependency provider for Agent instance (supports test overriding)."""
    return request.app.state.agent


def require_admin(
    request: Request,
    x_admin_password: Optional[str] = Header(None, alias="X-Admin-Password"),
    authorization: Optional[str] = Header(None),
) -> bool:
    """
    Authenticate admin requests via X-Admin-Password header or HTTP Basic Auth.
    """
    client_ip = request.client.host if request.client else "127.0.0.1"
    provided_password = x_admin_password

    # Fallback to HTTP Basic Auth if header absent
    if not provided_password and authorization and authorization.startswith("Basic "):
        try:
            encoded_creds = authorization.split(" ", 1)[1]
            decoded = base64.b64decode(encoded_creds).decode("utf-8")
            if ":" in decoded:
                _, provided_password = decoded.split(":", 1)
        except Exception:
            provided_password = None

    if not verify_admin(provided_password, client_ip):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Unauthorized: invalid or missing admin credentials.",
            headers={"WWW-Authenticate": "Basic"},
        )
    return True


# ==============================================================================
# Public API Routes
# ==============================================================================
@app.get("/health", response_model=HealthResponse)
async def health_check():
    """Service health inspection endpoint."""
    return HealthResponse(
        status="healthy",
        database="connected",
        timestamp=get_utc_now(),
    )


@app.get("/slots/{date}")
async def get_slots(date: str):
    """Public endpoint to inspect available appointment slots for a given date."""
    result = check_available_slots(date)
    return result


@app.post("/chat", response_model=ChatResponse)
async def chat_endpoint(
    request_data: ChatRequest,
    request: Request,
    agent: Agent = Depends(get_agent),
):
    """
    Core conversational endpoint:
    1. Extracts client IP and ensures valid session_id (generates UUID4 if omitted).
    2. Rate limits requests (max 20/min per IP, 30/min per session).
    3. Blocks prompt injection attacks with polite refusal.
    4. Evaluates verification lockout for appointment modification attempts.
    5. Dispatches dialogue to Agent brain in threadpool.
    6. Extracts confirmation card payload if a booking occurred.
    """
    client_ip = request.client.host if request.client else "127.0.0.1"
    session_id = request_data.session_id or str(uuid.uuid4())

    # 1. Sliding Window Rate Limiting
    is_allowed, retry_after = rate_limiter.check_rate_limit(client_ip, session_id)
    if not is_allowed:
        try:
            create_security_event(
                event_type="rate_limited",
                session_id=session_id,
                ip=client_ip,
                detail=f"Rate limit exceeded (retry after {retry_after}s)",
            )
        except Exception:
            pass
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"detail": "Too many requests. Please slow down."},
            headers={"Retry-After": str(retry_after)},
        )

    # 2. Prompt Injection Defense
    if detect_prompt_injection(request_data.message):
        refusal = (
            "I can only assist with scheduling appointments and software service inquiries. "
            "How may I help you with our services today?"
        )
        try:
            create_security_event(
                event_type="prompt_injection",
                session_id=session_id,
                ip=client_ip,
                detail=_mask_pii(f"Blocked prompt injection: {request_data.message[:100]}"),
            )
        except Exception:
            pass
        try:
            create_call_log(
                session_id=session_id,
                interaction_type="text",
                transcript=_mask_pii(f"User: {request_data.message}\nAssistant: {refusal}"),
                summary="Prompt injection blocked",
                escalated=0,
            )
        except Exception:
            pass
        return ChatResponse(
            session_id=session_id,
            reply=refusal,
            escalated=False,
            booking=None,
        )

    # 3. Verification Lockout Evaluation
    lockout_reply = check_verification_lockout(session_id, client_ip, request_data.message)
    if lockout_reply:
        return ChatResponse(
            session_id=session_id,
            reply=lockout_reply,
            escalated=True,
            booking=None,
        )

    # 4. Agent Execution in Threadpool
    result: Dict[str, Any] = await run_in_threadpool(
        agent.handle_message,
        session_id,
        request_data.message,
        "text",
    )

    # 5. Verification Lockout Tracking Hook
    handle_verification_outcome(session_id, client_ip, result.get("reply", ""))

    # 6. Extract Booking Summary
    booking_payload = result.get("booking")

    return ChatResponse(
        session_id=session_id,
        reply=result["reply"],
        escalated=result["escalated"],
        booking=booking_payload,
    )


# ==============================================================================
# Protected Admin Routes
# ==============================================================================
@app.get("/admin/appointments", dependencies=[Depends(require_admin)])
async def admin_get_appointments():
    """Retrieve all appointments with PII masking."""
    rows = get_all_appointments(limit=200)
    masked_appointments = []
    for r in rows:
        item = dict(r)
        item["customer_phone"] = mask_phone(item["customer_phone"])
        item["customer_email"] = mask_email(item["customer_email"])
        masked_appointments.append(item)
    return masked_appointments


@app.get("/admin/logs", dependencies=[Depends(require_admin)])
async def admin_get_logs():
    """Retrieve recent call/chat interaction logs."""
    return get_call_logs(limit=100)


@app.get("/admin/security-events", dependencies=[Depends(require_admin)])
async def admin_get_security_events():
    """Retrieve recent security audit logs."""
    return get_security_events(limit=100)


@app.get("/admin/stats", dependencies=[Depends(require_admin)])
async def admin_get_stats():
    """Retrieve aggregate operational metrics."""
    now_pkt = get_now_pkt()
    today_str = now_pkt.strftime("%Y-%m-%d")
    stats = get_admin_stats(today_date=today_str)
    return stats


# ==============================================================================
# Static Files & Frontend Mount
# ==============================================================================
static_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/", response_class=FileResponse)
async def serve_index():
    """Serve pure HTML/CSS/JS web UI."""
    index_file = os.path.join(static_dir, "index.html")
    if os.path.exists(index_file):
        return FileResponse(index_file)
    return JSONResponse({"message": "Frontend static file not found."})



# ==============================================================================
# Voice Rate Limiter (separate bucket: 10 req/min per IP, stricter than /chat)
# ==============================================================================
from app.security import SlidingWindowRateLimiter as _SWRL

voice_rate_limiter = _SWRL(ip_limit=10, session_limit=100, window_seconds=60.0)


# ==============================================================================
# Voice Chat Endpoint
# ==============================================================================
@app.post("/voice-chat")
async def voice_chat_endpoint(
    request: Request,
    audio: UploadFile = File(...),
    session_id: Optional[str] = Form(None),
    agent: Agent = Depends(get_agent),
):
    """
    Voice pipeline endpoint:
    1. Rate limit (10/min per IP, separate bucket from /chat).
    2. Read upload in chunks, abort early if > 10 MB.
    3. Validate audio (extension, content-type, magic bytes).
    4. STT via Groq Whisper (run_in_threadpool).
    5. Prompt injection check on transcript.
    6. Agent.handle_message (run_in_threadpool, interaction_type="voice").
    7. TTS via Edge-TTS synthesize_speech.
    8. Return JSON with transcript, reply, audio_base64, timing breakdown.
    """
    from app.database import create_call_log, create_security_event

    t_start = time.perf_counter()
    client_ip = request.client.host if request.client else "127.0.0.1"
    sid = _resolve_session_id(session_id)

    # 1. Voice-specific rate limit
    is_allowed, retry_after = voice_rate_limiter.check_rate_limit(client_ip)
    if not is_allowed:
        try:
            create_security_event(
                event_type="rate_limited",
                session_id=sid,
                ip=client_ip,
                detail=f"Voice rate limit exceeded (retry after {retry_after}s)",
            )
        except Exception:
            pass
        return JSONResponse(
            status_code=429,
            content={"detail": "Too many voice requests. Please slow down."},
            headers={"Retry-After": str(retry_after)},
        )

    # 2. Read upload in chunks, abort if > 10 MB
    MAX_BYTES = 10 * 1024 * 1024
    CHUNK_SIZE = 1024 * 1024
    chunks = []
    total = 0
    while True:
        chunk = await audio.read(CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_BYTES:
            return JSONResponse(
                status_code=400,
                content={"detail": "Audio file is too large. Maximum allowed size is 10 MB."},
            )
        chunks.append(chunk)
    audio_bytes = b"".join(chunks)

    # 3. Validate audio
    try:
        validate_audio_upload(
            audio_bytes,
            audio.filename or "audio.webm",
            content_type=audio.content_type,
        )
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})

    # 4. STT transcription (synchronous Groq call → threadpool)
    t_stt_start = time.perf_counter()
    try:
        transcript: str = await run_in_threadpool(
            transcribe_audio,
            audio_bytes,
            audio.filename or "audio.webm",
        )
    except ValueError as e:
        return JSONResponse(status_code=422, content={"detail": str(e)})
    except Exception as e:
        logger.error(f"Upstream STT error during transcription: {e}", exc_info=True)
        return JSONResponse(
            status_code=502,
            content={"detail": "Speech-to-text service is temporarily unavailable. Please try again later."},
        )
    stt_ms = int((time.perf_counter() - t_stt_start) * 1000)

    # 5. Prompt injection check on transcript
    if detect_prompt_injection(transcript):
        refusal = (
            "I can only assist with scheduling appointments and software service inquiries. "
            "How may I help you with our services today?"
        )
        try:
            create_security_event(
                event_type="prompt_injection",
                session_id=sid,
                ip=client_ip,
                detail=_mask_pii(f"Voice injection blocked: {transcript[:100]}"),
            )
        except Exception:
            pass
        # Log call even for blocked voice messages
        try:
            create_call_log(
                session_id=sid,
                interaction_type="voice",
                transcript=_mask_pii(f"User: {transcript}\nAssistant: {refusal}"),
                summary="Voice prompt injection blocked",
                escalated=0,
            )
        except Exception:
            pass
        # Still synthesize TTS for the refusal
        t_tts_s = time.perf_counter()
        tts_audio = await synthesize_speech(refusal)
        tts_ms = int((time.perf_counter() - t_tts_s) * 1000)
        audio_b64 = base64.b64encode(tts_audio).decode() if tts_audio else ""
        return JSONResponse(content={
            "session_id": sid,
            "transcript": transcript,
            "reply": refusal,
            "audio_base64": audio_b64,
            "audio_mime": "audio/mpeg",
            "escalated": False,
            "tool_calls": [],
            "booking": None,
            "stt_ms": stt_ms,
            "llm_ms": 0,
            "tts_ms": tts_ms,
            "latency_ms": int((time.perf_counter() - t_start) * 1000),
        })

    # 5b. Shared Verification Lockout Check
    lockout_reply = check_verification_lockout(sid, client_ip, transcript)
    if lockout_reply:
        t_tts_s = time.perf_counter()
        tts_audio = await synthesize_speech(lockout_reply)
        tts_ms = int((time.perf_counter() - t_tts_s) * 1000)
        audio_b64 = base64.b64encode(tts_audio).decode() if tts_audio else ""
        return JSONResponse(content={
            "session_id": sid,
            "transcript": transcript,
            "reply": lockout_reply,
            "audio_base64": audio_b64,
            "audio_mime": "audio/mpeg",
            "escalated": True,
            "tool_calls": [],
            "booking": None,
            "stt_ms": stt_ms,
            "llm_ms": 0,
            "tts_ms": tts_ms,
            "latency_ms": int((time.perf_counter() - t_start) * 1000),
        })

    # 6. Agent execution (synchronous → threadpool)
    t_llm_start = time.perf_counter()
    result: Dict[str, Any] = await run_in_threadpool(
        agent.handle_message,
        sid,
        transcript,
        "voice",
    )
    llm_ms = int((time.perf_counter() - t_llm_start) * 1000)

    reply_text = result.get("reply", "")

    # Verification Lockout Tracking Hook
    handle_verification_outcome(sid, client_ip, reply_text)

    # 7. TTS synthesis
    t_tts_start = time.perf_counter()
    tts_audio = await synthesize_speech(reply_text)
    tts_ms = int((time.perf_counter() - t_tts_start) * 1000)
    audio_b64 = base64.b64encode(tts_audio).decode() if tts_audio else ""

    total_ms = int((time.perf_counter() - t_start) * 1000)

    return JSONResponse(content={
        "session_id": sid,
        "transcript": transcript,
        "reply": reply_text,
        "audio_base64": audio_b64,
        "audio_mime": "audio/mpeg",
        "escalated": result.get("escalated", False),
        "tool_calls": result.get("tool_calls", []),
        "booking": result.get("booking"),
        "stt_ms": stt_ms,
        "llm_ms": llm_ms,
        "tts_ms": tts_ms,
        "latency_ms": total_ms,
    })
