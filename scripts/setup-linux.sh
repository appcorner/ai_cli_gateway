#!/usr/bin/env bash
set -euo pipefail

REPO_URL="https://github.com/appcorner/ai_cli_gateway.git"
BRANCH="main"
INSTALL_DIR=""
GATEWAY_API_KEY=""
ENABLED_PROVIDERS=""
VPS_MODE=0
NO_CACHE=0
SKIP_BUILD=0
SKIP_PULL=0
SKIP_LOGIN=0
AUTO_INSTALL=0

usage() {
  cat <<'EOF'
Usage: ./scripts/setup-linux.sh [options]

Automated Linux / VPS setup and update script for AI CLI Gateway from Git.
Safe to re-run for updates: existing .env and Docker auth/workspace volumes are preserved.

Options:
  --repo-url <url>      Git repository URL (default: https://github.com/appcorner/ai_cli_gateway.git)
  --branch <name>       Git branch to deploy (default: main)
  --dir <path>          Install directory (default: auto-detect repo root or $HOME/ai_cli_gateway)
  --api-key <key>       Explicit GATEWAY_API_KEY (otherwise randomly generated if missing)
  --providers <list>    Set ENABLED_PROVIDERS (e.g. codex,agy,opencode)
  --vps                 Include docker-compose.vps.yml (if present) and ensure webproxy network exists
  --no-cache            Build Docker images with --no-cache
  --skip-build          Skip docker compose build
  --skip-pull           Skip git pull when updating an existing repository
  --skip-login          Skip interactive CLI sign-in prompts
  --auto-install        Auto-install Git and Docker Engine if missing (uses apt/dnf/yum + get.docker.com)
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo-url)
      REPO_URL="${2:?Missing value for --repo-url}"
      shift 2
      ;;
    --branch)
      BRANCH="${2:?Missing value for --branch}"
      shift 2
      ;;
    --dir)
      INSTALL_DIR="${2:?Missing value for --dir}"
      shift 2
      ;;
    --api-key)
      GATEWAY_API_KEY="${2:?Missing value for --api-key}"
      shift 2
      ;;
    --providers)
      ENABLED_PROVIDERS="${2:?Missing value for --providers}"
      shift 2
      ;;
    --vps)
      VPS_MODE=1
      shift
      ;;
    --no-cache)
      NO_CACHE=1
      shift
      ;;
    --skip-build)
      SKIP_BUILD=1
      shift
      ;;
    --skip-pull)
      SKIP_PULL=1
      shift
      ;;
    --skip-login)
      SKIP_LOGIN=1
      shift
      ;;
    --auto-install)
      AUTO_INSTALL=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[ERROR] Unknown option: $1" >&2
      usage
      exit 1
      ;;
  esac
done

step() { printf '\n==> %s\n' "$1"; }
ok()   { printf '    [OK] %s\n' "$1"; }
warn() { printf '    [WARN] %s\n' "$1"; }
fail() { printf '    [ERROR] %s\n' "$1" >&2; }

need_sudo() {
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    echo ""
  elif command -v sudo >/dev/null 2>&1; then
    echo "sudo"
  else
    echo ""
  fi
}

install_git_if_missing() {
  local sudo_cmd
  sudo_cmd="$(need_sudo)"
  if command -v apt-get >/dev/null 2>&1; then
    $sudo_cmd apt-get update -y
    $sudo_cmd apt-get install -y git curl ca-certificates
  elif command -v dnf >/dev/null 2>&1; then
    $sudo_cmd dnf install -y git curl ca-certificates
  elif command -v yum >/dev/null 2>&1; then
    $sudo_cmd yum install -y git curl ca-certificates
  else
    fail "Could not detect package manager (apt/dnf/yum) to install git."
    exit 1
  fi
}

install_docker_if_missing() {
  local sudo_cmd
  sudo_cmd="$(need_sudo)"
  if ! command -v curl >/dev/null 2>&1; then
    install_git_if_missing
  fi
  curl -fsSL https://get.docker.com | $sudo_cmd sh
  if command -v systemctl >/dev/null 2>&1; then
    $sudo_cmd systemctl enable --now docker || true
  fi
  if [[ "${EUID:-$(id -u)}" -ne 0 ]] && command -v usermod >/dev/null 2>&1; then
    $sudo_cmd usermod -aG docker "$USER" || true
    warn "Added $USER to docker group (takes effect on next login; this run will use sudo if needed)."
  fi
}

generate_random_key() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 32
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c "import secrets; print(secrets.token_hex(32))"
  else
    head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'
  fi
}

read_env_value() {
  local file="$1" key="$2"
  [[ -f "$file" ]] || return 0
  local line
  line="$(grep -E "^${key}=" "$file" | tail -n 1 || true)"
  printf '%s' "${line#*=}"
}

set_env_value() {
  local file="$1" key="$2" value="$3"
  local tmp
  tmp="$(mktemp)"
  local updated=0
  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" == "${key}="* ]]; then
      printf '%s=%s\n' "$key" "$value" >> "$tmp"
      updated=1
    else
      printf '%s\n' "$line" >> "$tmp"
    fi
  done < "$file"
  if [[ "$updated" -eq 0 ]]; then
    printf '%s=%s\n' "$key" "$value" >> "$tmp"
  fi
  mv "$tmp" "$file"
}

