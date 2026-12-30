from __future__ import annotations

import os
import re
import subprocess
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


def worker_trace_enabled() -> bool:
    """Return True when verbose worker CLI tracing is enabled via WORKER_TRACE."""
    return os.environ.get("WORKER_TRACE", "false").lower() in ("1", "true", "yes", "on")


def truncate_single_line(text: Any, limit: int) -> str:
    """Collapse whitespace to single spaces and truncate to `limit` characters."""
    normalized = " ".join(str(text).split())
    if len(normalized) <= limit:
        return normalized
    return normalized[:limit] + "...[truncated]"


def append_trace_event(
    trace_events: list[dict[str, Any]] | None,
    stage: str,
    **fields: Any,
) -> None:
    """Record a timestamped diagnostic event when a trace buffer is attached."""
    if trace_events is None:
        return
    event: dict[str, Any] = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "stage": stage,
    }
    for key, value in fields.items():
        if value is not None:
            event[key] = value
    trace_events.append(event)


def trace_cli_streams(
    job_id: str | None,
    provider_name: str,
    stdout_text: str,
    stderr_text: str,
) -> None:
    """Print bounded CLI stdout/stderr lines when WORKER_TRACE is enabled."""
    if not worker_trace_enabled():
        return
    job_label = job_id or "-"
    for idx, line in enumerate(stdout_text.splitlines(), 1):
        if idx <= 100:
            print(
                f"trace job={job_label} provider={provider_name} stage=stdout_line idx={idx} "
                f"raw={truncate_single_line(line, 2000)}",
                flush=True,
            )
        elif idx == 101:
            print(
                f"trace job={job_label} provider={provider_name} stage=stdout_truncated "
                "note='more than 100 stdout lines'",
                flush=True,
            )
            break
    if stderr_text.strip():
        print(
            f"trace job={job_label} provider={provider_name} stage=stderr "
            f"text={truncate_single_line(stderr_text[-4000:], 4000)}",
            flush=True,
        )

# Gateway-internal and cross-provider credential keys that must never leak into a CLI subprocess.
COMMON_BLOCKED_ENV = frozenset({
    "GATEWAY_API_KEY",
    "DATABASE_URL",
    "POSTGRES_PASSWORD",
    "REDIS_URL",
})

# n8n integration credentials/URLs are stripped in chat mode and available only in agent mode.
CHAT_ONLY_BLOCKED_ENV = frozenset({
    "N8N_MCP_URL",
    "N8N_MCP_BEARER_TOKEN",
    "N8N_MCP_AUTH_HEADER",
    "N8N_WEBHOOK_BASE_URL",
    "N8N_WEBHOOK_TOKEN",
    "N8N_WEBHOOK_AUTH_HEADER",
    "N8N_WEBHOOK_TOOLS_FILE",
    "N8N_WEBHOOK_TOOLS_JSON",
})


WORKSPACE_SKILLS_SUBDIR = os.path.join(".agents", "skills")
WORKSPACE_ARTIFACTS_SUBDIR = "artifacts"

_DEFAULT_WORKSPACE_AGENTS_MD = """# Shared CLI Workspace

This workspace is shared across all enabled CLI providers (`codex`, `agy`, `opencode`).

## Directory Conventions

- **Skills:** `.agents/skills/<skill-name>/SKILL.md`
  - When asked to create or update a reusable skill, create a folder under `.agents/skills/<skill-name>/` with a `SKILL.md` file starting with YAML frontmatter (`name` and `description`).
  - Place any helper scripts or reference docs inside that skill folder (e.g. `scripts/`, `references/`).
- **Generated Artifacts:** `artifacts/`
  - Save generated files, media, rendered videos, or exports under `artifacts/` so they are easy to locate and persist across runs.
"""


