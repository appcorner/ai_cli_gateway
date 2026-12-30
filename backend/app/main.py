import asyncio
import hmac
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends, File, Header, HTTPException, UploadFile
from pydantic import BaseModel, Field
from typing import Any, Literal
from .common import (
    ALLOWED_MEDIA_EXTENSIONS,
    ALLOWED_MEDIA_MIME_TYPES,
    FILE_ID_PATTERN,
    JOB_TTL_SECONDS,
    UPLOAD_DIR,
    UPLOAD_MAX_BYTES,
    UPLOAD_TTL_SECONDS,
    cleanup_expired_uploads,
    control_request,
    delete_upload_record,
    enqueue,
    fetch as _fetch,
    get_model_catalog,
    get_registered_providers,
    get_upload_record,
    public_job,
    redis_client,
    sanitize_filename,
    save_upload_record,
    session_control,
    utcnow,
)
from .tool_calling import (
    build_client_tools_instruction,
    extract_message_text,
    format_conversation_prompt,
    normalize_openai_tools,
    parse_client_tool_calls,
    resolve_client_tool_mode,
)

API_KEY = os.getenv("GATEWAY_API_KEY", "")
MODEL_DEFAULT = os.getenv("DEFAULT_MODEL", "")
AGY_MODEL_DEFAULT = os.getenv("AGY_DEFAULT_MODEL", "")
DEFAULT_TOOL_EXECUTION = os.getenv("DEFAULT_TOOL_EXECUTION", "auto").strip().lower()
WAIT_SECONDS = max(1, min(int(os.getenv("CHAT_WAIT_SECONDS", "90")), 300))
LOG_REQUEST_BODIES = os.getenv("LOG_REQUEST_BODIES", "false").lower() in ("1", "true", "yes", "on")
logger = logging.getLogger("ai_cli_gateway.request_debug")

@asynccontextmanager
async def lifespan(app):
    redis_client.ping()
    yield

app = FastAPI(title="Personal AI CLI Gateway", version="0.2.0", lifespan=lifespan)

@app.middleware("http")
async def log_request_body(request, call_next):
    if LOG_REQUEST_BODIES and request.method in ("POST", "PUT", "PATCH") and request.url.path in (
        "/v1/chat/completions", "/v1/jobs"
    ):
        body = await request.body()
        try:
            payload = json.loads(body) if body else None
            rendered = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            rendered = body[:100000].decode("utf-8", errors="replace")
        if len(rendered) > 100000:
            rendered = rendered[:100000] + "…[truncated]"
        logger.warning("request_body method=%s path=%s content_type=%s json=%s",
                       request.method, request.url.path,
                       request.headers.get("content-type", ""), rendered)
        # Replay the consumed body so FastAPI can still parse it after this middleware.
        replayed = False
        async def replay_body():
            nonlocal replayed
            if replayed:
                return {"type": "http.disconnect"}
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}
        request._receive = replay_body
    return await call_next(request)

async def auth(authorization: str | None = Header(default=None)):
    if not API_KEY or not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Invalid bearer token")
    if not hmac.compare_digest(authorization[7:], API_KEY):
        raise HTTPException(401, "Invalid bearer token")

class Message(BaseModel):
    role: str
    content: str | list[dict[str, Any]] | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[dict[str, Any]] | None = None

class GatewayOptions(BaseModel):
    mode: Literal["chat", "agent"] = "chat"
    max_history_messages: int = Field(default=10, ge=1, le=50)
    tool_execution: Literal["auto", "client", "worker", "off"] | None = None

class ChatRequest(BaseModel):
    provider: str | None = None
    model: str = "openai-default"
    messages: list[Message] = Field(min_length=1, max_length=50)
    stream: bool = False
    session_id: str | None = None
    store_session: bool = False
    system_prompt: str | None = Field(default=None, max_length=20000)
    gateway_options: GatewayOptions | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    file_ids: list[str] | None = Field(default=None, max_length=10)

