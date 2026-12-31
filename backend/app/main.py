import asyncio
from base64 import b64encode
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from hmac import compare_digest
from ipaddress import ip_address
from re import fullmatch
import os
import shutil
import subprocess

import httpx
from urllib.parse import urlsplit
from time import perf_counter
from uuid import UUID

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from .config import get_settings
from .schemas import AgentRequest, CallRequest, ConsentUpdateRequest, ConversationRequest, ConversationResponse, HouseholdMemoryDeleteRequest, HouseholdMemoryWriteRequest, HouseholdNotificationReadRequest, HouseholdTaskCreateRequest, HouseholdTaskStatusRequest, LocationContext, VoiceTurnResponse
from .orchestrator import AgentContext, Orchestrator
from .rate_limit import HostedDemoRateLimiter, InMemoryRateLimiter
from .telephony import HmacWebhookVerifier
from .observability import emit_event, get_correlation_id, metrics_snapshot, record_request, set_correlation_id
from .telephony_voice import SarvamTelephonySpeechProvider
from .provider_adapters import ExotelTelephonyProvider, SarvamRealtimeSTTSession, SarvamRealtimeTTSProvider
from .voice import VoiceGateway
from .voice_bridge import run_exotel_realtime_session, run_exotel_session
from .webhook_events import InMemoryWebhookEventStore, derive_event_id, record_supabase_webhook_event
from .supabase_store import record_conversation_metadata
from .domain import Consent, ConsentType, Task, TaskStatus
from .supabase_repositories import SupabaseCallRepository, SupabaseConsentRepository, SupabaseMemoryRepository, SupabaseReminderRepository, SupabaseRepositoryError, SupabaseTaskRepository
from .scheme_catalog import get_scheme, list_schemes
from .local_ocr import LocalOCRError, extract_local_ocr


settings = get_settings()
app = FastAPI(title="Saathi API", version="0.7.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[x.strip() for x in settings.cors_origins.split(",") if x.strip()],
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization", "X-Saathi-Signature", "X-Saathi-API-Key", "X-Provider-Event-ID", "X-Correlation-ID"],
    expose_headers=["X-Correlation-ID"],
)
limiter = InMemoryRateLimiter()
hosted_demo_limiter = HostedDemoRateLimiter()
orchestrator = Orchestrator()
webhook_events = InMemoryWebhookEventStore()
voice_gateway = VoiceGateway(settings, orchestrator)


@app.middleware("http")
async def correlation_middleware(request: Request, call_next):
    incoming = request.headers.get("X-Correlation-ID")
    correlation_id = set_correlation_id(incoming)
    started = perf_counter()
    emit_event("request.started", method=request.method, route=request.url.path)
    try:
        response = await call_next(request)
    except Exception as exc:
        latency_ms = (perf_counter() - started) * 1000
        record_request(request.url.path, 500, latency_ms)
        emit_event("request.failed", method=request.method, route=request.url.path, status_code=500, latency_ms=round(latency_ms, 2), error_type=type(exc).__name__)
        raise
    latency_ms = (perf_counter() - started) * 1000
    record_request(request.url.path, response.status_code, latency_ms)
    emit_event("request.completed", method=request.method, route=request.url.path, status_code=response.status_code, latency_ms=round(latency_ms, 2))
    response.headers["X-Correlation-ID"] = correlation_id
    # API responses should not be MIME-sniffed or embedded by other sites.
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    if request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").lower() == "https":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


@app.post("/internal/hosted-demo-rate-limit", include_in_schema=False)
async def hosted_demo_rate_limit(
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_rate_key: str | None = Header(default=None),
) -> dict[str, bool]:
    """A central, bounded counter for an explicitly configured single-process demo."""
    if settings.app_env.lower() != "production" or not settings.demo_mode:
        raise HTTPException(status_code=503, detail="hosted_demo_rate_limit_disabled")
    token = settings.api_auth_token or ""
    if len(token) < 32:
        raise HTTPException(status_code=503, detail="api_authentication_not_configured")
    if not x_saathi_api_key or not compare_digest(x_saathi_api_key.encode(), token.encode()):
        raise HTTPException(status_code=401, detail="api_authentication_required")
    if not x_saathi_rate_key or not fullmatch(r"[0-9a-f]{64}", x_saathi_rate_key):
        raise HTTPException(status_code=400, detail="invalid_rate_limit_key")
    return {"allowed": hosted_demo_limiter.allow(x_saathi_rate_key)}


@app.get("/health")
def health() -> dict[str, str | bool]:
    return {"status": "ok", "service": "saathi-api", "version": app.version, "demo_mode": settings.demo_mode}



