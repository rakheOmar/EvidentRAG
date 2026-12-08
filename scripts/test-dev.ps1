[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$PytestArgs = @()
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$composeFile = Join-Path $repoRoot "docker-compose.dev.yml"
$envFile = Join-Path $repoRoot ".env.docker"
$composeArgs = @(
    "--project-name", "evidentrag-docker-dev",
    "-f", $composeFile
)
if (Test-Path $envFile) {
    $composeArgs += @("--env-file", $envFile)
} else {
    $composeArgs += @("--env-file", (Join-Path $repoRoot ".env.example"))
}

function Invoke-Compose {
    param([string[]]$Arguments)

    & docker compose @script:composeArgs @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose $($Arguments -join ' ') failed with exit code $LASTEXITCODE"
    }
}

function Get-ComposeValue {
    param([string[]]$Arguments)

    $value = & docker compose @script:composeArgs @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose $($Arguments -join ' ') failed with exit code $LASTEXITCODE"
    }
    return ($value | Out-String).Trim()
}

function Get-ComposeServices {
    param([switch]$Running)

    $arguments = if ($Running) {
        @("ps", "--status", "running", "--services")
    } else {
        @("ps", "--all", "--services")
    }
    $services = & docker compose @script:composeArgs @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose $($arguments -join ' ') failed with exit code $LASTEXITCODE"
    }
    return @($services | ForEach-Object { $_.Trim() } | Where-Object { $_ })
}

$environmentNames = @(
    "TEST_ALLOW_DESTRUCTIVE_SCHEMA_RESET",
    "TEST_POSTGRES_DB", "TEST_POSTGRES_HOST", "TEST_POSTGRES_PORT",
    "TEST_POSTGRES_USER", "TEST_POSTGRES_PASSWORD", "TEST_QDRANT_URL",
    "PUBLICATION_TEST_DATABASE_URL", "EVIDENTRAG_SNAPSHOT_DOCKER_TEST",
    "EVIDENTRAG_DOCKER_CONTEXT",
    "TEST_OPENOBSERVE_URL", "TEST_OPENOBSERVE_EMAIL", "TEST_OPENOBSERVE_PASSWORD",
    "POSTGRES_HOST", "POSTGRES_PORT",
    "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB", "QDRANT_URL",
    "EVIDENCE_COLLECTION_NAME", "REDIS_URL", "OTEL_ENABLED",
    "RABBITMQ_TEST_URL"
)
$previousEnvironment = @{}
foreach ($name in $environmentNames) {
    $previousEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
}

$runId = [guid]::NewGuid().ToString('N')
$testDatabase = "test_run_$runId"
$publicationDatabase = "test_publication_$runId"
$testDatabaseCreated = $false
$publicationDatabaseCreated = $false
$pytestExitCode = 1
$cleanupFailed = $false