class JobRequest(BaseModel):
    provider: str | None = None
    prompt: str = Field(min_length=1, max_length=60000)
    model: str = "openai-default"
    session_id: str | None = None
    store_session: bool = False
    system_prompt: str | None = Field(default=None, max_length=20000)
    gateway_options: GatewayOptions | None = None
    file_ids: list[str] | None = Field(default=None, max_length=10)

def _configured_default_model(provider: str) -> str | None:
    if provider == "codex":
        return MODEL_DEFAULT or None
    if provider == "agy":
        return AGY_MODEL_DEFAULT or None
    return os.getenv(f"{provider.upper()}_DEFAULT_MODEL", "") or None

def _internal_provider_id(provider: str, registered: dict[str, dict] | None = None) -> str:
    providers = registered if registered is not None else get_registered_providers()
    if provider == "openai" and "codex" in providers:
        return "codex"
    return provider

def _public_provider_id(provider: str) -> str:
    return "openai" if provider == "codex" else provider

def validate_provider(provider: str, registered: dict[str, dict] | None = None) -> str:
    providers = registered if registered is not None else get_registered_providers()
    provider = _internal_provider_id(provider, providers)
    if provider not in providers:
        raise HTTPException(400, f"Unknown or disabled provider: {provider}")
    return provider

def resolve_provider(model: str, provider: str | None = None):
    registered = get_registered_providers()
    prefix = model.split(":", 1)[0] if ":" in model else None
    has_known_prefix = prefix is not None and (
        prefix in registered or (prefix == "openai" and "codex" in registered)
    )
    if has_known_prefix:
        inferred = validate_provider(prefix, registered)
    elif model.endswith("-default") and (
        model[:-8] in registered or (model[:-8] == "openai" and "codex" in registered)
    ):
        inferred = validate_provider(model[:-8], registered)
    else:
        inferred = "codex" if "codex" in registered else next(iter(registered))
    if provider:
        provider = validate_provider(provider, registered)
        if has_known_prefix and provider != inferred:
            raise HTTPException(400, "Model provider prefix does not match provider field")
        return provider
    return validate_provider(inferred, registered)

def resolve_model_request(model: str, provider: str | None = None):
    """Resolve the provider from a qualified model ID and return a CLI model ID."""
    provider = resolve_provider(model, provider)
    if ":" in model and validate_provider(model.split(":", 1)[0]) == provider:
        model = model.split(":", 1)[1]
    if model in (f"{_public_provider_id(provider)}-default", f"{provider}-default", "default", "codex-default", "openai-default"):
        return provider, _configured_default_model(provider)
    try:
        if any(item["id"] == model for item in get_model_catalog(provider)):
            return provider, model
    except Exception as exc:
        raise HTTPException(503, f"{provider} model catalog unavailable: {type(exc).__name__}") from exc
    raise HTTPException(400, "Model must be a gateway model ID returned by /v1/models")

def normalized_model(model: str, provider: str | None = None):
    """Return the provider-specific model ID that should be sent to a CLI."""
    return resolve_model_request(model, provider)[1]

def _default_mode_for(provider: str, session_id: str | None, registered: dict[str, dict] | None = None) -> str:
    providers = registered if registered is not None else get_registered_providers()
    caps = providers.get(provider, {}).get("capabilities", {})
    if provider == "codex" and session_id:
        return "agent"
    return caps.get("default_mode", "chat")

def fetch(job_id: str):
    job = _fetch(job_id)
    if job is None:
        raise HTTPException(404, "Job not found or expired")
    return public_job(job)

@app.get("/health")
def health():
    try:
        redis_client.ping()
        return {"status": "ok", "queue": "redis-memory-only", "version": app.version}
    except Exception:
        raise HTTPException(503, "Dependencies unavailable")

@app.get("/v1/providers", dependencies=[Depends(auth)])
def list_providers():
    registered = get_registered_providers()
    data = [
        {
            "id": _public_provider_id(name),
            "display_name": "OpenAI (Codex CLI)" if name == "codex" else item.get("display_name", name.title()),
            "default_model_alias": f"{_public_provider_id(name)}-default",
            "capabilities": item.get("capabilities", {}),
        }
        for name, item in registered.items()
    ]
    return {"object": "list", "data": data}