@app.post("/api/v1/documents/ocr")
async def local_document_ocr(
    request: Request,
    file: UploadFile = File(...),
    language: str = Form("hin+eng"),
    x_saathi_api_key: str | None = Header(default=None, alias="X-Saathi-API-Key"),
) -> dict[str, object]:
    """Extract text from a bounded image using local Tesseract; never stores or uploads it."""
    _authorize_api_request(x_saathi_api_key)
    if not settings.local_ocr_enabled:
        raise HTTPException(status_code=503, detail="local_ocr_disabled")
    client_key = request.client.host if request.client else "unknown"
    if not limiter.allow(f"ocr:{client_key}"):
        raise HTTPException(status_code=429, detail="rate_limited")
    max_bytes = max(1, min(int(settings.local_ocr_max_bytes), 8 * 1024 * 1024))
    content = await file.read(max_bytes + 1)
    await file.close()
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail="document_too_large")
    try:
        return await asyncio.to_thread(
            extract_local_ocr,
            content,
            content_type=file.content_type or "",
            language=language,
            timeout_seconds=settings.local_ocr_timeout_seconds,
            max_bytes=max_bytes,
            binary=settings.local_ocr_binary,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LocalOCRError as exc:
        status_code = 503 if str(exc) == "local_ocr_engine_unavailable" else 422
        raise HTTPException(status_code=status_code, detail=str(exc)) from exc


@app.get("/health/live")
def liveness() -> dict[str, str]:
    return {"status": "alive"}


@app.get("/health/metrics")
def metrics() -> dict[str, object]:
    return metrics_snapshot()


def _local_ocr_available(binary: str) -> bool:
    """Report OCR only when Tesseract and both configured language packs are present."""
    executable = shutil.which(binary)
    if not executable:
        return False
    try:
        result = subprocess.run(
            [executable, "--list-langs"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if result.returncode != 0:
        return False
    languages = {line.strip() for line in (result.stdout or "").splitlines()[1:] if line.strip()}
    return {"hin", "eng"} <= languages


def _ollama_model_available(base_url: str, model: str) -> bool:
    """Bounded readiness probe: true only when the configured model is actually pulled."""
    try:
        normalized_base = (base_url or "").strip().rstrip("/")
        parsed = urlsplit(normalized_base)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            return False
        with httpx.Client(timeout=1.5, trust_env=False) as client:
            response = client.get(f"{normalized_base}/api/tags")
            response.raise_for_status()
            payload = response.json()
        models = payload.get("models", []) if isinstance(payload, dict) else []
        return any(isinstance(item, dict) and item.get("name") == model for item in models)
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return False


@app.get("/health/ready")
def readiness() -> dict[str, object]:
    telephony = bool(
        settings.telephony_webhook_secret
        and settings.exotel_api_key
        and settings.exotel_api_token
        and settings.exotel_account_sid
        and settings.exotel_virtual_number
        and settings.exotel_stream_url
        and getattr(settings, "telephony_callback_url", None)
        and getattr(settings, "telephony_callback_signature_verified", False)
    )
    reasoning_provider = str(getattr(settings, "llm_provider", "gemini")).casefold()
    if settings.demo_mode:
        # Deterministic demo routing does not invoke any LLM, even if a key/model is configured.
        reasoning = False
    elif reasoning_provider == "ollama":
        reasoning = _ollama_model_available(
            str(getattr(settings, "ollama_base_url", "")),
            str(getattr(settings, "llm_model", "")),
        )
    elif reasoning_provider == "gemini":
        reasoning = bool(getattr(settings, "gemini_api_key", None))
    elif reasoning_provider == "openai":
        reasoning = bool(getattr(settings, "openai_api_key", None))
    else:
        reasoning = False
    mandi = bool(settings.mandi_api_key and settings.mandi_resource_id and (not settings.demo_mode or getattr(settings, "live_mandi_in_demo", False)))
    household_features_enabled = os.getenv("SAATHI_HOUSEHOLD_FEATURES_ENABLED", "false").strip().lower() in {"1", "true", "yes"}
    reminders_configured = bool(getattr(settings, "saathi_reminders_enabled", False) and household_features_enabled and getattr(settings, "supabase_url", None) and getattr(settings, "supabase_secret_key", None))
    speech_provider = str(getattr(settings, "speech_provider", "local")).casefold()
    if speech_provider == "local":
        offline_stt = bool(settings.vosk_model_path and os.path.isdir(settings.vosk_model_path) and shutil.which(settings.ffmpeg_binary))
        offline_tts = bool(shutil.which(settings.espeak_ng_binary))
        speech = offline_stt and offline_tts
    elif speech_provider == "sarvam":
        offline_stt = False
        offline_tts = False
        speech = bool(settings.sarvam_api_key)
    elif speech_provider == "bhashini":
        offline_stt = False
        offline_tts = False
        speech = bool(settings.bhashini_api_key and settings.bhashini_stt_endpoint and settings.bhashini_tts_endpoint)
    else:
        offline_stt = False
        offline_tts = False
        speech = False
    # A running process is not necessarily usable. Production requires the
    # server-side API token injected by the same-origin frontend proxy.
    auth_required = not (settings.demo_mode and settings.app_env.lower() != "production")
    api_auth_configured = bool(settings.api_auth_token)
    missing_requirements = ["api_operator_auth"] if auth_required and not api_auth_configured else []
    if not settings.demo_mode and reasoning_provider == "ollama" and not reasoning:
        missing_requirements.append("local_reasoning_model")
    return {
        "status": "not_ready" if missing_requirements else "ready",
        "missing_requirements": missing_requirements,
        "demo_mode": settings.demo_mode,
        "reasoning_provider": reasoning_provider,
        "speech_provider": speech_provider,
        "provider_contracts": {
            "core_agent": True,
            "telephony": telephony,
            "telephony_realtime": bool(telephony and settings.sarvam_realtime_stt_enabled and settings.sarvam_api_key),
            "reasoning": reasoning,
            "mandi": mandi,
            "speech": speech,
            "offline_stt": offline_stt,
            "offline_tts": offline_tts,
            "weather": True,
            "weather_live": bool(not settings.demo_mode or getattr(settings, "live_weather_in_demo", False)),
            "documents": bool(settings.sarvam_api_key),
            "local_ocr": bool(settings.local_ocr_enabled and _local_ocr_available(settings.local_ocr_binary)),
            "reminders_configured": reminders_configured,
            "api_operator_auth": api_auth_configured,
            "telephony_stream_auth": bool(settings.telephony_stream_token),
        },
    }


def _authorize_api_request(supplied_key: str | None) -> None:
    if settings.demo_mode and settings.app_env.lower() != "production":
        return
    if not settings.api_auth_token:
        raise HTTPException(status_code=503, detail="api_authentication_not_configured")
    if not supplied_key or not compare_digest(supplied_key, settings.api_auth_token):
        raise HTTPException(status_code=401, detail="api_authentication_required")



def _require_household_features_enabled() -> None:
    enabled = os.getenv("SAATHI_HOUSEHOLD_FEATURES_ENABLED", "false").strip().lower()
    if enabled not in {"1", "true", "yes"}:
        raise HTTPException(status_code=503, detail="household_features_disabled")


def _authorize_household_context(
    client_household_id: str | None,
    verified_household_id: str | None = None,
    verified_identity_id: str | None = None,
) -> str | None:
    """Trust household context only when the server-side proxy supplies verified identity headers."""
    if client_household_id:
        if settings.demo_mode and settings.app_env.lower() != "production":
            return client_household_id
        raise HTTPException(status_code=403, detail="verified_household_identity_required")
    if not verified_household_id and not verified_identity_id:
        return None
    if not verified_household_id or not verified_identity_id:
        raise HTTPException(status_code=403, detail="verified_household_identity_required")
    try:
        household_uuid = str(UUID(verified_household_id))
        UUID(verified_identity_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=403, detail="verified_household_identity_required") from exc
    return household_uuid


def _configured_telephony_callback_url() -> str:
    """Return a trusted public HTTPS callback URL from server configuration only."""
    raw = (settings.telephony_callback_url or "").strip()
    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="public_telephony_callback_url_not_configured") from exc
    host = (parsed.hostname or "").lower()
    invalid = (
        parsed.scheme != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or bool(parsed.fragment)
        or bool(parsed.query)
        or parsed.path.rstrip("/") != "/api/v1/webhooks/telephony"
    )
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".localhost", ".local")):
        invalid = True
    try:
        if host and not ip_address(host).is_global:
            invalid = True
    except ValueError:
        pass
    if invalid:
        raise HTTPException(status_code=503, detail="public_telephony_callback_url_not_configured")
    return raw