try {
    $requiredServices = @("postgres", "qdrant", "redis", "rabbitmq")
    $existingServices = Get-ComposeServices
    $runningServices = Get-ComposeServices -Running
    $missingServices = @($requiredServices | Where-Object { $_ -notin $existingServices })
    if ($missingServices.Count -gt 0) {
        throw "The existing dev project is missing containers for: $($missingServices -join ', '). Start the dev stack once using the README instructions, then rerun this script."
    }

    # Start the existing RabbitMQ container if it isn't running; never recreate it.
    if ("rabbitmq" -notin $runningServices) {
        Invoke-Compose @("start", "rabbitmq")
        $runningServices = Get-ComposeServices -Running
    }

    $stoppedServices = @($requiredServices | Where-Object { $_ -notin $runningServices })
    if ($stoppedServices.Count -gt 0) {
        throw "Dev services are stopped: $($stoppedServices -join ', '). Start the existing containers with 'docker compose --project-name evidentrag-docker-dev -f docker-compose.dev.yml start $($stoppedServices -join ' ')'."
    }

    # Verify RabbitMQ is ready before pointing tests at it.
    $rabbitmqReady = $false
    for ($attempt = 1; $attempt -le 30; $attempt++) {
        & docker compose @script:composeArgs exec -T rabbitmq rabbitmq-diagnostics -q ping *>$null
        if ($LASTEXITCODE -eq 0) {
            $rabbitmqReady = $true
            break
        }
        Start-Sleep -Seconds 1
    }
    if (-not $rabbitmqReady) {
        throw "RabbitMQ did not become ready within 30 seconds; check 'docker compose logs rabbitmq'."
    }

    # Point RabbitMQ integration tests at the host-published AMQP endpoint.
    $rabbitmqPortBinding = Get-ComposeValue @("port", "rabbitmq", "5672")
    $rabbitmqHostPort = ($rabbitmqPortBinding -split "`r?`n" | Select-Object -First 1).Trim()
    if ($rabbitmqHostPort -match "^0\.0\.0\.0:(\d+)$") {
        $rabbitmqHostPort = "127.0.0.1:$($Matches[1])"
    }
    if ([string]::IsNullOrWhiteSpace($rabbitmqHostPort)) {
        throw "RabbitMQ is running, but its published AMQP port could not be resolved."
    }
    # Use the same authenticated URL configured for the application instead of
    # assuming the broker's default guest account survives a local restore.
    $composeConfigJson = Get-ComposeValue @("config", "--format", "json")
    $composeConfig = $composeConfigJson | ConvertFrom-Json
    $applicationRabbitmqUrl = [string]$composeConfig.services.backend.environment.RABBITMQ_URL
    if ([string]::IsNullOrWhiteSpace($applicationRabbitmqUrl)) {
        throw "The development Compose application RabbitMQ URL could not be resolved."
    }
    try {
        $applicationRabbitmqUri = [uri]$applicationRabbitmqUrl
        $rabbitmqPort = [int](($rabbitmqHostPort -split ":")[-1])
        if ($applicationRabbitmqUri.Scheme -notin @("amqp", "amqps") -or
            [string]::IsNullOrWhiteSpace($applicationRabbitmqUri.UserInfo) -or
            $rabbitmqPort -le 0) {
            throw "invalid broker URL or port"
        }
        $rabbitmqTestUri = [System.UriBuilder]::new($applicationRabbitmqUri)
        $rabbitmqTestUri.Host = "127.0.0.1"
        $rabbitmqTestUri.Port = $rabbitmqPort
        $env:RABBITMQ_TEST_URL = $rabbitmqTestUri.Uri.AbsoluteUri
    } catch {
        throw "The development Compose application RabbitMQ URL or published port is invalid."
    }

    $postgresUser = Get-ComposeValue @("exec", "-T", "postgres", "printenv", "POSTGRES_USER")
    $postgresPassword = Get-ComposeValue @("exec", "-T", "postgres", "printenv", "POSTGRES_PASSWORD")
    # Each invocation owns both databases; never reset or drop the shared dev DB.
    if ($testDatabase -notmatch '^test_run_[0-9a-f]{32}$') {
        throw "Refusing to create unexpected test database name: $testDatabase"
    }
    Invoke-Compose @("exec", "-T", "postgres", "createdb", "-U", $postgresUser, $testDatabase)
    $testDatabaseCreated = $true
    Invoke-Compose @("exec", "-T", "postgres", "createdb", "-U", $postgresUser, $publicationDatabase)
    $publicationDatabaseCreated = $true

    $encodedUser = [uri]::EscapeDataString($postgresUser)
    $encodedPassword = [uri]::EscapeDataString($postgresPassword)
    $publicationUrl = "postgresql+asyncpg://${encodedUser}:${encodedPassword}@127.0.0.1:15432/${publicationDatabase}"

    $env:TEST_ALLOW_DESTRUCTIVE_SCHEMA_RESET = "true"
    $env:TEST_POSTGRES_DB = $testDatabase
    $env:TEST_POSTGRES_HOST = "127.0.0.1"
    $env:TEST_POSTGRES_PORT = "15432"
    $env:TEST_POSTGRES_USER = $postgresUser
    $env:TEST_POSTGRES_PASSWORD = $postgresPassword
    $env:TEST_QDRANT_URL = "http://127.0.0.1:16333"
    $env:PUBLICATION_TEST_DATABASE_URL = $publicationUrl
    # The disposable snapshot stack reuses docker-compose.dev.yml, whose host
    # ports collide with the running dev stack, so keep this opt-in test skipped.
    if ([string]::IsNullOrWhiteSpace($env:EVIDENTRAG_SNAPSHOT_DOCKER_TEST)) {
        $env:EVIDENTRAG_SNAPSHOT_DOCKER_TEST = "0"
    }
    if ([string]::IsNullOrWhiteSpace($env:EVIDENTRAG_DOCKER_CONTEXT)) {
        $dockerContexts = @(& docker context ls --format "{{.Name}}" | ForEach-Object { $_.Trim() } | Where-Object { $_ })
        if ($LASTEXITCODE -ne 0) {
            throw "docker context ls failed with exit code $LASTEXITCODE"
        }
        if ("desktop-linux" -notin $dockerContexts) {
            $activeContext = (& docker context show | Out-String).Trim()
            if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace($activeContext)) {
                $activeContext = "default"
            }
            $env:EVIDENTRAG_DOCKER_CONTEXT = $activeContext
        }
    }
    if ("openobserve" -in $runningServices) {
        $openObservePortBinding = Get-ComposeValue @("port", "openobserve", "5080")
        $openObserveHostPort = ($openObservePortBinding -split "`r?`n" | Select-Object -First 1).Trim()
        if ($openObserveHostPort -match "^0\.0\.0\.0:(\d+)$") {
            $openObserveHostPort = "127.0.0.1:$($Matches[1])"
        }
        $openObserveContainerId = Get-ComposeValue @("ps", "-q", "openobserve")
        $openObserveEnvRaw = & docker inspect --format "{{json .Config.Env}}" $openObserveContainerId
        if ($LASTEXITCODE -ne 0) {
            throw "docker inspect for openobserve failed with exit code $LASTEXITCODE"
        }
        $openObserveEnv = @{}
        foreach ($entry in ($openObserveEnvRaw | ConvertFrom-Json)) {
            $parts = $entry -split "=", 2
            if ($parts.Length -eq 2) {
                $openObserveEnv[$parts[0]] = $parts[1]
            }
        }
        $openObserveEmail = $openObserveEnv["ZO_ROOT_USER_EMAIL"]
        $openObservePassword = $openObserveEnv["ZO_ROOT_USER_PASSWORD"]
        if ([string]::IsNullOrWhiteSpace($openObserveHostPort) -or [string]::IsNullOrWhiteSpace($openObserveEmail) -or [string]::IsNullOrWhiteSpace($openObservePassword)) {
            throw "OpenObserve is running, but its mapped port or root credentials could not be resolved."
        }
        $env:TEST_OPENOBSERVE_URL = "http://$openObserveHostPort"
        $env:TEST_OPENOBSERVE_EMAIL = $openObserveEmail
        $env:TEST_OPENOBSERVE_PASSWORD = $openObservePassword
    }
    $env:POSTGRES_HOST = "127.0.0.1"
    $env:POSTGRES_PORT = "15432"
    $env:POSTGRES_USER = $postgresUser
    $env:POSTGRES_PASSWORD = $postgresPassword
    $env:POSTGRES_DB = $testDatabase
    $env:QDRANT_URL = "http://127.0.0.1:16333"
    $env:EVIDENCE_COLLECTION_NAME = "evidentrag_test_evidence"
    $env:REDIS_URL = "redis://127.0.0.1:16379/1"
    $env:OTEL_ENABLED = "false"

    Write-Host "Running service tests in disposable PostgreSQL database $testDatabase"
    Push-Location (Join-Path $repoRoot "server")
    try {
        & uv run pytest @PytestArgs
        $pytestExitCode = $LASTEXITCODE
    } finally {
        Pop-Location
    }
} catch {
    Write-Host "Test setup or run failed: $_" -ForegroundColor Red
    $pytestExitCode = 1
} finally {
    if ($testDatabaseCreated) {
        try {
            if ($testDatabase -notmatch '^test_run_[0-9a-f]{32}$') {
                throw "Refusing to remove unexpected test database name: $testDatabase"
            }
            Invoke-Compose @("exec", "-T", "postgres", "dropdb", "-U", $postgresUser, "--if-exists", "--force", $testDatabase)
        } catch {
            $cleanupFailed = $true
            Write-Warning "Could not remove temporary database ${testDatabase}: $_"
        }
    }
    if ($publicationDatabaseCreated) {
        try {
            if ($publicationDatabase -notmatch '^test_publication_[0-9a-f]{32}$') {
                throw "Refusing to remove unexpected publication database name: $publicationDatabase"
            }
            Invoke-Compose @("exec", "-T", "postgres", "dropdb", "-U", $postgresUser, "--if-exists", "--force", $publicationDatabase)
        } catch {
            $cleanupFailed = $true
            Write-Warning "Could not remove temporary database ${publicationDatabase}: $_"
        }
    }
    foreach ($name in $environmentNames) {
        [Environment]::SetEnvironmentVariable($name, $previousEnvironment[$name], "Process")
    }
    if ($cleanupFailed) {
        $pytestExitCode = 1
    }
}

exit $pytestExitCode