@app.get("/v1/models", dependencies=[Depends(auth)])
def models(provider: str | None = None):
    registered = get_registered_providers()
    providers = [validate_provider(provider, registered)] if provider else list(registered.keys())
    data = []
    for item_provider in providers:
        try:
            catalog = get_model_catalog(item_provider)
        except Exception as exc:
            raise HTTPException(503, f"Could not load {item_provider} model catalog: {type(exc).__name__}") from exc
        public_provider = _public_provider_id(item_provider)
        default_id = f"{public_provider}-default"
        data.append({"id": default_id, "object": "model", "owned_by": f"local-{public_provider}",
                     "name": f"{public_provider.title()} default",
                     "description": f"Gateway alias for the configured {item_provider} default model"})
        data.extend({"id": f"{public_provider}:{item['id']}", "object": "model", "owned_by": public_provider,
                     "name": item.get("name", item["id"]), "is_default": item.get("is_default", False)}
                    for item in catalog)
    return {"object": "list", "data": data}

def _resolve_media_type(filename: str, content_type: str | None) -> tuple[str, str]:
    normalized_ct = (content_type or "").split(";", 1)[0].strip().lower()
    ext = os.path.splitext(filename)[1].lower()
    if normalized_ct in ALLOWED_MEDIA_MIME_TYPES:
        canonical_ct = "image/jpeg" if normalized_ct == "image/jpg" else normalized_ct
        return canonical_ct, ext if ext in ALLOWED_MEDIA_EXTENSIONS else ALLOWED_MEDIA_MIME_TYPES[normalized_ct]
    if ext in ALLOWED_MEDIA_EXTENSIONS:
        return ALLOWED_MEDIA_EXTENSIONS[ext], ext
    raise HTTPException(
        400,
        "Unsupported file type. Allowed types are images (png, jpg, webp, gif) and videos (mp4, webm, mov, mkv, mpeg, avi).",
    )


def _resolve_attachments(file_ids: list[str] | None, provider: str) -> list[dict[str, Any]]:
    if not file_ids:
        return []
    registered = get_registered_providers()
    caps = (registered.get(provider) or {}).get("capabilities") or {}
    supports_attachments = caps.get("supports_attachments")
    if supports_attachments is None:
        supports_attachments = provider in ("agy", "codex", "opencode")
    if not supports_attachments:
        raise HTTPException(
            400,
            f"File attachments are not supported for provider '{_public_provider_id(provider)}'",
        )
    supports_video = caps.get("supports_video_attachments")
    if supports_video is None:
        supports_video = provider in ("agy", "opencode")
    seen: set[str] = set()
    resolved: list[dict[str, Any]] = []
    for raw_id in file_ids:
        fid = (raw_id or "").strip()
        if not fid or fid in seen:
            continue
        seen.add(fid)
        if not FILE_ID_PATTERN.match(fid):
            raise HTTPException(400, f"Invalid or expired file_id: {fid}")
        record = get_upload_record(fid)
        if not record or not isinstance(record.get("path"), str) or not os.path.isfile(record["path"]):
            raise HTTPException(400, f"Invalid or expired file_id: {fid}")
        content_type = record.get("content_type") or "application/octet-stream"
        if content_type.startswith("video/") and not supports_video:
            raise HTTPException(
                400,
                f"Video attachments are not supported for provider '{_public_provider_id(provider)}'; please attach images only or use agy/opencode",
            )
        resolved.append({
            "id": record["id"],
            "filename": record.get("filename") or os.path.basename(record["path"]),
            "content_type": content_type,
            "bytes": int(record.get("bytes") or 0),
            "path": record["path"],
        })
    return resolved


