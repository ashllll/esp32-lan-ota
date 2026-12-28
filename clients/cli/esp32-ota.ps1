<#
.SYNOPSIS
    One-command build, upload, MQTT notify & remote log CLI for esp32-lan-ota (Windows PowerShell).
.DESCRIPTION
    Supports PlatformIO and ESP-IDF projects, direct .bin uploads, MQTT v3.1.1 publish (--notify),
    project metadata queries (--info), and remote device log retrieval (--logs).
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$DefaultOtaUrl = "http://127.0.0.1:8090"
$MqttHost = if ($env:ESP32_MQTT_HOST) { $env:ESP32_MQTT_HOST } else { "" }
$MqttPort = if ($env:ESP32_MQTT_PORT) { [int]$env:ESP32_MQTT_PORT } else { 1883 }

$Project = ""
$Version = ""
$Notes = ""
$PioEnv = ""
$BinPath = ""
$OtaUrl = if ($env:ESP32_OTA_URL) { $env:ESP32_OTA_URL } else { "" }
$NoBuild = $false
$NotifyMqtt = $false
$MqttTopic = ""
$Mode = "deploy"
$QueryTarget = ""
$LogLimit = 100

function Show-Usage {
@"
esp32-ota — Build & deploy ESP32 firmware to your LAN OTA server (Windows)

Usage:
  esp32-ota [options]                      Auto-detect PlatformIO / ESP-IDF, build & upload
  esp32-ota --bin <firmware.bin> [options] Skip build and upload an existing .bin file
  esp32-ota --info <project>               Show latest OTA metadata (latest.json) for a project
  esp32-ota --logs <device> [limit]        Fetch remote debug logs for a device (default: 100)

Options:
  -p, --project <name>   Project name (default: sanitized current directory name)
  -v, --version <ver>    Version string (default: git describe or 0.0.0-YYYYMMDD.HHMMSS)
  -n, --notes <text>     Release notes (default: latest git commit subject)
  -e, --env <pio_env>    PlatformIO environment name (for multi-env platformio.ini)
  -b, --bin <path>       Path to firmware .bin (implies --no-build)
      --no-build         Skip build and upload the newest built .bin in this project
  -u, --url <base_url>   OTA server base URL (overrides ESP32_OTA_URL / ESP32_OTA_URLS)
      --notify           Publish latest.json to MQTT broker after upload
      --topic <topic>    MQTT topic for --notify (default: ota/<project>/update)
  -h, --help             Show this help message

Environment:
  ESP32_OTA_URL          Single OTA server base URL (default: http://127.0.0.1:8090)
  ESP32_OTA_URLS         Comma- or space-separated list of candidate OTA URLs to auto-probe
  ESP32_MQTT_HOST        MQTT broker host (default: hostname of resolved OTA URL or 127.0.0.1)
  ESP32_MQTT_PORT        MQTT broker port (default: 1883)
  ESP32_MQTT_USER        Optional MQTT username
  ESP32_MQTT_PASSWORD    Optional MQTT password
"@ | Write-Output
}

function Fail([string]$Message) {
    Write-Error "Error: $Message"
    exit 1
}

function Sanitize-Id([string]$Raw, [string]$Fallback) {
    $s = ([regex]::Replace($Raw.Trim(), '[^A-Za-z0-9._-]+', '-')).Trim('.', '_', '-')
    if (-not $s -or ($s -notmatch '^[A-Za-z0-9]')) {
        return $Fallback
    }
    return $s
}

function Resolve-OtaUrl {
    if ($OtaUrl) {
        return $OtaUrl.TrimEnd('/')
    }

    $candidates = @()
    if ($env:ESP32_OTA_URLS) {
        $candidates = @($env:ESP32_OTA_URLS -split '[,\s]+' | Where-Object { $_ } | ForEach-Object { $_.TrimEnd('/') })
    }

    if ($candidates.Count -eq 0) {
        return $DefaultOtaUrl
    }
    if ($candidates.Count -eq 1) {
        return $candidates[0]
    }

    foreach ($u in $candidates) {
        try {
            $null = Invoke-WebRequest -Uri "$u/health" -TimeoutSec 2 -UseBasicParsing
            return $u
        } catch {
            continue
        }
    }
    Fail "Unable to reach any OTA server in ESP32_OTA_URLS ($($candidates -join ', ')). Use -u http://<host>:8090."
}

function Encode-MqttRemainingLength([int]$Length) {
    $bytes = New-Object System.Collections.Generic.List[byte]
    $n = $Length
    do {
        $b = $n % 128
        $n = [math]::Floor($n / 128)
        if ($n -gt 0) { $b = $b -bor 0x80 }
        $bytes.Add([byte]$b)
    } while ($n -gt 0)
    return $bytes.ToArray()
}

function Encode-MqttString([string]$Text) {
    $utf8 = [System.Text.Encoding]::UTF8.GetBytes($Text)
    $lenHi = [byte](($utf8.Length -shr 8) -band 0xFF)
    $lenLo = [byte]($utf8.Length -band 0xFF)
    $out = New-Object byte[] ($utf8.Length + 2)
    $out[0] = $lenHi
    $out[1] = $lenLo
    [Array]::Copy($utf8, 0, $out, 2, $utf8.Length)
    return $out
}

function Join-Bytes([byte[][]]$Chunks) {
    $total = 0
    foreach ($c in $Chunks) { $total += $c.Length }
    $buf = New-Object byte[] $total
    $pos = 0
    foreach ($c in $Chunks) {
        [Array]::Copy($c, 0, $buf, $pos, $c.Length)
        $pos += $c.Length
    }
    return $buf
}

function Publish-Mqtt([string]$TargetHost, [int]$TargetPort, [string]$Topic, [string]$Payload) {
    $flags = [byte]0x02 # Clean Session
    $payloadParts = New-Object System.Collections.Generic.List[byte[]]
    $payloadParts.Add((Encode-MqttString "esp32-ota-cli"))

    $mqttUser = if ($env:ESP32_MQTT_USER) { $env:ESP32_MQTT_USER } else { "" }
    $mqttPass = if ($env:ESP32_MQTT_PASSWORD) { $env:ESP32_MQTT_PASSWORD } else { "" }
    if ($mqttUser) {
        $flags = $flags -bor 0x80
        $payloadParts.Add((Encode-MqttString $mqttUser))
        if ($mqttPass) {
            $flags = $flags -bor 0x40
            $payloadParts.Add((Encode-MqttString $mqttPass))
        }
    }

    $connectPayload = Join-Bytes $payloadParts.ToArray()
    $vh = Join-Bytes @(
        (Encode-MqttString "MQTT"),
        ([byte[]]@(0x04, $flags, 0x00, 0x0A))
    )
    $connectPkt = Join-Bytes @(
        ([byte[]]@(0x10)),
        (Encode-MqttRemainingLength ($vh.Length + $connectPayload.Length)),
        $vh,
        $connectPayload
    )

    $topicBytes = Encode-MqttString $Topic
    $msgBytes = [System.Text.Encoding]::UTF8.GetBytes($Payload)
    $pubPkt = Join-Bytes @(
        ([byte[]]@(0x30)),
        (Encode-MqttRemainingLength ($topicBytes.Length + $msgBytes.Length)),
        $topicBytes,
        $msgBytes
    )
    $discPkt = [byte[]]@(0xE0, 0x00)

    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $async = $client.BeginConnect($TargetHost, $TargetPort, $null, $null)
        if (-not $async.AsyncWaitHandle.WaitOne(3000, $false)) {
            throw "MQTT TCP connect timed out"
        }
        $client.EndConnect($async)
        $stream = $client.GetStream()
        $stream.ReadTimeout = 3000
        $stream.WriteTimeout = 3000
        $stream.Write($connectPkt, 0, $connectPkt.Length)
        $resp = New-Object byte[] 4
        $read = $stream.Read($resp, 0, 4)
        if ($read -lt 4 -or $resp[0] -ne 0x20 -or $resp[3] -ne 0x00) {
            throw "MQTT CONNACK failed"
        }
        $stream.Write($pubPkt, 0, $pubPkt.Length)
        $stream.Write($discPkt, 0, $discPkt.Length)
        $stream.Flush()
    } finally {
        $client.Close()
    }
}

