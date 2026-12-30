import json
import os
import re
import tempfile
import time
import uuid
from datetime import datetime, timezone

from redis import Redis

REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
JOB_TTL_SECONDS = max(60, int(os.environ.get("JOB_TTL_SECONDS", "3600")))
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", os.path.join(tempfile.gettempdir(), "gateway_uploads"))
UPLOAD_MAX_BYTES = max(1, int(os.environ.get("UPLOAD_MAX_BYTES", str(50 * 1024 * 1024))))
UPLOAD_TTL_SECONDS = max(60, int(os.environ.get("UPLOAD_TTL_SECONDS", "3600")))
redis_client = Redis.from_url(REDIS_URL, decode_responses=True)

PROVIDERS_REGISTRY_KEY = "gateway:providers:registry"

ALLOWED_MEDIA_MIME_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "video/quicktime": ".mov",
    "video/x-matroska": ".mkv",
    "video/mpeg": ".mpeg",
    "video/x-msvideo": ".avi",
}

ALLOWED_MEDIA_EXTENSIONS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".mpeg": "video/mpeg",
    ".mpg": "video/mpeg",
    ".avi": "video/x-msvideo",
}

FILE_ID_PATTERN = re.compile(r"^file_[0-9a-f]{32}$")

# Fallback descriptors used before a worker registers itself (or in unit tests).
DEFAULT_PROVIDER_DESCRIPTORS = {
    "codex": {
        "name": "codex",
        "display_name": "Codex CLI",
        "capabilities": {
            "modes": ["chat", "agent"],
            "default_mode": "chat",
            "supports_system_prompt": True,
            "supports_sessions": True,
            "supports_session_history": True,
            "supports_session_delete": True,
            "supports_usage_quota": True,
            "supports_model_discovery": True,
            "supports_attachments": True,
            "supports_video_attachments": False,
            "session_list_modes": ["agent", "chat"],
        },
    },
    "agy": {
        "name": "agy",
        "display_name": "Antigravity CLI (agy)",
        "capabilities": {
            "modes": ["chat", "agent"],
            "default_mode": "chat",
            "supports_system_prompt": True,
            "supports_sessions": True,
            "supports_session_history": True,
            "supports_session_delete": True,
            "supports_usage_quota": True,
            "supports_model_discovery": True,
            "supports_attachments": True,
            "supports_video_attachments": True,
            "session_list_modes": [],
        },
    },
}


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def get_registered_providers() -> dict[str, dict]:
    """Read active provider descriptors from Redis, falling back to configured defaults."""
    try:
        raw = redis_client.hgetall(PROVIDERS_REGISTRY_KEY)
    except Exception:
        raw = {}
    if raw:
        providers = {}
        for name, payload in raw.items():
            try:
                providers[name] = json.loads(payload)
            except (TypeError, json.JSONDecodeError):
                continue
        if providers:
            return providers
    return {k: dict(v) for k, v in DEFAULT_PROVIDER_DESCRIPTORS.items()}


def sanitize_filename(name: str | None) -> str:
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    if not base:
        return "upload"
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    if not cleaned:
        return "upload"
    return cleaned[:120]


def save_upload_record(file_id: str, metadata: dict) -> None:
    redis_client.set(
        f"gateway:file:{file_id}",
        json.dumps(metadata, ensure_ascii=False),
        ex=UPLOAD_TTL_SECONDS,
    )


def get_upload_record(file_id: str) -> dict | None:
    raw = redis_client.get(f"gateway:file:{file_id}")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (TypeError, json.JSONDecodeError):
        return None


def delete_upload_record(file_id: str) -> bool:
    record = get_upload_record(file_id)
    deleted = bool(redis_client.delete(f"gateway:file:{file_id}"))
    if record and isinstance(record.get("path"), str):
        try:
            os.remove(record["path"])
        except FileNotFoundError:
            pass
        except OSError:
            pass
    return deleted or (record is not None)