@app.post("/v1/files", dependencies=[Depends(auth)], status_code=201)
async def upload_file(file: UploadFile = File(...)):
    safe_name = sanitize_filename(file.filename)
    resolved_mime, ext = _resolve_media_type(safe_name, file.content_type)
    file_id = f"file_{uuid.uuid4().hex}"
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    await asyncio.to_thread(cleanup_expired_uploads, UPLOAD_DIR, UPLOAD_TTL_SECONDS)
    dest_path = os.path.join(UPLOAD_DIR, f"{file_id}{ext}")
    total_bytes = 0
    chunk_size = 1024 * 1024
    try:
        with open(dest_path, "wb") as out:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > UPLOAD_MAX_BYTES:
                    raise HTTPException(413, f"File exceeds maximum size of {UPLOAD_MAX_BYTES} bytes")
                out.write(chunk)
        if total_bytes == 0:
            raise HTTPException(400, "Uploaded file is empty")
        try:
            os.chmod(dest_path, 0o644)
        except OSError:
            pass
    except Exception:
        try:
            os.remove(dest_path)
        except OSError:
            pass
        raise
    finally:
        await file.close()

    created_at = utcnow()
    record = {
        "id": file_id,
        "filename": safe_name,
        "content_type": resolved_mime,
        "bytes": total_bytes,
        "path": dest_path,
        "created_at": created_at,
    }
    await asyncio.to_thread(save_upload_record, file_id, record)
    return {
        "id": file_id,
        "object": "file",
        "filename": safe_name,
        "content_type": resolved_mime,
        "bytes": total_bytes,
        "created_at": created_at,
    }


@app.delete("/v1/files/{file_id}", dependencies=[Depends(auth)])
async def delete_file(file_id: str):
    if not FILE_ID_PATTERN.match(file_id):
        raise HTTPException(404, "File not found")
    deleted = await asyncio.to_thread(delete_upload_record, file_id)
    if not deleted:
        raise HTTPException(404, "File not found")
    return {"id": file_id, "deleted": True}


@app.post("/v1/jobs", dependencies=[Depends(auth)], status_code=202)
def submit(req: JobRequest):
    provider, model = resolve_model_request(req.model, req.provider)
    mode = req.gateway_options.mode if req.gateway_options else _default_mode_for(provider, req.session_id)
    attachments = _resolve_attachments(req.file_ids, provider)
    if attachments:
        job_id = enqueue(req.prompt, model, req.session_id,
                         req.store_session, req.system_prompt, mode, provider,
                         attachments=attachments)
    else:
        job_id = enqueue(req.prompt, model, req.session_id,
                         req.store_session, req.system_prompt, mode, provider)
    return {"id": job_id, "status": "queued"}

@app.get("/v1/jobs/{job_id}", dependencies=[Depends(auth)])
def job_status(job_id: str):
    return public_job(fetch(job_id))