def _authorize_telephony_stream(supplied_token: str | None) -> None:
    if settings.demo_mode and settings.app_env.lower() != "production":
        return
    if not settings.telephony_stream_token:
        raise HTTPException(status_code=503, detail="telephony_stream_auth_not_configured")
    if not supplied_token or not compare_digest(supplied_token, settings.telephony_stream_token):
        raise HTTPException(status_code=401, detail="telephony_stream_not_authorized")


def _source(outcome):
    if outcome.result and outcome.result.source:
        return {
            "name": outcome.result.source.name,
            "url": outcome.result.source.url,
            "retrieved_at": outcome.result.source.retrieved_at.isoformat() if outcome.result.source.retrieved_at else None,
            "freshness_note": outcome.result.source.freshness_note,
            "freshness_status": outcome.result.source.freshness_status,
        }
    return None

def _sources(outcome):
    items = []
    for result in outcome.results:
        if result.source:
            items.append({
                "name": result.source.name,
                "url": result.source.url,
                "retrieved_at": result.source.retrieved_at.isoformat() if result.source.retrieved_at else None,
                "freshness_note": result.source.freshness_note,
                "freshness_status": result.source.freshness_status,
            })
    return items


@app.get("/api/v1/schemes")
def schemes() -> dict[str, object]:
    """List informational scheme records with official sources and caveats."""
    from dataclasses import asdict

    return {
        "schemes": [asdict(item) for item in list_schemes()],
        "notice": (
            "Informational only; eligibility, documents, deadlines and application "
            "availability must be verified on the linked official portal."
        ),
    }


@app.get("/api/v1/schemes/{scheme_id}")
def scheme_detail(scheme_id: str) -> dict[str, object]:
    """Return one scheme record, or a stable 404 for an unknown identifier."""
    from dataclasses import asdict

    item = get_scheme(scheme_id)
    if item is None:
        raise HTTPException(status_code=404, detail="scheme_not_found")
    return asdict(item)


@app.post("/api/v1/conversation", response_model=ConversationResponse)
async def conversation(
    payload: ConversationRequest,
    request: Request,
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
) -> ConversationResponse:
    _authorize_api_request(x_saathi_api_key)
    household_id = _authorize_household_context(payload.household_id, x_saathi_verified_household, x_saathi_verified_identity)
    key = request.client.host if request.client else "unknown"
    if not limiter.allow(key):
        raise HTTPException(status_code=429, detail="rate_limited")
    started = perf_counter()
    outcome = await orchestrator.handle(
        payload.message,
        AgentContext(household_id=household_id, language=payload.language, location=payload.location),
    )
    failed = bool(outcome.result and not outcome.result.ok)
    await record_conversation_metadata(
        household_id=household_id,
        agent_used=outcome.intent,
        tools_called=[outcome.tool_name] if outcome.tool_name else [],
        confidence_score=outcome.confidence,
        language_code=payload.language,
        correlation_id=get_correlation_id(),
        response_class="error" if failed else ("escalated" if outcome.escalated else "answered"),
    )
    return ConversationResponse(
        status="error" if failed else "ok",
        reply=outcome.reply,
        intent=outcome.intent,
        source=_source(outcome),
        sources=_sources(outcome),
        demo=settings.demo_mode,
        correlation_id=get_correlation_id(),
        escalated=outcome.escalated,
        escalation_reason=outcome.escalation_reason,
        confidence=outcome.confidence,
        tool_name=outcome.tool_name,
        latency_ms=round((perf_counter() - started) * 1000, 2),
    )


