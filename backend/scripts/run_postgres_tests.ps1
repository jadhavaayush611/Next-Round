param (
    [string]$ContainerName = "nextround-db",
    [int]$Port = 5432,
    [string]$HostName = "localhost",
    [string]$User = "nextround_user",
    [string]$Password = "nextround_password",
    [string]$Database = "nextround_db",
    [int]$WaitTimeoutSeconds = 30,
    [string]$PytestArgs = "-v"
)

$ErrorActionPreference = "Stop"

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host " NextRound PostgreSQL Integration Test Runner" -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan

function Test-PortOpen([string]$targetHost, [int]$targetPort) {
    try {
        $tcpClient = New-Object System.Net.Sockets.TcpClient
        $iar = $tcpClient.BeginConnect($targetHost, $targetPort, $null, $null)
        $wait = $iar.AsyncWaitHandle.WaitOne(1000, $false)
        if (-not $wait) {
            $tcpClient.Close()
            return $false
        }
        $tcpClient.EndConnect($iar)
        $tcpClient.Close()
        return $true
    } catch {
        return $false
    }
}

$alreadyReachable = Test-PortOpen -targetHost $HostName -targetPort $Port
$startedByScript = $false

if ($alreadyReachable) {
    Write-Host "[INFO] PostgreSQL is already running and reachable at $HostName`:$Port." -ForegroundColor Green
    Write-Host "[INFO] Using existing PostgreSQL instance. (Will NOT stop or replace container)." -ForegroundColor Green
} else {
    Write-Host "[INFO] PostgreSQL is not currently reachable on $HostName`:$Port. Inspecting Docker..." -ForegroundColor Yellow

    $dockerCmd = Get-Command docker -ErrorAction SilentlyContinue
    if (-not $dockerCmd) {
        Write-Host "[ERROR] 'docker' command is not available in PATH and PostgreSQL is not running." -ForegroundColor Red
        Write-Host "[ERROR] Please start Docker or ensure PostgreSQL is running at $HostName`:$Port." -ForegroundColor Red
        exit 1
    }

    try {
        $dockerInfo = docker ps 2>&1
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[ERROR] Docker daemon is not running or not responding." -ForegroundColor Red
            Write-Host "[ERROR] Details: $dockerInfo" -ForegroundColor Red
            exit 1
        }
    } catch {
        Write-Host "[ERROR] Failed to query Docker daemon: $_" -ForegroundColor Red
        exit 1
    }

    $containerStatus = docker ps -a --filter "name=${ContainerName}" --format "{{.Status}}"

    if ($containerStatus) {
        if ($containerStatus -like "Up*") {
            Write-Host "[INFO] Container '$ContainerName' is already running. Using existing container." -ForegroundColor Green
        } else {
            Write-Host "[INFO] Container '$ContainerName' exists but is stopped ($containerStatus)." -ForegroundColor Yellow
            Write-Host "[INFO] Starting existing container '$ContainerName' (preserving existing data)..." -ForegroundColor Yellow
            docker start $ContainerName
            $startedByScript = $true
        }
    } else {
        Write-Host "[INFO] No container '$ContainerName' found. Starting container via docker compose..." -ForegroundColor Yellow
        $composeFile = Join-Path $PSScriptRoot "..\..\docker-compose.yml"
        if (Test-Path $composeFile) {
            docker compose -f $composeFile up -d db
            $startedByScript = $true
        } else {
            Write-Host "[INFO] docker-compose.yml not found, starting postgres:17-alpine container directly..." -ForegroundColor Yellow
            docker run -d --name $ContainerName -e POSTGRES_USER=$User -e POSTGRES_PASSWORD=$Password -e POSTGRES_DB=$Database -p "$($Port):5432" postgres:17-alpine
            $startedByScript = $true
        }
    }

    Write-Host "[INFO] Waiting for PostgreSQL readiness on port $Port (timeout: ${WaitTimeoutSeconds}s)..." -ForegroundColor Cyan
    $ready = $false
    $stopwatch = [System.Diagnostics.Stopwatch]::StartNew()
    while ($stopwatch.Elapsed.TotalSeconds -lt $WaitTimeoutSeconds) {
        if (Test-PortOpen -targetHost $HostName -targetPort $Port) {
            $ready = $true
            break
        }
        Start-Sleep -Milliseconds 500
    }

    if (-not $ready) {
        Write-Host "[ERROR] PostgreSQL did not become ready within ${WaitTimeoutSeconds} seconds." -ForegroundColor Red
        exit 1
    }
    Write-Host "[INFO] PostgreSQL is ready and accepting connections." -ForegroundColor Green
}

$backendDir = Resolve-Path (Join-Path $PSScriptRoot "..")
Push-Location $backendDir
try {
    Write-Host "[INFO] Executing marked PostgreSQL integration tests in '$backendDir'..." -ForegroundColor Cyan
    $testUrl = "postgresql+psycopg://${User}:${Password}@${HostName}:${Port}/${Database}"
    $env:TEST_POSTGRES_URL = $testUrl

    $pytestPath = Join-Path $backendDir ".venv\Scripts\pytest.exe"
    if (Test-Path $pytestPath) {
        & $pytestPath -m postgres $PytestArgs
    } else {
        pytest -m postgres $PytestArgs
    }
    $testExitCode = $LASTEXITCODE
} finally {
    Pop-Location
    if ($alreadyReachable) {
        Write-Host "[INFO] Preserved pre-existing PostgreSQL container/service." -ForegroundColor Green
    } elseif ($startedByScript) {
        Write-Host "[INFO] Container '$ContainerName' was started by this runner. Preserving container." -ForegroundColor Green
    }
}

exit $testExitCode
