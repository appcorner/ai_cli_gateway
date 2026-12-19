<#
.SYNOPSIS
    Automated Windows Desktop setup and update script for AI CLI Gateway from Git.

.DESCRIPTION
    Checks prerequisites (Git, Docker Desktop, Docker Compose v2), clones or updates
    the repository, initializes .env with a secure random GATEWAY_API_KEY if needed,
    builds and starts the Docker Compose stack, verifies /health, and optionally runs
    interactive CLI sign-in for Codex, Antigravity (agy), and OpenCode.

    Safe to re-run for updates: existing .env and Docker auth/workspace volumes are preserved.

.EXAMPLE
    # First-time setup (clones to $HOME\ai_cli_gateway)
    powershell -ExecutionPolicy Bypass -File .\scripts\setup-windows.ps1

.EXAMPLE
    # Custom directory and branch, skip interactive CLI login
    .\scripts\setup-windows.ps1 -InstallDir "D:\apps\ai_cli_gateway" -Branch main -SkipLogin

.EXAMPLE
    # Force clean rebuild without Docker cache
    .\scripts\setup-windows.ps1 -NoCache
#>

[CmdletBinding()]
param(
    [string]$RepoUrl = "https://github.com/appcorner/ai_cli_gateway.git",
    [string]$Branch = "main",
    [string]$InstallDir = "",
    [string]$GatewayApiKey = "",
    [string]$EnabledProviders = "",
    [switch]$NoCache,
    [switch]$SkipBuild,
    [switch]$SkipPull,
    [switch]$SkipLogin,
    [switch]$OpenBrowser,
    [switch]$AutoInstallPrereqs
)

$ErrorActionPreference = "Stop"

# Ensure UTF-8 console output for clean Thai/Unicode display where supported
try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
} catch {
    # Ignore if host does not allow changing output encoding
}

function Write-Step {
    param([string]$Message)
    Write-Host "`n==> $Message" -ForegroundColor Cyan
}

function Write-Ok {
    param([string]$Message)
    Write-Host "    [OK] $Message" -ForegroundColor Green
}

function Write-Warn {
    param([string]$Message)
    Write-Host "    [WARN] $Message" -ForegroundColor Yellow
}

function Write-Fail {
    param([string]$Message)
    Write-Host "    [ERROR] $Message" -ForegroundColor Red
}

function Test-CommandExists {
    param([string]$Name)
    return [bool](Get-Command $Name -ErrorAction SilentlyContinue)
}

function Refresh-PathEnv {
    $machinePath = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $userPath = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$machinePath;$userPath"
}

function New-RandomHexKey {
    param([int]$ByteLength = 32)
    $bytes = New-Object byte[] $ByteLength
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $rng.GetBytes($bytes)
    } finally {
        $rng.Dispose()
    }
    return ([System.BitConverter]::ToString($bytes) -replace "-", "").ToLowerInvariant()
}

function Read-EnvValue {
    param(
        [string]$FilePath,
        [string]$Key
    )
    if (-not (Test-Path $FilePath)) {
        return $null
    }
    $pattern = "^$([regex]::Escape($Key))=(.*)$"
    foreach ($line in (Get-Content -Path $FilePath -Encoding UTF8)) {
        if ($line -match $pattern) {
            return $matches[1].Trim()
        }
    }
    return $null
}

function Set-EnvValue {
    param(
        [string]$FilePath,
        [string]$Key,
        [string]$Value
    )
    $lines = @()
    if (Test-Path $FilePath) {
        $lines = @(Get-Content -Path $FilePath -Encoding UTF8)
    }
    $pattern = "^$([regex]::Escape($Key))="
    $updated = $false
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -match $pattern) {
            $lines[$i] = "$Key=$Value"
            $updated = $true
        }
    }
    if (-not $updated) {
        $lines += "$Key=$Value"
    }
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllLines($FilePath, $lines, $utf8NoBom)
}

function Confirm-YesNo {
    param(
        [string]$Prompt,
        [bool]$DefaultYes = $false
    )
    $hint = if ($DefaultYes) { "[Y/n]" } else { "[y/N]" }
    $reply = Read-Host "    $Prompt $hint"
    if ([string]::IsNullOrWhiteSpace($reply)) {
        return $DefaultYes
    }
    return $reply.Trim().ToLowerInvariant() -in @("y", "yes")
}

function Invoke-Checked {
    param(
        [string]$Command,
        [string[]]$Arguments
    )
    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed ($LASTEXITCODE): $Command $($Arguments -join ' ')"
    }
}

Write-Host "============================================================" -ForegroundColor DarkCyan
Write-Host "  AI CLI Gateway - Windows Desktop Automated Setup" -ForegroundColor White
Write-Host "============================================================" -ForegroundColor DarkCyan

# 1. Check prerequisites
Write-Step "Checking prerequisites (Git & Docker Desktop)"