@app.post("/api/v1/agent", response_model=ConversationResponse)
async def agent(
    payload: AgentRequest,
    request: Request,
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
) -> ConversationResponse:
    _authorize_api_request(x_saathi_api_key)
    household_id = _authorize_household_context(payload.household_id, x_saathi_verified_household, x_saathi_verified_identity)
    key = request.client.host if request.client else "unknown"
    if not limiter.allow(f"agent:{key}"):
        raise HTTPException(status_code=429, detail="rate_limited")
    started = perf_counter()
    outcome = await orchestrator.handle(
        payload.message,
        AgentContext(household_id=household_id, language=payload.language, location=payload.location),
    )
    failed = bool(outcome.result and not outcome.result.ok)
    await record_conversation_metadata(
        household_id=household_id,
        agent_used=outcome.intent,
        tools_called=[outcome.tool_name] if outcome.tool_name else [],
        confidence_score=outcome.confidence,
        language_code=payload.language,
        correlation_id=get_correlation_id(),
        response_class="error" if failed else ("escalated" if outcome.escalated else "answered"),
    )
    return ConversationResponse(
        status="error" if failed else "ok",
        reply=outcome.reply,
        intent=outcome.intent,
        source=_source(outcome),
        sources=_sources(outcome),
        demo=settings.demo_mode,
        correlation_id=get_correlation_id(),
        escalated=outcome.escalated,
        escalation_reason=outcome.escalation_reason,
        confidence=outcome.confidence,
        tool_name=outcome.tool_name,
        latency_ms=round((perf_counter() - started) * 1000, 2),
    )


@app.post("/api/v1/voice/turn", response_model=VoiceTurnResponse)
async def voice_turn(
    request: Request,
    audio: UploadFile = File(...),
    language: str = Form("hi"),
    household_id: str | None = Form(None),
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
    latitude: float | None = Form(None),
    longitude: float | None = Form(None),
    location_label: str | None = Form(None),
) -> VoiceTurnResponse:
    _authorize_api_request(x_saathi_api_key)
    verified_household_id = _authorize_household_context(household_id, x_saathi_verified_household, x_saathi_verified_identity)
    key = request.client.host if request.client else "unknown"
    if not limiter.allow(f"voice:{key}"):
        raise HTTPException(status_code=429, detail="rate_limited")
    allowed_audio_types = {"audio/webm", "audio/wav", "audio/x-wav"}
    declared_audio_type = (audio.content_type or "").split(";", 1)[0].strip().lower()
    if declared_audio_type not in allowed_audio_types:
        raise HTTPException(status_code=415, detail="unsupported_audio_type")
    if len(language) < 2 or len(language) > 20:
        raise HTTPException(status_code=422, detail="invalid_language")
    if household_id is not None and (len(household_id) < 1 or len(household_id) > 120):
        raise HTTPException(status_code=422, detail="invalid_household_id")
    max_audio_bytes = 8_000_000
    raw = await audio.read(max_audio_bytes + 1)
    if not raw:
        raise HTTPException(status_code=422, detail="empty_audio")
    if len(raw) > max_audio_bytes:
        raise HTTPException(status_code=413, detail="audio_too_large")
    # MIME headers are client-controlled; verify the container signature before
    # sending uploaded bytes to speech providers.
    is_wav = len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    is_webm = len(raw) >= 4 and raw[:4] == b"\x1aE\xdf\xa3"
    if (declared_audio_type in {"audio/wav", "audio/x-wav"} and not is_wav) or (
        declared_audio_type == "audio/webm" and not is_webm
    ):
        raise HTTPException(status_code=415, detail="audio_content_mismatch")
    location = None
    if latitude is not None or longitude is not None:
        if latitude is None or longitude is None:
            raise HTTPException(status_code=422, detail="location_requires_latitude_and_longitude")
        if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
            raise HTTPException(status_code=422, detail="invalid_location_coordinates")
        location = LocationContext(latitude=latitude, longitude=longitude, label=location_label)
    started = perf_counter()
    try:
        turn = await voice_gateway.handle(raw, language=language, household_id=verified_household_id, location=location)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail="voice_provider_error") from exc

    return VoiceTurnResponse(
        status="ok",
        transcript=turn.transcript,
        reply=turn.outcome.reply,
        intent=turn.outcome.intent,
        audio_base64=b64encode(turn.audio).decode("ascii") if turn.audio else None,
        audio_mime_type="audio/wav" if turn.audio else None,
        source=_source(turn.outcome),
        sources=_sources(turn.outcome),
        demo=settings.demo_mode,
        correlation_id=get_correlation_id(),
        escalated=turn.outcome.escalated,
        escalation_reason=turn.outcome.escalation_reason,
        confidence=turn.outcome.confidence,
        tool_name=turn.outcome.tool_name,
        latency_ms=round((perf_counter() - started) * 1000, 2),
    )


