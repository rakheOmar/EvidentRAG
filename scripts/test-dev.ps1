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
    "POSTGRES_HOST", "POSTGRES_PORT",
    "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB", "QDRANT_URL",
    "EVIDENCE_COLLECTION_NAME", "REDIS_URL", "OTEL_ENABLED"
)
$previousEnvironment = @{}
foreach ($name in $environmentNames) {
    $previousEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, "Process")
}

$publicationDatabase = "test_publication_$([guid]::NewGuid().ToString('N'))"
$publicationDatabaseCreated = $false
$pytestExitCode = 1

try {
    $requiredServices = @("postgres", "qdrant", "redis")
    $existingServices = Get-ComposeServices
    $runningServices = Get-ComposeServices -Running
    $missingServices = @($requiredServices | Where-Object { $_ -notin $existingServices })
    if ($missingServices.Count -gt 0) {
        throw "The existing dev project is missing containers for: $($missingServices -join ', '). Start the dev stack once using the README instructions, then rerun this script."
    }
    $stoppedServices = @($requiredServices | Where-Object { $_ -notin $runningServices })
    if ($stoppedServices.Count -gt 0) {
        throw "Dev services are stopped: $($stoppedServices -join ', '). Start the existing containers with 'docker compose --project-name evidentrag-docker-dev -f docker-compose.dev.yml start $($stoppedServices -join ' ')'."
    }

    $postgresUser = Get-ComposeValue @("exec", "-T", "postgres", "printenv", "POSTGRES_USER")
    $postgresPassword = Get-ComposeValue @("exec", "-T", "postgres", "printenv", "POSTGRES_PASSWORD")
    $existingTestDatabase = Get-ComposeValue @(
        "exec", "-T", "postgres", "psql", "-U", $postgresUser,
        "-d", "postgres", "-tAc",
        "SELECT 1 FROM pg_database WHERE datname = 'test_ownership'"
    )
    if ($existingTestDatabase -ne "1") {
        Invoke-Compose @("exec", "-T", "postgres", "createdb", "-U", $postgresUser, "test_ownership")
    }
    Invoke-Compose @("exec", "-T", "postgres", "createdb", "-U", $postgresUser, $publicationDatabase)
    $publicationDatabaseCreated = $true

    $encodedUser = [uri]::EscapeDataString($postgresUser)
    $encodedPassword = [uri]::EscapeDataString($postgresPassword)
    $publicationUrl = "postgresql+asyncpg://${encodedUser}:${encodedPassword}@127.0.0.1:15432/${publicationDatabase}"

    $env:TEST_ALLOW_DESTRUCTIVE_SCHEMA_RESET = "true"
    $env:TEST_POSTGRES_DB = "test_ownership"
    $env:TEST_POSTGRES_HOST = "127.0.0.1"
    $env:TEST_POSTGRES_PORT = "15432"
    $env:TEST_POSTGRES_USER = $postgresUser
    $env:TEST_POSTGRES_PASSWORD = $postgresPassword
    $env:TEST_QDRANT_URL = "http://127.0.0.1:16333"
    $env:PUBLICATION_TEST_DATABASE_URL = $publicationUrl
    $env:EVIDENTRAG_SNAPSHOT_DOCKER_TEST = "0"
    $env:POSTGRES_HOST = "127.0.0.1"
    $env:POSTGRES_PORT = "15432"
    $env:POSTGRES_USER = $postgresUser
    $env:POSTGRES_PASSWORD = $postgresPassword
    $env:POSTGRES_DB = "test_ownership"
    $env:QDRANT_URL = "http://127.0.0.1:16333"
    $env:EVIDENCE_COLLECTION_NAME = "evidentrag_test_evidence"
    $env:REDIS_URL = "redis://127.0.0.1:16379/1"
    $env:OTEL_ENABLED = "false"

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
    if ($publicationDatabaseCreated) {
        try {
            Invoke-Compose @("exec", "-T", "postgres", "dropdb", "-U", $postgresUser, "--if-exists", $publicationDatabase)
        } catch {
            Write-Warning "Could not remove temporary database ${publicationDatabase}: $_"
        }
    }
    foreach ($name in $environmentNames) {
        [Environment]::SetEnvironmentVariable($name, $previousEnvironment[$name], "Process")
    }
}

exit $pytestExitCode