def ensure_workspace_layout(workspace_dir: str) -> dict[str, str]:
    """Ensure shared skills, artifacts, and starter AGENTS.md exist in workspace_dir."""
    skills_dir = os.path.join(workspace_dir, WORKSPACE_SKILLS_SUBDIR)
    artifacts_dir = os.path.join(workspace_dir, WORKSPACE_ARTIFACTS_SUBDIR)
    agents_md = os.path.join(workspace_dir, "AGENTS.md")

    os.makedirs(skills_dir, exist_ok=True)
    os.makedirs(artifacts_dir, exist_ok=True)
    if not os.path.exists(agents_md):
        with open(agents_md, "w", encoding="utf-8") as f:
            f.write(_DEFAULT_WORKSPACE_AGENTS_MD)

    return {
        "workspace": workspace_dir,
        "skills_dir": skills_dir,
        "artifacts_dir": artifacts_dir,
        "agents_md": agents_md,
    }


def resolve_workspace_dir() -> str | None:
    """Return configured shared workspace path, ensuring its layout exists if set."""
    raw = os.environ.get("CLI_WORKSPACE_DIR", "").strip()
    if not raw:
        return None
    os.makedirs(raw, exist_ok=True)
    ensure_workspace_layout(raw)
    return raw


@contextmanager
def workspace_context(
    prefix: str,
    temp_dir_factory: Any = tempfile.TemporaryDirectory,
) -> Iterator[str]:
    """Yield shared CLI_WORKSPACE_DIR when configured, or a temporary directory."""
    shared = resolve_workspace_dir()
    if shared:
        yield shared
        return
    with temp_dir_factory(prefix=prefix) as tmpdir:
        yield tmpdir


def agent_network_enabled() -> bool:
    """Return True when CLI agent mode is allowed to reach Docker/network endpoints."""
    return os.environ.get("AGENT_ALLOW_NETWORK", "true").lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class ProviderCapabilities:
    """Declares what features a CLI provider supports so API/UI can adapt dynamically."""

    modes: tuple[str, ...] = ("chat",)
    default_mode: str = "chat"
    supports_system_prompt: bool = True
    supports_sessions: bool = False
    supports_session_history: bool = False
    supports_session_delete: bool = False
    supports_usage_quota: bool = False
    supports_model_discovery: bool = True
    supports_attachments: bool = False
    supports_video_attachments: bool = False
    session_list_modes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "modes": list(self.modes),
            "default_mode": self.default_mode,
            "supports_system_prompt": self.supports_system_prompt,
            "supports_sessions": self.supports_sessions,
            "supports_session_history": self.supports_session_history,
            "supports_session_delete": self.supports_session_delete,
            "supports_usage_quota": self.supports_usage_quota,
            "supports_model_discovery": self.supports_model_discovery,
            "supports_attachments": self.supports_attachments,
            "supports_video_attachments": self.supports_video_attachments,
            "session_list_modes": list(self.session_list_modes),
        }


@dataclass
class ExecutionRequest:
    prompt: str
    model: str | None = None
    mode: str = "chat"
    session_id: str | None = None
    store_session: bool = False
    system_prompt: str | None = None
    timeout_seconds: int = 120
    job_id: str | None = None
    trace_events: list[dict[str, Any]] | None = None
    attachments: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ExecutionResult:
    text: str
    session_id: str | None = None
    usage: dict[str, Any] | None = None