@app.get("/api/v1/household/consent")
async def get_household_consent(
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
) -> dict[str, object]:
    _authorize_api_request(x_saathi_api_key)
    _require_household_features_enabled()
    household_id = _authorize_household_context(None, x_saathi_verified_household, x_saathi_verified_identity)
    if not household_id:
        raise HTTPException(status_code=401, detail="verified_phone_identity_required")
    repository = SupabaseConsentRepository()
    try:
        memory = await repository.get(household_id=household_id, consent_type=ConsentType.MEMORY)
        outbound = await repository.get(household_id=household_id, consent_type=ConsentType.OUTBOUND_CALLS)
    except (SupabaseRepositoryError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="consent_store_unavailable") from exc
    return {
        "memory": {"granted": bool(memory and memory.granted), "recorded_at": memory.recorded_at.isoformat() if memory else None},
        "outbound_calls": {"granted": bool(outbound and outbound.granted), "recorded_at": outbound.recorded_at.isoformat() if outbound else None},
    }


@app.post("/api/v1/household/consent")
async def update_household_consent(
    payload: ConsentUpdateRequest,
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
) -> dict[str, object]:
    _authorize_api_request(x_saathi_api_key)
    _require_household_features_enabled()
    household_id = _authorize_household_context(None, x_saathi_verified_household, x_saathi_verified_identity)
    if not household_id:
        raise HTTPException(status_code=401, detail="verified_phone_identity_required")
    consent_type = ConsentType.MEMORY if payload.purpose == "memory" else ConsentType.OUTBOUND_CALLS
    consent = Consent(
        household_id=household_id,
        consent_type=consent_type,
        granted=payload.granted,
        recorded_at=datetime.now(timezone.utc),
    )
    try:
        saved = await SupabaseConsentRepository().save(consent)
    except (SupabaseRepositoryError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="consent_store_unavailable") from exc
    return {"purpose": payload.purpose, "granted": saved.granted, "recorded_at": saved.recorded_at.isoformat()}


@app.get("/api/v1/household/memories")
async def list_household_memories(
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
) -> dict[str, object]:
    _authorize_api_request(x_saathi_api_key)
    _require_household_features_enabled()
    household_id = _authorize_household_context(None, x_saathi_verified_household, x_saathi_verified_identity)
    if not household_id:
        raise HTTPException(status_code=401, detail="verified_phone_identity_required")
    try:
        consent = await SupabaseConsentRepository().get(household_id=household_id, consent_type=ConsentType.MEMORY)
        if consent is None or not consent.granted:
            return {"consent_granted": False, "memories": []}
        memories = await SupabaseMemoryRepository().list_for_household(household_id=household_id)
    except (SupabaseRepositoryError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="household_memory_unavailable") from exc
    return {"consent_granted": True, "memories": memories}


@app.post("/api/v1/household/memories")
async def save_household_memory(
    payload: HouseholdMemoryWriteRequest,
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
) -> dict[str, object]:
    _authorize_api_request(x_saathi_api_key)
    _require_household_features_enabled()
    household_id = _authorize_household_context(None, x_saathi_verified_household, x_saathi_verified_identity)
    if not household_id:
        raise HTTPException(status_code=401, detail="verified_phone_identity_required")
    memory_type, key_name, value_text = payload.memory_type.strip(), payload.key_name.strip(), payload.value_text.strip()
    if not memory_type or not key_name or not value_text:
        raise HTTPException(status_code=422, detail="memory_fields_must_not_be_blank")
    try:
        consent = await SupabaseConsentRepository().get(household_id=household_id, consent_type=ConsentType.MEMORY)
    except (SupabaseRepositoryError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="household_memory_consent_unavailable") from exc
    if consent is None or not consent.granted:
        raise HTTPException(status_code=403, detail="memory_consent_required")
    try:
        memory = await SupabaseMemoryRepository().save(
            household_id=household_id,
            memory_type=memory_type,
            key_name=key_name,
            value_text=value_text,
        )
    except (SupabaseRepositoryError, ValueError) as exc:
        # The database trigger independently enforces consent while serializing
        # writes against revocation, so a race cannot bypass the permission.
        if "household_memory_consent_required" in str(exc):
            raise HTTPException(status_code=403, detail="memory_consent_required") from exc
        raise HTTPException(status_code=503, detail="household_memory_save_failed") from exc
    return memory


@app.post("/api/v1/household/memories/delete")
async def delete_household_memory(
    payload: HouseholdMemoryDeleteRequest,
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
) -> dict[str, object]:
    _authorize_api_request(x_saathi_api_key)
    _require_household_features_enabled()
    household_id = _authorize_household_context(None, x_saathi_verified_household, x_saathi_verified_identity)
    if not household_id:
        raise HTTPException(status_code=401, detail="verified_phone_identity_required")
    try:
        deleted = await SupabaseMemoryRepository().delete(household_id=household_id, memory_id=payload.memory_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_memory_id") from exc
    except SupabaseRepositoryError as exc:
        raise HTTPException(status_code=503, detail="household_memory_delete_failed") from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="household_memory_not_found")
    return {"memory_id": payload.memory_id, "deleted": True}