@app.post("/v1/chat/completions", dependencies=[Depends(auth)])
async def chat(req: ChatRequest):
    provider, model = resolve_model_request(req.model, req.provider)
    mode = req.gateway_options.mode if req.gateway_options else _default_mode_for(provider, req.session_id)
    max_history_messages = req.gateway_options.max_history_messages if req.gateway_options else 10
    if req.stream:
        raise HTTPException(400, "Streaming is not supported in MVP")
    if any(m.role not in ("system", "developer", "user", "assistant", "tool") for m in req.messages):
        raise HTTPException(400, "Unsupported message role")
    if req.session_id and req.messages[-1].role not in ("user", "tool"):
        raise HTTPException(400, "A continued session request must end with a user or tool message")
    system_parts = [req.system_prompt] if req.system_prompt else []
    for m in req.messages:
        if m.role in ("system", "developer"):
            text = extract_message_text(m.content)
            if text:
                system_parts.append(text)
    normalized_tools = normalize_openai_tools(req.tools)
    requested_tool_mode = req.gateway_options.tool_execution if req.gateway_options else None
    client_tools_active = resolve_client_tool_mode(
        mode, normalized_tools, req.tool_choice, requested_tool_mode, DEFAULT_TOOL_EXECUTION
    )
    if client_tools_active:
        system_parts.append(build_client_tools_instruction(normalized_tools, req.tool_choice))
    system_prompt = "\n\n".join(system_parts) or None
    conversation = [m for m in req.messages if m.role not in ("system", "developer")]
    if not conversation:
        raise HTTPException(400, "At least one user, assistant, or tool message is required")
    # Persistent threads already contain prior turns, so send only this turn on resume.
    # First-turn and stateless requests include the supplied transcript.
    prompt = format_conversation_prompt(
        conversation,
        session_id=req.session_id,
        mode=mode,
        max_history_messages=max_history_messages,
    )
    if len(prompt) > 60000:
        raise HTTPException(413, "Conversation too long")
    attachments = await asyncio.to_thread(_resolve_attachments, req.file_ids, provider)
    if not prompt.strip():
        if attachments:
            prompt = "Please inspect the attached file(s)."
        else:
            raise HTTPException(400, "Message content cannot be empty")
    if attachments:
        job_id = await asyncio.to_thread(enqueue, prompt, model, req.session_id,
                                         req.store_session, system_prompt, mode, provider,
                                         attachments=attachments)
    else:
        job_id = await asyncio.to_thread(enqueue, prompt, model, req.session_id,
                                         req.store_session, system_prompt, mode, provider)
    allowed_tool_names = {tool["name"] for tool in normalized_tools} if client_tools_active else set()
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        j = await asyncio.to_thread(fetch, job_id)
        if j["status"] == "completed":
            raw_result = j.get("result") or ""
            parsed_calls = (
                parse_client_tool_calls(raw_result, allowed_tool_names)
                if client_tools_active
                else None
            )
            if parsed_calls:
                choice_message: dict[str, Any] = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": parsed_calls,
                }
                finish_reason = "tool_calls"
            else:
                choice_message = {"role": "assistant", "content": raw_result}
                finish_reason = "stop"
            return {"id": "chatcmpl-" + job_id, "object": "chat.completion", "created": int(time.time()),
                    "model": req.model, "provider": _public_provider_id(provider), "session_id": j.get("session_id"),
                    "usage": j.get("usage"),
                    "choices": [{"index": 0, "message": choice_message, "finish_reason": finish_reason}]}
        if j["status"] in ("failed", "cancelled"):
            raise HTTPException(502, {"job_id": job_id, "error": j["error"] or j["status"]})
        await asyncio.sleep(0.8)
    raise HTTPException(504, {"message": "Chat timed out; inspect job via GET /v1/jobs/{id}", "job_id": job_id})

@app.get("/admin/overview", dependencies=[Depends(auth)])
def overview():
    jobs = []
    for key in redis_client.scan_iter(match="gateway:job:*"):
        job_id = key.rsplit(":", 1)[-1]
        job = _fetch(job_id)
        if job:
            jobs.append(job)
    jobs.sort(key=lambda job: job["created_at"] or "", reverse=True)
    counts = {}
    for job in jobs:
        counts[job["status"]] = counts.get(job["status"], 0) + 1
    registered = get_registered_providers()
    queue_depth = sum(redis_client.llen(f"gateway:jobs:{name}") for name in registered)
    return {"counts": counts, "jobs": [public_job(j) for j in jobs[:20]],
            "queue_depth": queue_depth, "model": "openai-default",
            "job_ttl_seconds": JOB_TTL_SECONDS,
            "gateway_version": app.version}

@app.get("/admin/jobs/{job_id}", dependencies=[Depends(auth)])
def admin_job(job_id: str):
    job = _fetch(job_id)
    if job is None:
        raise HTTPException(404, "Job not found or expired")
    return {**public_job(job), "events": job.get("events") or []}

@app.get("/admin/usage", dependencies=[Depends(auth)])
def usage(provider: str = "openai"):
    provider = validate_provider(provider)
    cache_key = f"gateway:provider:{provider}:usage"
    cached = redis_client.get(cache_key)
    if cached:
        return json.loads(cached)
    lock_key = f"{cache_key}:lock"
    lock_value = str(uuid.uuid4())
    if not redis_client.set(lock_key, lock_value, nx=True, ex=50):
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            cached = redis_client.get(cache_key)
            if cached:
                return json.loads(cached)
            time.sleep(0.25)
        raise HTTPException(503, f"Timed out waiting for {provider} usage refresh")
    try:
        result = session_control("usage", timeout_seconds=45, provider=provider)
        redis_client.setex(cache_key, 60, json.dumps(result))
        return result
    except Exception as exc:
        raise HTTPException(503, f"Could not read {provider} usage limits: {type(exc).__name__}") from exc
    finally:
        redis_client.eval("if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
                          1, lock_key, lock_value)