confirm_yes_no() {
  local prompt="$1"
  local reply=""
  if [[ ! -t 0 ]]; then
    return 1
  fi
  read -r -p "    ${prompt} [y/N]: " reply || true
  reply="${reply,,}"
  [[ "$reply" == "y" || "$reply" == "yes" ]]
}

echo "============================================================"
echo "  AI CLI Gateway - Linux / VPS Automated Setup"
echo "============================================================"

# 1. Check prerequisites
step "Checking prerequisites (git, docker, docker compose)"

if ! command -v git >/dev/null 2>&1; then
  if [[ "$AUTO_INSTALL" -eq 1 ]]; then
    warn "git not found. Installing git..."
    install_git_if_missing
  else
    fail "git is not installed. Install it or re-run with --auto-install."
    exit 1
  fi
fi
ok "$(git --version)"

if ! command -v docker >/dev/null 2>&1; then
  if [[ "$AUTO_INSTALL" -eq 1 ]]; then
    warn "docker not found. Installing Docker Engine..."
    install_docker_if_missing
  else
    fail "docker is not installed. Install Docker Engine or re-run with --auto-install."
    exit 1
  fi
fi
ok "$(docker --version)"

DOCKER=(docker)
if ! "${DOCKER[@]}" info >/dev/null 2>&1; then
  if command -v sudo >/dev/null 2>&1 && sudo docker info >/dev/null 2>&1; then
    DOCKER=(sudo docker)
    warn "Using 'sudo docker' because current user cannot access the Docker socket yet."
  else
    fail "Docker daemon is not running or not accessible."
    echo "    Start Docker with: sudo systemctl start docker"
    exit 1
  fi
fi

if ! "${DOCKER[@]}" compose version >/dev/null 2>&1; then
  fail "Docker Compose v2 ('docker compose') is not available."
  exit 1
fi
ok "$("${DOCKER[@]}" compose version)"