@app.get("/api/v1/household/tasks")
async def list_household_tasks(
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
) -> dict[str, object]:
    _authorize_api_request(x_saathi_api_key)
    _require_household_features_enabled()
    household_id = _authorize_household_context(None, x_saathi_verified_household, x_saathi_verified_identity)
    if not household_id:
        raise HTTPException(status_code=401, detail="verified_phone_identity_required")
    try:
        tasks = await SupabaseTaskRepository().list_open(household_id=household_id)
    except (SupabaseRepositoryError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="household_tasks_unavailable") from exc
    return {"tasks": [_task_response(task) for task in tasks]}


@app.post("/api/v1/household/tasks")
async def create_household_task(
    payload: HouseholdTaskCreateRequest,
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
) -> dict[str, object]:
    _authorize_api_request(x_saathi_api_key)
    _require_household_features_enabled()
    household_id = _authorize_household_context(None, x_saathi_verified_household, x_saathi_verified_identity)
    if not household_id:
        raise HTTPException(status_code=401, detail="verified_phone_identity_required")
    title = payload.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="task_title_required")
    missing_items = [item.strip() for item in payload.missing_items if item.strip()]
    if len(missing_items) > 20 or any(len(item) > 200 for item in missing_items):
        raise HTTPException(status_code=422, detail="invalid_task_missing_items")
    # Scope idempotency to the verified household so a client cannot probe another
    # household's task by reusing its idempotency key.
    scheduled_callback = None
    timezone_name = payload.timezone_name
    if payload.scheduled_callback is not None:
        if not settings.saathi_reminders_enabled:
            raise HTTPException(status_code=503, detail="reminders_disabled")
        try:
            task_timezone = ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=422, detail="invalid_task_timezone") from exc
        scheduled_callback = payload.scheduled_callback
        if scheduled_callback.tzinfo is None:
            scheduled_callback = scheduled_callback.replace(tzinfo=task_timezone)
        scheduled_callback = scheduled_callback.astimezone(timezone.utc)
        now = datetime.now(timezone.utc)
        if scheduled_callback < now + timedelta(minutes=1):
            raise HTTPException(status_code=422, detail="reminder_must_be_at_least_one_minute_in_future")
        if scheduled_callback > now + timedelta(days=365):
            raise HTTPException(status_code=422, detail="reminder_too_far_in_future")
    idempotency_key = f"{household_id}:{payload.idempotency_key}"
    task = Task(
        household_id=household_id,
        title=title,
        status=TaskStatus.PENDING,
        missing_items=missing_items,
        idempotency_key=idempotency_key,
        scheduled_callback=scheduled_callback,
        timezone_name=timezone_name,
    )
    try:
        saved = await SupabaseTaskRepository().create(task)
    except (SupabaseRepositoryError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="household_task_save_failed") from exc
    return _task_response(saved)


@app.get("/api/v1/household/notifications")
async def list_household_notifications(
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
) -> dict[str, object]:
    _authorize_api_request(x_saathi_api_key)
    _require_household_features_enabled()
    if not settings.saathi_reminders_enabled:
        raise HTTPException(status_code=503, detail="reminders_disabled")
    household_id = _authorize_household_context(None, x_saathi_verified_household, x_saathi_verified_identity)
    if not household_id:
        raise HTTPException(status_code=401, detail="verified_phone_identity_required")
    try:
        notifications = await SupabaseReminderRepository().list_for_household(household_id=household_id)
    except (SupabaseRepositoryError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="household_notifications_unavailable") from exc
    return {"notifications": notifications}