if (-not (Test-CommandExists "git")) {
    if ($AutoInstallPrereqs -and (Test-CommandExists "winget")) {
        Write-Warn "Git not found. Installing Git.Git via winget..."
        Invoke-Checked "winget" @("install", "--id", "Git.Git", "-e", "--source", "winget", "--accept-package-agreements", "--accept-source-agreements")
        Refresh-PathEnv
    }
    if (-not (Test-CommandExists "git")) {
        Write-Fail "Git is not installed or not in PATH."
        Write-Host "    Install via winget: winget install --id Git.Git -e --source winget"
        Write-Host "    Then reopen PowerShell and re-run this script."
        exit 1
    }
}
Write-Ok ((& git --version) | Select-Object -First 1)

if (-not (Test-CommandExists "docker")) {
    if ($AutoInstallPrereqs -and (Test-CommandExists "winget")) {
        Write-Warn "Docker Desktop not found. Installing Docker.DockerDesktop via winget..."
        Invoke-Checked "winget" @("install", "--id", "Docker.DockerDesktop", "-e", "--source", "winget", "--accept-package-agreements", "--accept-source-agreements")
        Refresh-PathEnv
    }
    if (-not (Test-CommandExists "docker")) {
        Write-Fail "Docker is not installed or not in PATH."
        Write-Host "    Install Docker Desktop: winget install --id Docker.DockerDesktop -e --source winget"
        Write-Host "    Or download from: https://www.docker.com/products/docker-desktop/"
        Write-Host "    After installing, start Docker Desktop once, then re-run this script."
        exit 1
    }
}
Write-Ok ((& docker --version) | Select-Object -First 1)

& docker compose version *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Fail "Docker Compose v2 ('docker compose') is not available."
    exit 1
}
Write-Ok ((& docker compose version) | Select-Object -First 1)

# Wait for Docker Engine if Docker Desktop is still starting
& docker info *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Warn "Docker Engine is not responding yet."
    $dockerExe = Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe"
    if (Test-Path $dockerExe) {
        Write-Host "    Attempting to launch Docker Desktop..."
        Start-Process -FilePath $dockerExe | Out-Null
    } else {
        Write-Host "    Please start Docker Desktop manually."
    }

    $maxWaitSec = 120
    $elapsed = 0
    while ($elapsed -lt $maxWaitSec) {
        Start-Sleep -Seconds 3
        $elapsed += 3
        & docker info *> $null
        if ($LASTEXITCODE -eq 0) {
            break
        }
        Write-Host "    Waiting for Docker Engine... ($elapsed/${maxWaitSec}s)"
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Fail "Docker Engine did not become ready within ${maxWaitSec}s. Start Docker Desktop and re-run."
        exit 1
    }
}
Write-Ok "Docker Engine is running"

# 2. Resolve target directory (detect if running inside an existing clone)
if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    $detectedRoot = $null
    if ($PSScriptRoot) {
        $parentDir = Split-Path -Path $PSScriptRoot -Parent
        if ((Test-Path (Join-Path $parentDir "docker-compose.yml")) -and (Test-Path (Join-Path $parentDir ".git"))) {
            $detectedRoot = $parentDir
        }
    }
    if ($detectedRoot) {
        $InstallDir = $detectedRoot
    } else {
        $InstallDir = Join-Path $env:USERPROFILE "ai_cli_gateway"
    }
}

Write-Step "Syncing repository at: $InstallDir"