# 2. Resolve target directory (auto-detect if run inside an existing repo)
if [[ -z "$INSTALL_DIR" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  PARENT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
  if [[ -f "${PARENT_DIR}/docker-compose.yml" && -d "${PARENT_DIR}/.git" ]]; then
    INSTALL_DIR="$PARENT_DIR"
  else
    INSTALL_DIR="${HOME}/ai_cli_gateway"
  fi
fi

step "Syncing repository at: ${INSTALL_DIR}"

if [[ -d "${INSTALL_DIR}/.git" ]]; then
  if [[ "$SKIP_PULL" -eq 1 ]]; then
    warn "Skipping git pull (--skip-pull specified)."
  else
    git -C "$INSTALL_DIR" fetch origin "$BRANCH"
    CURRENT_BRANCH="$(git -C "$INSTALL_DIR" rev-parse --abbrev-ref HEAD)"
    if [[ "$CURRENT_BRANCH" != "$BRANCH" ]]; then
      echo "    Switching branch ${CURRENT_BRANCH} -> ${BRANCH}"
      git -C "$INSTALL_DIR" checkout "$BRANCH"
    fi
    git -C "$INSTALL_DIR" pull --ff-only origin "$BRANCH"
    ok "Repository updated to latest ${BRANCH}"
  fi
else
  if [[ -d "$INSTALL_DIR" && -n "$(ls -A "$INSTALL_DIR" 2>/dev/null || true)" ]]; then
    fail "Target directory '${INSTALL_DIR}' already exists and is not empty (not a git repo)."
    echo "    Specify a different directory with --dir <path>."
    exit 1
  fi
  mkdir -p "$(dirname "$INSTALL_DIR")"
  git clone --branch "$BRANCH" --single-branch "$REPO_URL" "$INSTALL_DIR"
  ok "Cloned ${REPO_URL} (${BRANCH})"
fi

cd "$INSTALL_DIR"

# 3. Configure .env
step "Configuring .env"
if [[ ! -f ".env.example" ]]; then
  fail ".env.example not found in ${INSTALL_DIR}"
  exit 1
fi

CREATED_ENV=0
if [[ ! -f ".env" ]]; then
  cp .env.example .env
  chmod 600 .env || true
  CREATED_ENV=1
  ok "Created .env from .env.example"
else
  ok "Existing .env found (preserved)"
fi

CURRENT_KEY="$(read_env_value ".env" "GATEWAY_API_KEY")"
NEEDS_KEY=0
if [[ -z "$CURRENT_KEY" || "$CURRENT_KEY" == "replace-with-a-long-random-secret" ]]; then
  NEEDS_KEY=1
fi

if [[ -n "$GATEWAY_API_KEY" ]]; then
  set_env_value ".env" "GATEWAY_API_KEY" "$GATEWAY_API_KEY"
  ok "Set GATEWAY_API_KEY from --api-key"
elif [[ "$NEEDS_KEY" -eq 1 ]]; then
  NEW_KEY="$(generate_random_key)"
  set_env_value ".env" "GATEWAY_API_KEY" "$NEW_KEY"
  ok "Generated random GATEWAY_API_KEY (saved in .env)"
else
  ok "Existing GATEWAY_API_KEY preserved"
fi

if [[ -n "$ENABLED_PROVIDERS" ]]; then
  set_env_value ".env" "ENABLED_PROVIDERS" "$ENABLED_PROVIDERS"
  ok "Set ENABLED_PROVIDERS=${ENABLED_PROVIDERS}"
fi

FINAL_API_KEY="$(read_env_value ".env" "GATEWAY_API_KEY")"

# 4. Compose files (optional VPS override)
COMPOSE_ARGS=(-f docker-compose.yml)
if [[ "$VPS_MODE" -eq 1 ]]; then
  if [[ -f "docker-compose.vps.yml" ]]; then
    COMPOSE_ARGS+=(-f docker-compose.vps.yml)
    ok "Using VPS override: docker-compose.vps.yml"
    if ! "${DOCKER[@]}" network inspect webproxy >/dev/null 2>&1; then
      warn "External network 'webproxy' not found; creating it..."
      "${DOCKER[@]}" network create webproxy >/dev/null
      ok "Created Docker network 'webproxy'"
    fi
  else
    warn "--vps specified, but docker-compose.vps.yml was not found. Using docker-compose.yml only."
  fi
fi

# 5. Build and start Docker Compose stack
step "Building and starting Docker Compose stack"

if [[ "$SKIP_BUILD" -eq 0 ]]; then
  if [[ "$NO_CACHE" -eq 1 ]]; then
    "${DOCKER[@]}" compose "${COMPOSE_ARGS[@]}" build --no-cache
  else
    "${DOCKER[@]}" compose "${COMPOSE_ARGS[@]}" build
  fi
else
  warn "Skipping build (--skip-build specified)."
fi

"${DOCKER[@]}" compose "${COMPOSE_ARGS[@]}" up -d
ok "Containers started"

# 6. Verify /health
step "Verifying Gateway health endpoint"
HEALTH_URL="http://127.0.0.1:8088/health"
HEALTHY=0
if command -v curl >/dev/null 2>&1; then
  for _ in $(seq 1 20); do
    if RESP="$(curl -fsS --max-time 5 "$HEALTH_URL" 2>/dev/null)"; then
      HEALTHY=1
      ok "Health check passed: ${RESP}"
      break
    fi
    sleep 2
  done
else
  warn "curl not found; skipping HTTP health check."
fi

if [[ "$HEALTHY" -eq 0 ]] && command -v curl >/dev/null 2>&1; then
  warn "Health check did not respond yet. Check logs with: ${DOCKER[*]} compose logs -f api worker web"
fi

echo ""
"${DOCKER[@]}" compose "${COMPOSE_ARGS[@]}" ps

# 7. Optional interactive CLI sign-in
if [[ "$SKIP_LOGIN" -eq 0 ]]; then
  step "Interactive CLI sign-in (optional)"
  echo "    Auth data persists in Docker volumes even after restarts or rebuilds."

  if confirm_yes_no "Sign in to Codex CLI (codex login --device-auth)?"; then
    "${DOCKER[@]}" compose "${COMPOSE_ARGS[@]}" exec worker codex login --device-auth || true
  fi
  if confirm_yes_no "Sign in to Antigravity CLI (agy acp --login)?"; then
    "${DOCKER[@]}" compose "${COMPOSE_ARGS[@]}" exec -it worker agy acp --login || true
  fi
  if confirm_yes_no "Sign in to OpenCode CLI (opencode auth login)?"; then
    "${DOCKER[@]}" compose "${COMPOSE_ARGS[@]}" exec -it worker opencode auth login || true
  fi
fi

# 8. Summary
echo ""
echo "============================================================"
echo "  Deployment Complete!"
echo "============================================================"
echo "  Directory      : ${INSTALL_DIR}"
echo "  Local URL      : http://127.0.0.1:8088/"
echo "  Health URL     : ${HEALTH_URL}"
if [[ "$CREATED_ENV" -eq 1 || "$NEEDS_KEY" -eq 1 || -n "$GATEWAY_API_KEY" ]]; then
  echo "  GATEWAY_API_KEY: ${FINAL_API_KEY}"
  echo "  (Save this key securely or view it later in ${INSTALL_DIR}/.env)"
else
  echo "  GATEWAY_API_KEY: (stored in ${INSTALL_DIR}/.env)"
fi
echo ""
echo "  Useful commands (run inside ${INSTALL_DIR}):"
echo "    ${DOCKER[*]} compose ps"
echo "    ${DOCKER[*]} compose logs -f api worker"
echo "    ${DOCKER[*]} compose exec worker codex login --device-auth"
echo "    ${DOCKER[*]} compose exec -it worker agy acp --login"
echo "    ${DOCKER[*]} compose exec -it worker opencode auth login"
echo ""
echo "  To update later, re-run:"
echo "    bash \"${INSTALL_DIR}/scripts/setup-linux.sh\""
echo "============================================================"