class BaseCLIProvider(ABC):
    """Unified contract for all AI CLI adapters in the gateway worker."""

    name: str
    display_name: str
    capabilities: ProviderCapabilities

    def __init__(self, redis_client: Any, timeout_seconds: int = 120):
        self.redis = redis_client
        self.timeout = timeout_seconds

    @staticmethod
    def sanitize_env(
        extra_blocked: frozenset[str] = frozenset(),
        overrides: dict[str, str] | None = None,
        mode: str | None = None,
    ) -> dict[str, str]:
        blocked = COMMON_BLOCKED_ENV | extra_blocked
        if mode == "chat":
            blocked = blocked | CHAT_ONLY_BLOCKED_ENV
        env = {k: v for k, v in os.environ.items() if k not in blocked}
        if mode:
            env["GATEWAY_CLI_MODE"] = mode
        if overrides:
            env.update(overrides)
        return env

    def startup_init(self) -> None:
        """Optional one-time initialization when the worker starts."""

    @abstractmethod
    def execute_turn(self, req: ExecutionRequest) -> ExecutionResult:
        """Execute a single prompt turn and return normalized output."""

    @abstractmethod
    def list_models(self) -> list[dict[str, Any]]:
        """Return [{"id": str, "name": str, "is_default": bool}, ...]."""

    def session_control(
        self,
        operation: str,
        session_id: str | None = None,
        mode: str = "agent",
    ) -> Any:
        """Handle control operations: list, history, delete, usage."""
        raise ValueError(f"Unsupported operation '{operation}' for provider '{self.name}'")

    def get_version_info(self) -> dict[str, Any]:
        """Return current and latest CLI version metadata for this provider."""
        return {
            "provider": self.name,
            "display_name": self.display_name,
            "current_version": None,
            "latest_version": None,
            "update_available": False,
            "can_update": False,
            "package_name": None,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "error": f"Version check not implemented for {self.name}",
        }

    def update_cli(self) -> dict[str, Any]:
        """Update the underlying CLI binary to the latest version."""
        raise ValueError(f"Unsupported CLI update for provider '{self.name}'")


_SEMVER_RE = re.compile(r"v?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)")


def extract_version_string(text: str | None, *, strict_semver: bool = False) -> str | None:
    """Extract the first semver-like version string from CLI output."""
    if not text:
        return None
    match = _SEMVER_RE.search(text)
    if match:
        return match.group(1)
    if strict_semver:
        return None
    first_line = text.strip().splitlines()[0].strip() if text.strip() else ""
    return first_line[:64] if first_line else None


def _parse_version_tuple(version: str | None) -> tuple[int, ...] | None:
    if not version:
        return None
    core = version.lstrip("v").split("-", 1)[0].split("+", 1)[0]
    parts = core.split(".")
    if not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def is_newer_version(current: str | None, latest: str | None) -> bool:
    """Return True when `latest` appears strictly newer than `current`."""
    if not current or not latest:
        return False
    cur_t = _parse_version_tuple(current)
    lat_t = _parse_version_tuple(latest)
    if cur_t is None or lat_t is None:
        return False
    return lat_t > cur_t


def probe_cli_version(command: list[str], timeout: int = 15) -> str | None:
    """Run a CLI version command and return the parsed version string."""
    try:
        proc = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    return extract_version_string(combined, strict_semver=True) or extract_version_string(combined)


def probe_npm_latest_version(package_name: str, timeout: int = 20) -> str | None:
    """Query npm registry for the latest version of a package."""
    try:
        proc = subprocess.run(
            ["npm", "view", package_name, "version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return extract_version_string(proc.stdout or "", strict_semver=True)


def npm_cli_version_info(
    provider_name: str,
    display_name: str,
    binary: str,
    package_name: str,
) -> dict[str, Any]:
    current = probe_cli_version([binary, "--version"])
    latest = probe_npm_latest_version(package_name)
    error = None
    if not current:
        error = f"Could not determine installed {binary} version"
    return {
        "provider": provider_name,
        "display_name": display_name,
        "current_version": current,
        "latest_version": latest,
        "update_available": is_newer_version(current, latest),
        "can_update": True,
        "package_name": package_name,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "error": error,
    }


def run_npm_cli_update(
    provider_name: str,
    display_name: str,
    binary: str,
    package_name: str,
    timeout: int = 180,
) -> dict[str, Any]:
    previous = probe_cli_version([binary, "--version"])
    env = os.environ.copy()
    env.setdefault("NPM_CONFIG_PREFIX", "/home/node/.npm-global")
    proc = subprocess.run(
        ["npm", "install", "-g", f"{package_name}@latest"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        detail = truncate_single_line(proc.stderr or proc.stdout or f"exit {proc.returncode}", 400)
        raise RuntimeError(f"npm update failed for {package_name}: {detail}")
    info = npm_cli_version_info(provider_name, display_name, binary, package_name)
    current = info.get("current_version")
    return {
        **info,
        "previous_version": previous,
        "updated": bool(previous != current or proc.returncode == 0),
        "output": truncate_single_line(proc.stdout or "", 300) or None,
    }