if (Test-Path (Join-Path $InstallDir ".git")) {
    Push-Location $InstallDir
    try {
        if ($SkipPull) {
            Write-Warn "Skipping git pull (-SkipPull specified)."
        } else {
            Write-Host "    Fetching origin/$Branch..."
            Invoke-Checked "git" @("fetch", "origin", $Branch)
            $currentBranch = (& git rev-parse --abbrev-ref HEAD).Trim()
            if ($currentBranch -ne $Branch) {
                Write-Host "    Switching branch $currentBranch -> $Branch"
                Invoke-Checked "git" @("checkout", $Branch)
            }
            Invoke-Checked "git" @("pull", "--ff-only", "origin", $Branch)
            Write-Ok "Repository updated to latest $Branch"
        }
    } finally {
        Pop-Location
    }
} else {
    if ((Test-Path $InstallDir) -and ((Get-ChildItem -Path $InstallDir -Force | Measure-Object).Count -gt 0)) {
        Write-Fail "Target directory '$InstallDir' already exists and is not empty (not a git repo)."
        Write-Host "    Specify a different path with -InstallDir <path>."
        exit 1
    }
    $parent = Split-Path -Path $InstallDir -Parent
    if ($parent -and -not (Test-Path $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    Invoke-Checked "git" @("clone", "--branch", $Branch, "--single-branch", $RepoUrl, $InstallDir)
    Write-Ok "Cloned $RepoUrl ($Branch)"
}

# 3. Configure .env
Push-Location $InstallDir
try {
    Write-Step "Configuring .env"
    $envPath = Join-Path $InstallDir ".env"
    $envExamplePath = Join-Path $InstallDir ".env.example"

    if (-not (Test-Path $envExamplePath)) {
        Write-Fail ".env.example not found in $InstallDir"
        exit 1
    }

    $createdEnv = $false
    if (-not (Test-Path $envPath)) {
        Copy-Item -Path $envExamplePath -Destination $envPath
        $createdEnv = $true
        Write-Ok "Created .env from .env.example"
    } else {
        Write-Ok "Existing .env found (preserved)"
    }

    $currentKey = Read-EnvValue -FilePath $envPath -Key "GATEWAY_API_KEY"
    $needsKey = [string]::IsNullOrWhiteSpace($currentKey) -or ($currentKey -eq "replace-with-a-long-random-secret")

    if (-not [string]::IsNullOrWhiteSpace($GatewayApiKey)) {
        Set-EnvValue -FilePath $envPath -Key "GATEWAY_API_KEY" -Value $GatewayApiKey
        Write-Ok "Set GATEWAY_API_KEY from parameter"
    } elseif ($needsKey) {
        $newKey = New-RandomHexKey -ByteLength 32
        Set-EnvValue -FilePath $envPath -Key "GATEWAY_API_KEY" -Value $newKey
        Write-Ok "Generated random GATEWAY_API_KEY (saved in .env)"
    } else {
        Write-Ok "Existing GATEWAY_API_KEY preserved"
    }

    if (-not [string]::IsNullOrWhiteSpace($EnabledProviders)) {
        Set-EnvValue -FilePath $envPath -Key "ENABLED_PROVIDERS" -Value $EnabledProviders
        Write-Ok "Set ENABLED_PROVIDERS=$EnabledProviders"
    }

    $finalApiKey = Read-EnvValue -FilePath $envPath -Key "GATEWAY_API_KEY"

    # 4. Build and start Docker Compose stack
    Write-Step "Building and starting Docker Compose stack"

    if (-not $SkipBuild) {
        if ($NoCache) {
            Invoke-Checked "docker" @("compose", "build", "--no-cache")
        } else {
            Invoke-Checked "docker" @("compose", "build")
        }
    } else {
        Write-Warn "Skipping build (-SkipBuild specified)."
    }

    Invoke-Checked "docker" @("compose", "up", "-d")
    Write-Ok "Containers started"

    # 5. Wait for /health
    Write-Step "Verifying Gateway health endpoint"
    $healthUrl = "http://127.0.0.1:8088/health"
    $healthy = $false
    for ($attempt = 1; $attempt -le 20; $attempt++) {
        try {
            $resp = Invoke-RestMethod -Uri $healthUrl -Method Get -TimeoutSec 5
            if ($resp) {
                $healthy = $true
                Write-Ok "Health check passed: $($resp | ConvertTo-Json -Compress)"
                break
            }
        } catch {
            Start-Sleep -Seconds 2
        }
    }
    if (-not $healthy) {
        Write-Warn "Health check did not respond yet. Check logs with: docker compose logs -f api worker web"
    }

    Write-Host ""
    & docker compose ps

    # 6. Optional interactive CLI sign-in
    if (-not $SkipLogin) {
        Write-Step "Interactive CLI sign-in (optional)"
        Write-Host "    Auth data persists in Docker volumes even after restarts or rebuilds."

        if (Confirm-YesNo -Prompt "Sign in to Codex CLI (codex login --device-auth)?" -DefaultYes $false) {
            & docker compose exec worker codex login --device-auth
        }
        if (Confirm-YesNo -Prompt "Sign in to Antigravity CLI (agy acp --login)?" -DefaultYes $false) {
            & docker compose exec -it worker agy acp --login
        }
        if (Confirm-YesNo -Prompt "Sign in to OpenCode CLI (opencode auth login)?" -DefaultYes $false) {
            & docker compose exec -it worker opencode auth login
        }
    }

    # 7. Summary
    Write-Host "`n============================================================" -ForegroundColor Green
    Write-Host "  Deployment Complete!" -ForegroundColor Green
    Write-Host "============================================================" -ForegroundColor Green
    Write-Host "  Directory      : $InstallDir"
    Write-Host "  Dashboard URL  : http://127.0.0.1:8088/"
    Write-Host "  Health URL     : $healthUrl"
    if ($createdEnv -or $needsKey -or (-not [string]::IsNullOrWhiteSpace($GatewayApiKey))) {
        Write-Host "  GATEWAY_API_KEY: $finalApiKey" -ForegroundColor Yellow
        Write-Host "  (Save this key securely or view it later in $envPath)" -ForegroundColor DarkGray
    } else {
        Write-Host "  GATEWAY_API_KEY: (stored in $envPath)"
    }
    Write-Host ""
    Write-Host "  Useful commands (run inside $InstallDir):" -ForegroundColor Cyan
    Write-Host "    docker compose ps"
    Write-Host "    docker compose logs -f api worker"
    Write-Host "    docker compose exec worker codex login --device-auth"
    Write-Host "    docker compose exec -it worker agy acp --login"
    Write-Host "    docker compose exec -it worker opencode auth login"
    Write-Host ""
    Write-Host "  To update later, re-run:" -ForegroundColor Cyan
    Write-Host "    powershell -ExecutionPolicy Bypass -File `"$InstallDir\scripts\setup-windows.ps1`""
    Write-Host "============================================================`n" -ForegroundColor Green

    if ($OpenBrowser) {
        Start-Process "http://127.0.0.1:8088/"
    }
} finally {
    Pop-Location
}