# Parse raw CLI arguments so Unix-style flags (--project, -v, etc.) work cleanly
$i = 0
while ($i -lt $args.Count) {
    $arg = [string]$args[$i]
    switch ($arg) {
        { $_ -in "-p", "--project" } { $i++; if ($i -ge $args.Count) { Fail "Missing value for --project" }; $Project = $args[$i] }
        { $_ -in "-v", "--version" } { $i++; if ($i -ge $args.Count) { Fail "Missing value for --version" }; $Version = $args[$i] }
        { $_ -in "-n", "--notes" }   { $i++; if ($i -ge $args.Count) { Fail "Missing value for --notes" };   $Notes = $args[$i] }
        { $_ -in "-e", "--env" }     { $i++; if ($i -ge $args.Count) { Fail "Missing value for --env" };     $PioEnv = $args[$i] }
        { $_ -in "-b", "--bin" }     { $i++; if ($i -ge $args.Count) { Fail "Missing value for --bin" };     $BinPath = $args[$i]; $NoBuild = $true }
        "--no-build"                 { $NoBuild = $true }
        { $_ -in "-u", "--url" }     { $i++; if ($i -ge $args.Count) { Fail "Missing value for --url" };     $OtaUrl = $args[$i] }
        "--notify"                   { $NotifyMqtt = $true }
        "--topic"                    { $i++; if ($i -ge $args.Count) { Fail "Missing value for --topic" };   $MqttTopic = $args[$i] }
        "--info"                     { $i++; if ($i -ge $args.Count) { Fail "Missing project for --info" };  $Mode = "info"; $QueryTarget = $args[$i] }
        "--logs" {
            $i++
            if ($i -ge $args.Count) { Fail "Missing device name for --logs" }
            $Mode = "logs"
            $QueryTarget = $args[$i]
            if (($i + 1) -lt $args.Count -and ($args[$i + 1] -match '^\d+$')) {
                $i++
                $LogLimit = [int]$args[$i]
            }
        }
        { $_ -in "-h", "--help" }    { Show-Usage; exit 0 }
        default                      { Fail "Unknown option: $arg (use --help for usage)" }
    }
    $i++
}