@app.get("/admin/cli-versions", dependencies=[Depends(auth)])
def admin_cli_versions(refresh: bool = False):
    registered = get_registered_providers()
    versions = []
    for name, descriptor in registered.items():
        cache_key = f"gateway:provider:{name}:version"
        info = None
        if not refresh:
            cached = redis_client.get(cache_key)
            if cached:
                try:
                    info = json.loads(cached)
                except (TypeError, json.JSONDecodeError):
                    info = None
        if info is None:
            try:
                info = control_request(name, "version", timeout_seconds=45)
                if isinstance(info, dict):
                    redis_client.setex(cache_key, 300, json.dumps(info))
            except Exception as exc:
                info = {
                    "provider": name,
                    "display_name": descriptor.get("display_name") or name,
                    "current_version": None,
                    "latest_version": None,
                    "update_available": False,
                    "can_update": True,
                    "error": f"Could not check version: {type(exc).__name__}",
                }
        item = dict(info) if isinstance(info, dict) else {"provider": name, "error": "Invalid version response"}
        item["provider"] = _public_provider_id(item.get("provider") or name)
        item.setdefault("display_name", descriptor.get("display_name") or name)
        versions.append(item)
    return {"versions": versions}


@app.post("/admin/cli-versions/{provider}/update", dependencies=[Depends(auth)])
def admin_update_cli(provider: str):
    internal_provider = validate_provider(provider)
    lock_key = f"gateway:provider:{internal_provider}:update:lock"
    lock_value = str(uuid.uuid4())
    if not redis_client.set(lock_key, lock_value, nx=True, ex=300):
        raise HTTPException(409, f"An update for {provider} is already in progress")
    try:
        result = control_request(internal_provider, "update", timeout_seconds=210)
        redis_client.delete(
            f"gateway:provider:{internal_provider}:version",
            f"gateway:provider:{internal_provider}:models",
        )
        item = dict(result) if isinstance(result, dict) else {"provider": internal_provider, "updated": True}
        item["provider"] = _public_provider_id(item.get("provider") or internal_provider)
        return item
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, f"Could not update {provider} CLI: {exc}") from exc
    finally:
        redis_client.eval(
            "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
            1,
            lock_key,
            lock_value,
        )


@app.get("/admin/sessions", dependencies=[Depends(auth)])
def admin_sessions():
    registered = get_registered_providers()
    sessions = []
    try:
        for name, descriptor in registered.items():
            caps = descriptor.get("capabilities", {})
            if not caps.get("supports_sessions", True):
                continue
            list_modes = caps.get("session_list_modes") or []
            if list_modes:
                for list_mode in list_modes:
                    items = session_control("list", mode=list_mode, provider=name)
                    for item in items:
                        item["provider"] = _public_provider_id(item.get("provider") or name)
                    sessions.extend(items)
            else:
                items = session_control("list", provider=name)
                for item in items:
                    item["provider"] = _public_provider_id(item.get("provider") or name)
                sessions.extend(items)
        return {"sessions": sessions}
    except Exception as exc:
        raise HTTPException(503, f"Could not list sessions: {type(exc).__name__}") from exc

@app.get("/admin/sessions/{session_id}", dependencies=[Depends(auth)])
def admin_session_history(session_id: str, mode: Literal["chat", "agent"] = "agent",
                          provider: str = "openai"):
    provider = validate_provider(provider)
    try:
        return session_control("history", session_id, mode, provider=provider)
    except Exception as exc:
        raise HTTPException(503, f"Could not read {provider} session: {type(exc).__name__}") from exc

@app.delete("/admin/sessions/{session_id}", dependencies=[Depends(auth)])
def delete_admin_session(session_id: str, mode: Literal["chat", "agent"] = "agent",
                         provider: str = "openai"):
    provider = validate_provider(provider)
    try:
        session_control("delete", session_id, mode, provider=provider)
        return {"id": session_id, "deleted": True}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, f"Could not delete {provider} session: {type(exc).__name__}") from exc