def cleanup_expired_uploads(
    upload_dir: str | None = None,
    ttl_seconds: int | None = None,
) -> int:
    target_dir = upload_dir or UPLOAD_DIR
    ttl = UPLOAD_TTL_SECONDS if ttl_seconds is None else ttl_seconds
    if not os.path.isdir(target_dir):
        return 0
    cutoff = time.time() - max(0, ttl)
    removed = 0
    try:
        entries = list(os.scandir(target_dir))
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith("file_"):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                os.remove(entry.path)
                removed += 1
        except OSError:
            continue
    return removed


def enqueue(prompt: str, model: str | None, session_id: str | None = None,
            store_session: bool = False, system_prompt: str | None = None,
            mode: str = "chat", provider: str = "codex",
            attachments: list[dict] | None = None):
    job_id = str(uuid.uuid4())
    now = utcnow()
    job = {"id": job_id, "status": "queued", "prompt": prompt, "model": model or "",
           "session_id": session_id or "", "store_session": "1" if store_session else "0",
           "system_prompt": system_prompt or "",
           "mode": mode,
           "provider": provider,
           "created_at": now, "finished_at": "", "result": "", "error": "", "duration_ms": ""}
    if attachments:
        job["attachments"] = json.dumps(attachments, ensure_ascii=False)
    with redis_client.pipeline(transaction=True) as pipe:
        pipe.hset(f"gateway:job:{job_id}", mapping=job)
        pipe.expire(f"gateway:job:{job_id}", JOB_TTL_SECONDS)
        pipe.lpush(f"gateway:jobs:{provider}", job_id)
        pipe.execute()
    return job_id


def fetch(job_id: str):
    job = redis_client.hgetall(f"gateway:job:{job_id}")
    if not job:
        return None
    try:
        usage = json.loads(job.get("usage") or job.get("agy_usage") or "") or None
    except json.JSONDecodeError:
        usage = None
    try:
        parsed_events = json.loads(job.get("events") or "") if job.get("events") else []
    except (TypeError, json.JSONDecodeError):
        parsed_events = []
    events = parsed_events if isinstance(parsed_events, list) else []
    return {"id": job["id"], "status": job["status"], "model": job.get("model") or None,
            "provider": job.get("provider") or "codex",
            "session_id": job.get("session_id") or None,
            "usage": usage,
            "events": events,
            "result": job.get("result") or None, "error": job.get("error") or None,
            "duration_ms": int(job["duration_ms"]) if job.get("duration_ms") else None,
            "created_at": job.get("created_at") or None, "finished_at": job.get("finished_at") or None}


def public_job(job):
    result = dict(job)
    result.pop("events", None)
    if result.get("provider") == "codex":
        result["provider"] = "openai"
    return result


def control_request(provider: str, operation: str, session_id: str | None = None,
                    mode: str = "agent", timeout_seconds: int = 100):
    request_id = str(uuid.uuid4())
    response_key = f"gateway:provider:{provider}:control:response:{request_id}"
    redis_client.lpush(f"gateway:provider:{provider}:control:requests", json.dumps({
        "request_id": request_id, "operation": operation, "session_id": session_id, "mode": mode
    }))
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        response = redis_client.get(response_key)
        if response:
            redis_client.delete(response_key)
            payload = json.loads(response)
            if payload.get("error"):
                raise RuntimeError(payload["error"])
            return payload.get("result")
        time.sleep(0.2)
    redis_client.delete(response_key)
    raise TimeoutError(f"Timed out waiting for {provider} {operation}")


def get_model_catalog(provider: str = "codex", timeout_seconds: int = 100):
    cache_key = f"gateway:provider:{provider}:models"
    cached = redis_client.get(cache_key)
    if cached:
        return json.loads(cached)
    models = control_request(provider, "models", timeout_seconds=timeout_seconds)
    redis_client.setex(cache_key, 300, json.dumps(models))
    return models


def session_control(operation: str, session_id: str | None = None, mode: str = "agent",
                    timeout_seconds: int = 100, provider: str = "codex"):
    return control_request(provider, operation, session_id=session_id, mode=mode,
                           timeout_seconds=timeout_seconds)