@app.post("/api/v1/household/notifications/read")
async def mark_household_notification_read(
    payload: HouseholdNotificationReadRequest,
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
) -> dict[str, object]:
    _authorize_api_request(x_saathi_api_key)
    _require_household_features_enabled()
    if not settings.saathi_reminders_enabled:
        raise HTTPException(status_code=503, detail="reminders_disabled")
    household_id = _authorize_household_context(None, x_saathi_verified_household, x_saathi_verified_identity)
    if not household_id:
        raise HTTPException(status_code=401, detail="verified_phone_identity_required")
    try:
        updated = await SupabaseReminderRepository().mark_read(
            household_id=household_id,
            notification_id=payload.notification_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_notification_id") from exc
    except SupabaseRepositoryError as exc:
        raise HTTPException(status_code=503, detail="household_notification_update_failed") from exc
    if not updated:
        raise HTTPException(status_code=404, detail="household_notification_not_found")
    return {"notification_id": payload.notification_id, "read": True}


@app.post("/api/v1/household/tasks/status")
async def update_household_task_status(
    payload: HouseholdTaskStatusRequest,
    x_saathi_api_key: str | None = Header(default=None),
    x_saathi_verified_household: str | None = Header(default=None),
    x_saathi_verified_identity: str | None = Header(default=None),
) -> dict[str, object]:
    _authorize_api_request(x_saathi_api_key)
    _require_household_features_enabled()
    household_id = _authorize_household_context(None, x_saathi_verified_household, x_saathi_verified_identity)
    if not household_id:
        raise HTTPException(status_code=401, detail="verified_phone_identity_required")
    try:
        saved = await SupabaseTaskRepository().set_status(
            household_id=household_id,
            task_id=payload.task_id,
            status=TaskStatus(payload.status),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="household_task_not_found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_household_task_id") from exc
    except SupabaseRepositoryError as exc:
        raise HTTPException(status_code=503, detail="household_task_update_failed") from exc
    return _task_response(saved)


def _task_response(task: Task) -> dict[str, object]:
    return {
        "task_id": task.task_id,
        "title": task.title,
        "status": task.status.value,
        "missing_items": task.missing_items,
        "scheduled_callback": task.scheduled_callback.isoformat() if task.scheduled_callback else None,
        "timezone_name": task.timezone_name,
    }


@app.post("/api/v1/calls")
async def place_outbound_call(
    payload: CallRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    if not payload.consent:
        raise HTTPException(status_code=400, detail="explicit_outbound_call_consent_required")
    digits = payload.to[1:] if payload.to.startswith("+") else payload.to
    if not digits.isdigit() or not 8 <= len(digits) <= 15:
        raise HTTPException(status_code=422, detail="invalid_phone_number")
    if settings.demo_mode and settings.app_env.lower() != "production":
        # Never imply that a phone call was accepted when no provider was contacted.
        emit_event("call.unavailable", channel="exotel", realtime=payload.realtime_voice_ai)
        raise HTTPException(status_code=503, detail="telephony_unavailable_in_demo_mode")
    token = authorization.removeprefix("Bearer ").strip() if authorization else ""
    if not settings.call_api_token or not compare_digest(token, settings.call_api_token):
        raise HTTPException(status_code=401, detail="call_api_unauthorized")
    required = (settings.exotel_account_sid, settings.exotel_api_key, settings.exotel_api_token, settings.exotel_virtual_number)
    if not all(required):
        raise HTTPException(status_code=503, detail="telephony_provider_not_configured")
    if not getattr(settings, "telephony_callback_signature_verified", False):
        raise HTTPException(status_code=503, detail="telephony_callback_signature_contract_unverified")
    if payload.realtime_voice_ai and not settings.exotel_stream_url:
        raise HTTPException(status_code=503, detail="realtime_stream_not_configured")
    callback_url = _configured_telephony_callback_url()
    if not payload.household_id:
        raise HTTPException(status_code=400, detail="household_id_required_for_live_call")

    try:
        consent = await SupabaseConsentRepository().get(
            household_id=payload.household_id,
            consent_type=ConsentType.OUTBOUND_CALLS,
        )
    except ValueError:
        raise HTTPException(status_code=400, detail="valid_household_id_required")
    except SupabaseRepositoryError:
        raise HTTPException(status_code=503, detail="outbound_call_consent_unavailable")
    if consent is None or not consent.granted:
        raise HTTPException(status_code=403, detail="recorded_outbound_call_consent_required")

    call_repository = SupabaseCallRepository()
    try:
        internal_call_id = await call_repository.create(
            household_id=consent.household_id,
            phone_number=payload.to,
            provider="exotel",
            language=payload.language,
        )
    except (SupabaseRepositoryError, ValueError):
        raise HTTPException(status_code=503, detail="call_persistence_unavailable")

    provider = ExotelTelephonyProvider(
        account_sid=settings.exotel_account_sid,
        api_key=settings.exotel_api_key,
        api_token=settings.exotel_api_token,
        caller_id=settings.exotel_virtual_number,
        host=settings.exotel_subdomain,
    )
    try:
        if payload.realtime_voice_ai:
            provider_call_id = await provider.place_voice_ai_call(
                to=payload.to,
                stream_url=settings.exotel_stream_url,
                callback_url=callback_url,
            )
        else:
            provider_call_id = await provider.place_call(to=payload.to, callback_url=callback_url)
        if not provider_call_id:
            raise RuntimeError("telephony_provider_missing_call_id")
    except Exception:
        try:
            await call_repository.mark_failed(call_id=internal_call_id)
        except Exception:
            emit_event("call.record_update_failed", internal_call_id=internal_call_id, update="failed")
        raise HTTPException(status_code=502, detail="telephony_provider_call_failed")

    tracking_status = "recorded"
    try:
        await call_repository.mark_accepted(call_id=internal_call_id, provider_call_id=provider_call_id)
    except SupabaseRepositoryError:
        # The pre-call record exists; surface degraded tracking without falsely
        # claiming the provider rejected a call it has already accepted.
        tracking_status = "degraded"
        emit_event("call.tracking_degraded", internal_call_id=internal_call_id, provider="exotel")

    emit_event(
        "call.placed",
        channel="exotel",
        call_id=provider_call_id,
        internal_call_id=internal_call_id,
        realtime=payload.realtime_voice_ai,
    )
    return {
        "status": "accepted",
        "call_id": provider_call_id,
        "provider": "exotel",
        "realtime": payload.realtime_voice_ai,
        "tracking_status": tracking_status,
    }


@app.websocket("/api/v1/telephony/stream")
async def telephony_stream(websocket: WebSocket) -> None:
    """Exotel AgentStream endpoint.

    With SARVAM_REALTIME_STT_ENABLED=true this uses Sarvam Realtime STT,
    streaming TTS, server VAD and cancellation-aware barge-in. Otherwise it
    retains the bounded-turn adapter as a safe fallback.
    """
    supplied_token = websocket.query_params.get("token", "")
    try:
        _authorize_telephony_stream(supplied_token)
    except HTTPException as exc:
        code = 1013 if exc.status_code == 503 else 1008
        await websocket.close(code=code, reason=str(exc.detail))
        return

    if not settings.exotel_stream_url or not settings.sarvam_api_key:
        await websocket.close(code=1013, reason="telephony_provider_not_configured")
        return

    await websocket.accept()
    try:
        if settings.sarvam_realtime_stt_enabled:
            realtime_stt = SarvamRealtimeSTTSession(
                api_key=settings.sarvam_api_key,
                endpoint=settings.sarvam_realtime_stt_endpoint,
                model=settings.sarvam_stt_model,
                stream_type=settings.sarvam_realtime_stream_type,
                keyterms=["Sonipat", "सोनीपत", "Haryana", "हरियाणा", "Wheat", "गेहूं", "mandi", "मंडी"],
            )
            realtime_tts = SarvamRealtimeTTSProvider(
                api_key=settings.sarvam_api_key,
                endpoint=settings.sarvam_tts_stream_endpoint,
                model=settings.sarvam_tts_model,
                speaker=settings.sarvam_tts_speaker,
                sample_rate=settings.sarvam_tts_stream_sample_rate,
            )

            async def respond(text: str) -> str:
                outcome = await orchestrator.handle(text, AgentContext(household_id=None, language="hi"))
                return outcome.reply

            async def synthesize_stream(text: str, sample_rate: int):
                async for chunk in realtime_tts.stream(text, language="hi-IN", sample_rate=sample_rate):
                    yield chunk

            await run_exotel_realtime_session(
                websocket,
                stt_session=realtime_stt,
                respond=respond,
                synthesize_stream=synthesize_stream,
            )
            return

        speech = SarvamTelephonySpeechProvider(settings)

        async def transcribe(pcm: bytes, sample_rate: int) -> str:
            return await speech.transcribe(pcm, sample_rate=sample_rate, language="hi-IN")

        async def respond(text: str) -> str:
            outcome = await orchestrator.handle(text, AgentContext(household_id=None, language="hi"))
            return outcome.reply

        async def synthesize(text: str, sample_rate: int) -> bytes:
            return await speech.synthesize(text, sample_rate=sample_rate, language="hi-IN")

        await run_exotel_session(
            websocket,
            transcribe=transcribe,
            respond=respond,
            synthesize=synthesize,
        )
    except WebSocketDisconnect:
        return
    except Exception:
        if websocket.client_state.name == "CONNECTED":
            await websocket.close(code=1011, reason="telephony_session_error")


@app.post("/api/v1/webhooks/telephony")
async def telephony_webhook(
    request: Request,
    x_saathi_signature: str | None = Header(default=None),
    x_provider_event_id: str | None = Header(default=None),
) -> dict[str, str | bool]:
    body = await request.body()
    if not settings.telephony_webhook_secret:
        raise HTTPException(status_code=503, detail="telephony_webhook_not_configured")
    if not x_saathi_signature or not HmacWebhookVerifier(settings.telephony_webhook_secret).verify(body, x_saathi_signature):
        raise HTTPException(status_code=401, detail="invalid_signature")
    # The signature covers the raw body, not arbitrary headers. Derive the
    # idempotency key from the signed bytes rather than trusting an unsigned ID header.
    event_id = derive_event_id(body)
    content_type = request.headers.get("content-type", "").lower()
    parsed_body: dict[str, object] = {}
    try:
        if content_type.startswith("application/json"):
            candidate = await request.json()
            if isinstance(candidate, dict):
                parsed_body = candidate
        elif content_type.startswith("application/x-www-form-urlencoded") or content_type.startswith("multipart/form-data"):
            form = await request.form()
            parsed_body = {str(key): value for key, value in form.items() if isinstance(value, str)}
        else:
            raise HTTPException(status_code=415, detail="unsupported_webhook_content_type")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail="invalid_webhook_payload") from exc

    event_type = next((parsed_body.get(key) for key in ("event", "event_type", "Status", "CallStatus", "CallState", "status") if isinstance(parsed_body.get(key), str)), None)
    provider_call_id = next((parsed_body.get(key) for key in ("CallSid", "call_sid", "provider_call_id") if isinstance(parsed_body.get(key), str)), None)
    provider_status = next((parsed_body.get(key) for key in ("Status", "CallStatus", "CallState", "status", "event_type", "event") if isinstance(parsed_body.get(key), str)), None)

    if settings.supabase_url and settings.supabase_secret_key:
        try:
            duplicate = await record_supabase_webhook_event(
                base_url=settings.supabase_url,
                secret_key=settings.supabase_secret_key,
                event_id=event_id,
                event_type=event_type,
            )
        except (RuntimeError, ValueError):
            raise HTTPException(status_code=503, detail="durable_webhook_store_unavailable")
        except Exception:
            raise HTTPException(status_code=503, detail="durable_webhook_store_unavailable")
    elif settings.app_env.lower() == "production":
        raise HTTPException(status_code=503, detail="durable_webhook_store_not_configured")
    else:
        duplicate = webhook_events.seen_or_record(event_id)

    call_status_result = "unmapped"
    if provider_call_id and provider_status:
        if not (settings.supabase_url and settings.supabase_secret_key):
            if settings.app_env.lower() == "production":
                raise HTTPException(status_code=503, detail="call_status_store_not_configured")
            call_status_result = "not_persisted_demo"
        else:
            try:
                call_status_result = await SupabaseCallRepository().apply_provider_status(
                    provider_event_id=event_id,
                    provider_call_id=provider_call_id,
                    provider_status=provider_status,
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            except SupabaseRepositoryError as exc:
                raise HTTPException(status_code=503, detail="call_status_processing_unavailable") from exc
    return {
        "status": "duplicate" if duplicate else "accepted",
        "event_id": event_id,
        "call_status": call_status_result,
    }