$BaseUrl = Resolve-OtaUrl
if (-not $MqttHost) {
    try {
        $MqttHost = ([System.Uri]$BaseUrl).Host
    } catch {
        $MqttHost = "127.0.0.1"
    }
}

if ($Mode -eq "info") {
    $resp = Invoke-RestMethod -Uri "$BaseUrl/ota/$QueryTarget/latest.json" -Method Get
    $resp | ConvertTo-Json -Depth 6 | Write-Output
    exit 0
}

if ($Mode -eq "logs") {
    $resp = Invoke-WebRequest -Uri "$BaseUrl/api/logs/$QueryTarget?limit=$LogLimit&format=text" -Method Get -UseBasicParsing
    Write-Output $resp.Content
    exit 0
}

# Determine project name
if (-not $Project) {
    $Project = Sanitize-Id (Split-Path -Leaf (Get-Location).Path) "esp32-app"
} else {
    $Project = Sanitize-Id $Project ""
    if (-not $Project) { Fail "Invalid project name: must start with an alphanumeric character" }
}

# Determine version
$inGit = $false
if (Get-Command git -ErrorAction SilentlyContinue) {
    $null = & git rev-parse --is-inside-work-tree 2>$null
    if ($LASTEXITCODE -eq 0) { $inGit = $true }
}

if (-not $Version) {
    $fallbackVer = "0.0.0-" + (Get-Date -Format "yyyyMMdd.HHmmss")
    if ($inGit) {
        $gitVer = (& git describe --tags --always --dirty 2>$null)
        if ($LASTEXITCODE -eq 0 -and $gitVer) {
            $Version = Sanitize-Id $gitVer $fallbackVer
        } else {
            $Version = $fallbackVer
        }
    } else {
        $Version = $fallbackVer
    }
} else {
    $Version = Sanitize-Id $Version ""
    if (-not $Version) { Fail "Invalid version: must start with an alphanumeric character" }
}

# Determine release notes
if (-not $Notes -and $inGit) {
    $commitSubj = (& git log -1 --pretty=%s 2>$null)
    if ($LASTEXITCODE -eq 0 -and $commitSubj) { $Notes = $commitSubj }
}

