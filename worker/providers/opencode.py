from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from .base import (
    BaseCLIProvider,
    ExecutionRequest,
    ExecutionResult,
    ProviderCapabilities,
    append_trace_event,
    npm_cli_version_info,
    run_npm_cli_update,
    trace_cli_streams,
    truncate_single_line,
    worker_trace_enabled,
    workspace_context,
)
from .mcp_sync import sync_opencode_mcp_config
from .session_store import GatewaySessionStore

OPENCODE_SESSION_MESSAGE_LIMIT = 80
OPENCODE_SESSION_ID_RE = re.compile(r"[a-zA-Z0-9_-]{4,128}")
OPENCODE_BLOCKED_ENV = frozenset({
    "CODEX_HOME",
    "AGY_ADC_AUTH",
})


OPENCODE_CHAT_CONFIG = json.dumps({
    "permission": {"*": "deny"},
})


def opencode_environment(mode: str = "chat") -> dict[str, str]:
    overrides = {"OPENCODE_CONFIG_CONTENT": OPENCODE_CHAT_CONFIG} if mode == "chat" else None
    return BaseCLIProvider.sanitize_env(
        extra_blocked=OPENCODE_BLOCKED_ENV,
        overrides=overrides,
        mode=mode,
    )


def opencode_data_home() -> str:
    xdg_data = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.environ.get("HOME", "/home/node"), ".local", "share"
    )
    return os.path.join(xdg_data, "opencode")


def opencode_session_index_path() -> str:
    return os.path.join(opencode_data_home(), "gateway_sessions.json")


_SESSION_STORE = GatewaySessionStore(
    index_path_fn=opencode_session_index_path,
    message_limit=OPENCODE_SESSION_MESSAGE_LIMIT,
)


_FILTER_ALIASES = {
    "go": "opencode-go",
    "zen": "opencode",
}


def parse_model_filter(raw: str | None = None) -> set[str] | None:
    value = raw if raw is not None else os.environ.get("OPENCODE_MODEL_FILTER", "")
    cleaned = value.strip().lower()
    if not cleaned or cleaned == "all":
        return None
    prefixes = set()
    for part in cleaned.split(","):
        token = part.strip().rstrip("/")
        if not token:
            continue
        prefixes.add(_FILTER_ALIASES.get(token, token))
    return prefixes or None


def resolve_opencode_model(model: str | None, model_filter: str | None = None) -> str | None:
    if not model or "/" in model:
        return model
    prefixes = parse_model_filter(model_filter)
    if prefixes and len(prefixes) == 1:
        return f"{next(iter(prefixes))}/{model}"
    return model


