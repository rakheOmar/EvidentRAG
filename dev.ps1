param(
    [string]$EnvFile = "$PSScriptRoot/.env.local",
    [string]$Project = "evidentrag-dev",
    [switch]$ReuseInfrastructure,
    [int]$PostgresPort = 5432,
    [int]$QdrantPort = 6333,
    [int]$QdrantGrpcPort = 6334,
    [int]$RedisPort = 6379,
    [int]$ApiPort = 8000,
    [int]$FrontendPort = 5173
)

$ErrorActionPreference = "Stop"
$children = @()
$job = $null
$projectLock = $null
$lockHeld = $false
try {
    if (-not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) {
        throw "Configuration file not found. Copy .env.example to .env.local and add your credentials."
    }
    $EnvFile = (Resolve-Path -LiteralPath $EnvFile).Path
    foreach ($tool in @("docker", "uv", "bun")) {
        if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
            throw "$tool was not found on PATH. Install it before starting development."
        }
    }
    $root = $PSScriptRoot
    if ($Project -notmatch '^[a-z0-9][a-z0-9_-]*$') {
        throw "Invalid Compose project name. Use lowercase letters, digits, hyphens, or underscores."
    }
    $marker = Join-Path $root "logs/infrastructure/$Project.json"
    $server = Join-Path $root "server"
    $client = Join-Path $root "client"
    if (-not (Test-Path (Join-Path $server ".venv")) -or -not (Test-Path (Join-Path $client "node_modules"))) {
        throw "Dependencies are missing. Run 'uv sync --frozen' in server and 'bun install --frozen-lockfile' in client."
    }
    foreach ($port in @($ApiPort, $FrontendPort)) {
        if (Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue) {
            throw "Local port $port is already in use. Choose a different API or frontend port."
        }
    }
    $values = & uv run --project $server python -c "import json,sys; from dotenv import dotenv_values; print(json.dumps(dotenv_values(sys.argv[1])))" $EnvFile
    if ($LASTEXITCODE -ne 0) { throw "Could not load the configuration file." }
    $settings = $values | ConvertFrom-Json -AsHashtable
    foreach ($key in $settings.Keys) {
        if ($null -ne $settings[$key]) {
            if ($key -in @("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB") -and $settings[$key] -eq "") {
                throw "$key is empty in the selected configuration. Set a non-empty value before starting infrastructure."
            }
            [Environment]::SetEnvironmentVariable($key, $settings[$key])
            if ($settings[$key] -eq "" -and -not [Environment]::GetEnvironmentVariables().Contains($key)) {
                throw "This PowerShell cannot preserve the empty setting $key. Upgrade to a current PowerShell 7 release."
            }
        }
    }
    foreach ($key in @("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB")) {
        if ([Environment]::GetEnvironmentVariables().Contains($key) -and [Environment]::GetEnvironmentVariable($key) -eq "") {
            throw "$key is empty. Set a non-empty value before starting infrastructure."
        }
    }
    # The launcher has already loaded the selected file; prevent child processes
    # from also loading the repository's default .env.local.
    $env:PYTHON_DOTENV_DISABLED = "1"
    $env:DEV_POSTGRES_PORT = "$PostgresPort"
    $env:DEV_QDRANT_PORT = "$QdrantPort"
    $env:DEV_QDRANT_GRPC_PORT = "$QdrantGrpcPort"
    $env:DEV_REDIS_PORT = "$RedisPort"
    $env:POSTGRES_HOST = "127.0.0.1"
    $env:POSTGRES_PORT = "$PostgresPort"
    $env:QDRANT_URL = "http://127.0.0.1:$QdrantPort"
    $env:REDIS_URL = "redis://127.0.0.1:$RedisPort/0"
    $env:VITE_PROXY_TARGET = "http://127.0.0.1:$ApiPort"
    if (-not $env:DOCUMENT_STORAGE_PATH) { $env:DOCUMENT_STORAGE_PATH = "./data/documents" }
    if (-not [IO.Path]::IsPathRooted($env:DOCUMENT_STORAGE_PATH)) {
        $env:DOCUMENT_STORAGE_PATH = [IO.Path]::GetFullPath((Join-Path $server $env:DOCUMENT_STORAGE_PATH))
    }
    $projectHash = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($Project)))
    $projectLock = [Threading.Mutex]::new($false, "Global\EvidentRAG-Compose-$projectHash")
    try {
        $lockHeld = $projectLock.WaitOne(0)
    } catch [Threading.AbandonedMutexException] {
        $lockHeld = $true
    }
    if (-not $lockHeld) { throw "Another launcher is inspecting or starting Docker project '$Project'. Try again shortly." }
    $existing = @(& docker ps -aq --filter "label=com.docker.compose.project=$Project")
    if ($LASTEXITCODE -ne 0) { throw "Cannot inspect Docker projects. Check that Docker is running." }
    $volumes = @(& docker volume ls -q --filter "label=com.docker.compose.project=$Project")
    if ($LASTEXITCODE -ne 0) { throw "Cannot inspect Docker volumes. Check that Docker is running." }
    if ($existing.Count -or $volumes.Count) {
        $recorded = $null
        if (Test-Path -LiteralPath $marker -PathType Leaf) {
            $recorded = Get-Content -LiteralPath $marker -Raw | ConvertFrom-Json -AsHashtable
        }
        if (-not $ReuseInfrastructure -and $null -eq $recorded) {
            throw "Docker project '$Project' already exists. Choose another -Project, or use -ReuseInfrastructure for matching running infrastructure."
        }
        foreach ($service in @("postgres", "qdrant", "redis")) {
            $ids = @(& docker ps -q --filter "label=com.docker.compose.project=$Project" --filter "label=com.docker.compose.service=$service")
            if ($LASTEXITCODE -ne 0 -or $ids.Count -ne 1) {
                throw "Cannot reuse '$Project': exactly one running $service container is required. No containers were changed."
            }
            if (-not $ReuseInfrastructure -and $recorded[$service] -ne $ids[0]) {
                throw "Cannot reuse '$Project': $service is not the container recorded by this worktree. No containers were changed."
            }
            $expected = & docker compose --project-directory $root --env-file $EnvFile -p $Project config --hash $service
            if ($LASTEXITCODE -ne 0) { throw "Cannot inspect Compose configuration." }
            $actual = & docker inspect --format '{{ index .Config.Labels "com.docker.compose.config-hash" }}' $ids[0]
            if ($LASTEXITCODE -ne 0 -or ($expected -split '\s+')[-1] -ne $actual) {
                throw "Cannot reuse '$Project': $service configuration differs. Use another project and ports; existing data was not changed."
            }
            if ($service -ne "qdrant") {
                $health = & docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}missing{{end}}' $ids[0]
                if ($LASTEXITCODE -ne 0 -or $health -ne "healthy") {
                    throw "Cannot reuse '$Project': $service health is '$health'. Check the container; no containers were changed."
                }
            } else {
                try {
                    $ready = Invoke-WebRequest -Uri "http://127.0.0.1:$QdrantPort/readyz" -TimeoutSec 3 -UseBasicParsing
                    if ($ready.StatusCode -ne 200) { throw "Unexpected readiness response" }
                } catch {
                    throw "Cannot reuse '$Project': qdrant is not ready on port $QdrantPort. No containers were changed."
                }
            }
        }
    } else {
        if ($ReuseInfrastructure) { throw "Docker project '$Project' does not exist; omit -ReuseInfrastructure to create it." }
        & docker compose --project-directory $root --env-file $EnvFile -p $Project up -d --wait --no-recreate postgres qdrant redis
        if ($LASTEXITCODE -ne 0) { throw "Infrastructure failed to start. Check Docker and port availability." }
        $recorded = @{}
        foreach ($service in @("postgres", "qdrant", "redis")) {
            $ids = @(& docker ps -q --filter "label=com.docker.compose.project=$Project" --filter "label=com.docker.compose.service=$service")
            if ($LASTEXITCODE -ne 0 -or $ids.Count -ne 1) {
                throw "Cannot record '$Project': expected one running $service container. Infrastructure was left intact."
            }
            $recorded[$service] = $ids[0]
        }
        New-Item -ItemType Directory -Force -Path (Split-Path $marker) | Out-Null
        $recorded | ConvertTo-Json | Set-Content -LiteralPath $marker
        $qdrantReady = $false
        for ($attempt = 0; $attempt -lt 30; $attempt++) {
            try {
                $ready = Invoke-WebRequest -Uri "http://127.0.0.1:$QdrantPort/readyz" -TimeoutSec 1 -UseBasicParsing
                if ($ready.StatusCode -eq 200) {
                    $qdrantReady = $true
                    break
                }
            } catch {}
            if ($attempt -lt 29) { Start-Sleep -Seconds 1 }
        }
        if (-not $qdrantReady) {
            throw "Qdrant is not ready on port $QdrantPort after startup. Check the container; infrastructure and volumes were left intact."
        }
    }
    $projectLock.ReleaseMutex()
    $lockHeld = $false
    $logs = Join-Path $root ("logs/session-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $logs | Out-Null
    . (Join-Path $root "dev-job.ps1")
    $job = New-DevJob
    function Start-DevProcess($name, $directory, $executable, $arguments) {
        return Start-DevJobProcess $job $directory $executable $arguments (Join-Path $logs "$name.log") (Join-Path $logs "$name.error.log")
    }
    $children += Start-DevProcess "backend" $server "uv" @("run", "uvicorn", "app.main:app", "--reload", "--host", "127.0.0.1", "--port", "$ApiPort")
    $children += Start-DevProcess "worker" $server "uv" @("run", "arq", "app.worker.WorkerSettings")
    $children += Start-DevProcess "frontend" $client "bun" @("run", "dev", "--host", "127.0.0.1", "--port", "$FrontendPort", "--strictPort")
    Write-Host "Starting API on http://127.0.0.1:$ApiPort and frontend on http://127.0.0.1:$FrontendPort."
    Write-Host "Logs: $logs. Press Ctrl+C to stop local processes; Docker infrastructure and volumes remain."
    while ($true) {
        foreach ($process in $children) {
            $process.Refresh()
            if ($process.HasExited) {
                throw "A local process exited (PID $($process.Id)). Check the logs in $logs."
            }
        }
        Start-Sleep -Seconds 1
    }
}
catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
finally {
    if ($lockHeld) { $projectLock.ReleaseMutex() }
    if ($null -ne $projectLock) { $projectLock.Dispose() }
    # Ctrl+C reaches the shared console first; allow cooperative shutdown before
    # closing the job, which kills any remaining descendants even if a wrapper died.
    foreach ($process in $children) {
        if (-not $process.HasExited) {
            [void]$process.WaitForExit(1000)
        }
    }
    if ($null -ne $job) { Close-DevJob $job }
}