# Build & locate firmware.bin
if (-not $BinPath) {
    if (Test-Path "platformio.ini") {
        Write-Host "Detected PlatformIO project"
        if (-not $NoBuild) {
            if (-not (Get-Command pio -ErrorAction SilentlyContinue)) {
                Fail "'pio' not found in PATH. Install PlatformIO or use --bin."
            }
            if ($PioEnv) {
                & pio run -e $PioEnv
            } else {
                & pio run
            }
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }

        if ($PioEnv) {
            $BinPath = Join-Path ".pio\build\$PioEnv" "firmware.bin"
        } else {
            $found = Get-ChildItem -Path ".pio\build\*\firmware.bin" -ErrorAction SilentlyContinue |
                Sort-Object LastWriteTime -Descending | Select-Object -First 1
            if ($found) { $BinPath = $found.FullName }
        }
        if (-not $BinPath -or -not (Test-Path $BinPath)) {
            Fail "PlatformIO firmware.bin not found (check build output or specify -e <env>)."
        }
    } elseif ((Test-Path "CMakeLists.txt") -and ((Test-Path "sdkconfig") -or (Test-Path "main\CMakeLists.txt"))) {
        Write-Host "Detected ESP-IDF project"
        if (-not $NoBuild) {
            if (-not (Get-Command idf.py -ErrorAction SilentlyContinue)) {
                $idfExport = $null
                if ($env:IDF_PATH -and (Test-Path (Join-Path $env:IDF_PATH "export.ps1"))) {
                    $idfExport = Join-Path $env:IDF_PATH "export.ps1"
                } else {
                    $patterns = @(
                        "C:\Espressif\frameworks\esp-idf-*\export.ps1",
                        (Join-Path $HOME ".espressif\v*\esp-idf\export.ps1"),
                        (Join-Path $HOME "esp\esp-idf\export.ps1")
                    )
                    foreach ($pat in $patterns) {
                        $match = Get-ChildItem -Path $pat -ErrorAction SilentlyContinue | Select-Object -Last 1
                        if ($match) { $idfExport = $match.FullName }
                    }
                }
                if (-not $idfExport) {
                    Fail "'idf.py' not found and no ESP-IDF export.ps1 detected. Load ESP-IDF or use --bin."
                }
                Write-Host "Loading ESP-IDF environment: $idfExport"
                . $idfExport | Out-Null
            }
            & idf.py build
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        }

        if (-not (Test-Path "build\flasher_args.json")) {
            Fail "build\flasher_args.json not found. Build first or pass --bin."
        }
        $flasher = Get-Content -Raw "build\flasher_args.json" | ConvertFrom-Json
        if ($flasher.app -and $flasher.app.file) {
            $BinPath = Join-Path "build" $flasher.app.file
        }
        if (-not $BinPath -or -not (Test-Path $BinPath)) {
            Fail "Could not locate app firmware from build\flasher_args.json. Use --bin."
        }
    } else {
        Fail "Current directory is neither a PlatformIO nor an ESP-IDF project. Run from a project root or pass --bin <firmware.bin>."
    }
}

if (-not (Test-Path $BinPath)) {
    Fail "Firmware file does not exist: $BinPath"
}

$resolvedBin = (Resolve-Path $BinPath).Path
$sizeBytes = (Get-Item $resolvedBin).Length
Write-Host "Uploading firmware to $BaseUrl"
Write-Host "  Project: $Project | Version: $Version | File: $resolvedBin ($sizeBytes bytes)"

Add-Type -AssemblyName System.Net.Http
$httpClient = New-Object System.Net.Http.HttpClient
$content = New-Object System.Net.Http.MultipartFormDataContent
$fileStream = $null
try {
    $content.Add((New-Object System.Net.Http.StringContent($Project)), "project")
    $content.Add((New-Object System.Net.Http.StringContent($Version)), "version")
    $content.Add((New-Object System.Net.Http.StringContent($Notes)), "notes")
    $fileStream = [System.IO.File]::OpenRead($resolvedBin)
    $streamContent = New-Object System.Net.Http.StreamContent($fileStream)
    $streamContent.Headers.ContentType = [System.Net.Http.Headers.MediaTypeHeaderValue]::Parse("application/octet-stream")
    $content.Add($streamContent, "file", (Split-Path -Leaf $resolvedBin))

    $response = $httpClient.PostAsync("$BaseUrl/api/upload", $content).GetAwaiter().GetResult()
    $respBody = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
    if (-not $response.IsSuccessStatusCode) {
        Fail "Upload failed (HTTP $([int]$response.StatusCode)): $respBody"
    }
} finally {
    if ($fileStream) { $fileStream.Dispose() }
    $content.Dispose()
    $httpClient.Dispose()
}

Write-Host "Upload succeeded:"
$respBody | ConvertFrom-Json | ConvertTo-Json -Depth 6 | Write-Output
Write-Host ""
Write-Host "OTA Endpoints:"
Write-Host "  Metadata:  $BaseUrl/ota/$Project/latest.json"
Write-Host "  Firmware:  $BaseUrl/ota/$Project/latest.bin"
Write-Host "  Dashboard: $BaseUrl/"

if ($NotifyMqtt) {
    $topic = if ($MqttTopic) { $MqttTopic } else { "ota/$Project/update" }
    $latestPayload = $respBody
    try {
        $latestPayload = (Invoke-WebRequest -Uri "$BaseUrl/ota/$Project/latest.json" -Method Get -UseBasicParsing).Content
    } catch {
        $latestPayload = $respBody
    }
    try {
        Publish-Mqtt -TargetHost $MqttHost -TargetPort $MqttPort -Topic $topic -Payload $latestPayload
        Write-Host "MQTT notification published (${MqttHost}:${MqttPort}) -> topic: $topic"
    } catch {
        Write-Warning "Firmware uploaded, but MQTT publish failed (${MqttHost}:${MqttPort}): $_"
    }
}