def read_models_from_opencode(timeout: int = 60, model_filter: str | None = None) -> list[dict[str, Any]]:
    process = subprocess.run(
        ["opencode", "models"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=min(timeout, 60),
        check=False,
        env=opencode_environment(),
    )
    if process.returncode != 0:
        raise RuntimeError("opencode model discovery failed")
    allowed_prefixes = parse_model_filter(model_filter)
    models = []
    seen = set()
    for line in process.stdout.splitlines():
        token = line.strip().split(None, 1)[0] if line.strip() else ""
        if (
            token
            and re.fullmatch(r"[a-zA-Z0-9._-]+/[a-zA-Z0-9._:-]+", token)
            and token not in seen
        ):
            provider_prefix = token.split("/", 1)[0].lower()
            if allowed_prefixes is not None and provider_prefix not in allowed_prefixes:
                continue
            seen.add(token)
            models.append({"id": token, "name": token, "is_default": False})
    if not models:
        raise RuntimeError("opencode returned an empty model catalog")
    return models


def _extract_opencode_output(stdout: str) -> tuple[str, str | None, dict[str, Any], str | None]:
    texts: list[str] = []
    session_id: str | None = None
    usage: dict[str, Any] = {}
    error_type: str | None = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not session_id and isinstance(event.get("sessionID"), str):
            session_id = event["sessionID"]
        part = event.get("part") or {}
        event_type = event.get("type")
        if event_type == "text":
            chunk = part.get("text")
            if isinstance(chunk, str) and chunk:
                texts.append(chunk)
        elif event_type == "error":
            err = event.get("error")
            if isinstance(err, dict):
                name = str(err.get("name") or "error")
                data_msg = (err.get("data") or {}).get("message") if isinstance(err.get("data"), dict) else None
                msg = data_msg or err.get("message") or ""
                error_type = f"{name}: {msg}"[:180] if msg else name[:120]
            elif err:
                error_type = str(err)[:120]
        elif event_type == "step_finish":
            tokens = part.get("tokens") or {}
            cache = tokens.get("cache") or {}
            if tokens:
                usage = {
                    "input_tokens": tokens.get("input"),
                    "output_tokens": tokens.get("output"),
                    "thinking_tokens": tokens.get("reasoning"),
                    "cache_read_tokens": cache.get("read"),
                }
    return "".join(texts).strip(), session_id, usage, error_type


def run_opencode_turn(
    prompt: str,
    model: str | None,
    session_id: str | None = None,
    system_prompt: str | None = None,
    persist: bool = False,
    mode: str = "chat",
    timeout: int = 120,
    *,
    job_id: str | None = None,
    trace_events: list[dict[str, Any]] | None = None,
    attachments: list[dict[str, Any]] | None = None,
) -> tuple[str, str | None, dict[str, Any]]:
    formatted_prompt = prompt
    if system_prompt:
        formatted_prompt = f"System instructions:\n{system_prompt}\n\nUser request:\n{prompt}"

    trace_enabled = worker_trace_enabled()
    cli_start = time.monotonic()
    with workspace_context("opencode-job-", tempfile.TemporaryDirectory) as workdir:
        staging_dir: str | None = None
        try:
            resolved_model = resolve_opencode_model(model)
            command = ["opencode", "run", "--format", "json"]
            if mode == "chat":
                command.append("--pure")
            if resolved_model:
                command.extend(["--model", resolved_model])
            if session_id:
                command.extend(["--session", session_id])
            if attachments:
                staging_dir = os.path.join(
                    workdir,
                    ".gateway_attachments",
                    f"{job_id or uuid.uuid4().hex}",
                )
                os.makedirs(staging_dir, exist_ok=True)
                for idx, item in enumerate(attachments, start=1):
                    src_path = item.get("path")
                    if not isinstance(src_path, str) or not os.path.isfile(src_path):
                        raise RuntimeError(
                            f"Attachment file not found: {item.get('filename') or item.get('id') or src_path}"
                        )
                    base = os.path.basename((item.get("filename") or os.path.basename(src_path)).replace("\\", "/")).strip()
                    safe_name = (re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._") or "file")[:120]
                    staged_path = os.path.join(staging_dir, f"{idx:02d}_{safe_name}")
                    shutil.copy2(src_path, staged_path)
                    command.extend(["--file", staged_path])
            safe_command = [*command, "--", "<prompt>"]
            command.extend(["--", formatted_prompt])

            append_trace_event(
                trace_events,
                "cli_start",
                provider="opencode",
                mode=mode,
                model=resolved_model or "default",
                persist=persist,
                resume=bool(session_id),
                workspace=workdir,
                command=safe_command,
                prompt_chars=len(prompt),
                system_prompt_chars=len(system_prompt or ""),
                attachment_count=len(attachments or ()),
            )
            if trace_enabled:
                print(
                    f"trace job={job_id or '-'} provider=opencode stage=cli_start mode={mode} "
                    f"model={resolved_model or 'default'} persist={persist} resume={bool(session_id)} "
                    f"workspace={workdir} prompt_chars={len(prompt)} "
                    f"system_chars={len(system_prompt or '')} attachments={len(attachments or ())} "
                    f"cmd={json.dumps(safe_command)}",
                    flush=True,
                )

            process = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                cwd=workdir,
                capture_output=True,
                text=True,
                timeout=timeout + 30,
                check=False,
                env=opencode_environment(mode),
            )
        finally:
            if staging_dir:
                shutil.rmtree(staging_dir, ignore_errors=True)

    duration_ms = int((time.monotonic() - cli_start) * 1000)
    stdout_text = getattr(process, "stdout", "") or ""
    stderr_text = getattr(process, "stderr", "") or ""
    trace_cli_streams(job_id, "opencode", stdout_text, stderr_text)

    answer, detected_session_id, usage, error_type = _extract_opencode_output(stdout_text)
    stderr_tail = truncate_single_line(stderr_text[-1000:], 400) if stderr_text.strip() else ""
    append_trace_event(
        trace_events,
        "cli_exit",
        provider="opencode",
        rc=process.returncode,
        duration_ms=duration_ms,
        has_answer=bool(answer),
        answer_chars=len(answer),
        error=error_type,
        usage=usage or None,
        stderr_tail=stderr_tail or None,
    )
    if trace_enabled:
        print(
            f"trace job={job_id or '-'} provider=opencode stage=cli_exit rc={process.returncode} "
            f"duration_ms={duration_ms} has_answer={bool(answer)} error={error_type or 'none'} "
            f"stderr={stderr_tail or 'none'}",
            flush=True,
        )
    if process.returncode != 0 or not answer:
        summary = (
            f"rc={process.returncode} duration_ms={duration_ms} has_answer={bool(answer)} "
            f"error={error_type or 'none'} stderr={stderr_tail or 'none'}"
        )
        print(f"opencode run failed: {summary}", flush=True)
        raise RuntimeError(f"opencode did not complete successfully ({summary})")
    returned_session_id = (detected_session_id or session_id) if persist else None
    return answer, returned_session_id, usage


def _opencode_epoch_to_iso(value: Any) -> str | None:
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    ts_seconds = value / 1000.0 if value > 1e11 else float(value)
    try:
        return datetime.fromtimestamp(ts_seconds, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _parse_opencode_export_messages(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list):
        return []
    messages: list[dict[str, Any]] = []
    for item in raw_messages:
        if not isinstance(item, dict):
            continue
        info = item.get("info") if isinstance(item.get("info"), dict) else {}
        role = info.get("role")
        if role not in ("user", "assistant"):
            continue
        parts = item.get("parts") if isinstance(item.get("parts"), list) else []
        text_chunks: list[str] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            if part.get("type") != "text":
                continue
            if part.get("synthetic") or part.get("ignored"):
                continue
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                text_chunks.append(text.strip())
        content = "\n".join(text_chunks).strip()
        if not content:
            continue
        entry: dict[str, Any] = {"role": role, "content": content}
        time_info = info.get("time") if isinstance(info.get("time"), dict) else {}
        created_at = _opencode_epoch_to_iso(time_info.get("created") or time_info.get("completed"))
        if created_at:
            entry["created_at"] = created_at
        messages.append(entry)
    return messages


def read_opencode_session_history(session_id: str) -> dict[str, Any]:
    """Read full conversation history via `opencode export <session_id>`, falling back to GatewaySessionStore."""
    if OPENCODE_SESSION_ID_RE.fullmatch(session_id):
        try:
            process = subprocess.run(
                ["opencode", "export", session_id],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                env=opencode_environment(),
            )
            stdout = (process.stdout or "").strip()
            if process.returncode == 0 and stdout:
                # Some CLI versions may print preamble lines before the JSON object.
                json_start = stdout.find("{")
                if json_start >= 0:
                    payload = json.loads(stdout[json_start:])
                    messages = _parse_opencode_export_messages(payload)
                    if messages:
                        return {
                            "id": session_id,
                            "provider": "opencode",
                            "messages": messages,
                            "source": "native",
                        }
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            print(f"opencode native export failed for {session_id}: {exc}", flush=True)
    return _SESSION_STORE.get_history("opencode", session_id)


def delete_opencode_session(session_id: str) -> dict[str, Any]:
    if not OPENCODE_SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("Invalid OpenCode session ID")
    process = subprocess.run(
        ["opencode", "session", "delete", session_id],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=opencode_environment(),
    )
    has_index_entry = _SESSION_STORE.has_session(session_id)
    if process.returncode != 0 and not has_index_entry:
        raise RuntimeError("opencode session delete failed")
    _SESSION_STORE.remove_session(session_id)
    return {"id": session_id, "deleted": True}


class OpenCodeProvider(BaseCLIProvider):
    name = "opencode"
    display_name = "OpenCode CLI"
    capabilities = ProviderCapabilities(
        modes=("chat", "agent"),
        default_mode="chat",
        supports_system_prompt=True,
        supports_sessions=True,
        supports_session_history=True,
        supports_session_delete=True,
        supports_usage_quota=False,
        supports_model_discovery=True,
        supports_attachments=True,
        supports_video_attachments=True,
    )

    def startup_init(self) -> None:
        sync_opencode_mcp_config()

    def execute_turn(self, req: ExecutionRequest) -> ExecutionResult:
        timeout = req.timeout_seconds or self.timeout
        persist = req.store_session or bool(req.session_id)
        answer, returned_session_id, usage = run_opencode_turn(
            req.prompt,
            req.model,
            req.session_id,
            req.system_prompt,
            persist=persist,
            mode=req.mode,
            timeout=timeout,
            job_id=req.job_id,
            trace_events=req.trace_events,
            attachments=req.attachments or None,
        )
        if returned_session_id and persist:
            recorded_prompt = req.prompt
            if req.attachments:
                names = ", ".join(
                    str(item.get("filename") or item.get("id") or "file")
                    for item in req.attachments
                )
                recorded_prompt = f"[Attached: {names}]\n{req.prompt}"
            _SESSION_STORE.record_turn(
                "opencode",
                returned_session_id,
                recorded_prompt,
                answer,
                req.model,
                req.mode,
            )
        return ExecutionResult(text=answer, session_id=returned_session_id, usage=usage)

    def list_models(self) -> list[dict[str, Any]]:
        return read_models_from_opencode(timeout=self.timeout)

    def session_control(
        self,
        operation: str,
        session_id: str | None = None,
        mode: str = "agent",
    ) -> Any:
        if operation == "list":
            return _SESSION_STORE.list_sessions()
        if operation == "history" and session_id:
            return read_opencode_session_history(session_id)
        if operation == "delete" and session_id:
            return delete_opencode_session(session_id)
        raise ValueError(f"Unsupported OpenCode session operation: {operation}")

    def get_version_info(self) -> dict[str, Any]:
        return npm_cli_version_info(self.name, self.display_name, "opencode", "opencode-ai")

    def update_cli(self) -> dict[str, Any]:
        return run_npm_cli_update(self.name, self.display_name, "opencode", "opencode-ai")
