<#
.SYNOPSIS
    One-command build, upload, MQTT notify & remote log CLI for esp32-lan-ota (Windows PowerShell 5.1+).
.DESCRIPTION
    Supports PlatformIO and ESP-IDF projects, direct .bin uploads, MQTT v3.1.1 publish (--notify),
    project metadata queries (--info), and remote device log retrieval (--logs).
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

Add-Type -AssemblyName System.Net.Http

$DefaultOtaUrl = "http://127.0.0.1:8090"
$MqttHost = if ($env:ESP32_MQTT_HOST) { $env:ESP32_MQTT_HOST } else { "" }
$MqttPort = if ($env:ESP32_MQTT_PORT) { [int]$env:ESP32_MQTT_PORT } else { 1883 }

$Project = ""
$Version = ""
$Notes = ""
$NotesSet = $false
$PioEnv = ""
$BinPath = ""
$OtaUrl = if ($env:ESP32_OTA_URL) { $env:ESP32_OTA_URL } else { "" }
$AdminToken = if ($env:OTA_ADMIN_TOKEN) { $env:OTA_ADMIN_TOKEN } else { "" }
$NoBuild = $false
$NotifyMqtt = $false
$MqttTopic = ""
$Mode = "deploy"
$QueryTarget = ""
$LogLimit = 100

function Show-Usage {
@"
esp32-ota -- Build & deploy ESP32 firmware to your LAN OTA server (Windows)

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
  -t, --token <token>    Admin Bearer token (overrides OTA_ADMIN_TOKEN / tokens.env)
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
  OTA_ADMIN_TOKEN        Optional admin Bearer token (falls back to ~/.config/fnos-tools/tokens.env)
"@ | Write-Output
}

function Read-TokenFile([string]$Key) {
    $tokFile = Join-Path $HOME ".config/fnos-tools/tokens.env"
    if (-not (Test-Path -LiteralPath $tokFile -PathType Leaf)) {
        return ""
    }
    try {
        foreach ($raw in (Get-Content -LiteralPath $tokFile -Encoding UTF8 -ErrorAction Stop)) {
            $line = $raw.Trim()
            if (-not $line -or $line.StartsWith("#")) { continue }
            if ($line.StartsWith("export ")) { $line = $line.Substring(7).Trim() }
            $eq = $line.IndexOf("=")
            if ($eq -lt 1) { continue }
            $k = $line.Substring(0, $eq).Trim()
            if ($k -eq $Key) {
                $v = $line.Substring($eq + 1).Trim()
                if ($v.Length -ge 2 -and (($v.StartsWith('"') -and $v.EndsWith('"')) -or ($v.StartsWith("'") -and $v.EndsWith("'")))) {
                    $v = $v.Substring(1, $v.Length - 2)
                }
                return $v
            }
        }
    } catch {
        return ""
    }
    return ""
}

function Fail([string]$Message) {
    [Console]::Error.WriteLine("Error: $Message")
    exit 1
}

function Sanitize-Id([string]$Raw, [string]$Fallback) {
    $s = ([regex]::Replace($Raw.Trim(), '[^A-Za-z0-9._-]+', '-')).Trim('.', '_', '-')
    $s = [regex]::Replace($s, '\.{2,}', '.')
    if ($s.Length -gt 64) {
        $s = $s.Substring(0, 64).TrimEnd('.', '_', '-')
    }
    if (-not $s -or ($s -notmatch '^[A-Za-z0-9]') -or ($s -match '\.\.') -or ($s.ToLowerInvariant() -in @('latest.json', 'latest.bin'))) {
        return $Fallback
    }
    return $s
}

function Invoke-GitSafe([string[]]$GitArgs) {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        return $null
    }
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = & git @GitArgs 2>$null
        $code = $LASTEXITCODE
    } catch {
        return $null
    } finally {
        $ErrorActionPreference = $prevEap
    }
    if ($code -ne 0 -or $null -eq $out) {
        return $null
    }
    $joined = (($out | ForEach-Object { [string]$_ }) -join "`n").Trim()
    if (-not $joined) {
        return $null
    }
    return $joined
}

function Invoke-HttpGetUtf8([string]$Url, [int]$TimeoutSeconds = 10) {
    $client = New-Object System.Net.Http.HttpClient
    try {
        $client.Timeout = [TimeSpan]::FromSeconds($TimeoutSeconds)
        $response = $client.GetAsync($Url).GetAwaiter().GetResult()
        $bytes = $response.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult()
        $text = [System.Text.Encoding]::UTF8.GetString($bytes)
        if (-not $response.IsSuccessStatusCode) {
            throw "HTTP $([int]$response.StatusCode) from ${Url}: $text"
        }
        return $text
    } finally {
        $client.Dispose()
    }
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

    foreach ($u in $candidates) {
        try {
            $null = Invoke-HttpGetUtf8 -Url "$u/health" -TimeoutSeconds 2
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
        $n = [int][math]::Floor($n / 128)
        if ($n -gt 0) { $b = $b -bor 0x80 }
        $bytes.Add([byte]$b)
    } while ($n -gt 0)
    return ,$bytes.ToArray()
}

function Encode-MqttString([string]$Text) {
    $utf8 = [System.Text.Encoding]::UTF8.GetBytes($Text)
    if ($utf8.Length -gt 65535) {
        throw "MQTT string exceeds 65535 bytes"
    }
    $lenHi = [byte]([math]::Floor($utf8.Length / 256) -band 0xFF)
    $lenLo = [byte]($utf8.Length -band 0xFF)
    $out = New-Object byte[] ($utf8.Length + 2)
    $out[0] = $lenHi
    $out[1] = $lenLo
    [Array]::Copy($utf8, 0, $out, 2, $utf8.Length)
    return ,$out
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
    return ,$buf
}

function Publish-Mqtt([string]$TargetHost, [int]$TargetPort, [string]$Topic, [string]$Payload) {
    $flags = [byte]0x02 # Clean Session
    $payloadParts = New-Object System.Collections.Generic.List[byte[]]
    $payloadParts.Add((Encode-MqttString "esp32-ota-cli"))

    $mqttUser = if ($env:ESP32_MQTT_USER) { $env:ESP32_MQTT_USER } else { "" }
    $mqttPass = if ($env:ESP32_MQTT_PASSWORD) { $env:ESP32_MQTT_PASSWORD } else { "" }
    if ($mqttUser) {
        $flags = [byte]($flags -bor 0x80)
        $payloadParts.Add((Encode-MqttString $mqttUser))
        if ($mqttPass) {
            $flags = [byte]($flags -bor 0x40)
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
        $offset = 0
        while ($offset -lt 4) {
            $n = $stream.Read($resp, $offset, 4 - $offset)
            if ($n -le 0) { break }
            $offset += $n
        }
        if ($offset -lt 4 -or $resp[0] -ne 0x20 -or $resp[1] -ne 0x02 -or $resp[3] -ne 0x00) {
            throw "MQTT CONNACK failed"
        }
        $stream.Write($pubPkt, 0, $pubPkt.Length)
        $stream.Write($discPkt, 0, $discPkt.Length)
        $stream.Flush()
    } finally {
        $client.Close()
    }
}

function Add-FormStringPart(
    [System.Net.Http.MultipartFormDataContent]$Form,
    [string]$FieldName,
    [string]$Value
) {
    $part = New-Object System.Net.Http.StringContent($Value, [System.Text.Encoding]::UTF8)
    $disp = New-Object System.Net.Http.Headers.ContentDispositionHeaderValue("form-data")
    $disp.Name = '"' + $FieldName.Replace('"', '') + '"'
    $part.Headers.ContentDisposition = $disp
    $Form.Add($part)
}

# Parse raw CLI arguments so Unix-style flags (--project, -v, etc.) work cleanly
$i = 0
while ($i -lt $args.Count) {
    $arg = [string]$args[$i]
    switch ($arg) {
        { $_ -in "-p", "--project" } { $i++; if ($i -ge $args.Count -or -not [string]$args[$i]) { Fail "Missing value for $arg" }; $Project = [string]$args[$i] }
        { $_ -in "-v", "--version" } { $i++; if ($i -ge $args.Count -or -not [string]$args[$i]) { Fail "Missing value for $arg" }; $Version = [string]$args[$i] }
        { $_ -in "-n", "--notes" }   { $i++; if ($i -ge $args.Count) { Fail "Missing value for $arg" }; $Notes = [string]$args[$i]; $NotesSet = $true }
        { $_ -in "-e", "--env" }     { $i++; if ($i -ge $args.Count -or -not [string]$args[$i]) { Fail "Missing value for $arg" }; $PioEnv = [string]$args[$i] }
        { $_ -in "-b", "--bin" }     { $i++; if ($i -ge $args.Count -or -not [string]$args[$i]) { Fail "Missing value for $arg" }; $BinPath = [string]$args[$i]; $NoBuild = $true }
        "--no-build"                 { $NoBuild = $true }
        { $_ -in "-u", "--url" }     { $i++; if ($i -ge $args.Count -or -not [string]$args[$i]) { Fail "Missing value for $arg" }; $OtaUrl = [string]$args[$i] }
        { $_ -in "-t", "--token" }   { $i++; if ($i -ge $args.Count -or -not [string]$args[$i]) { Fail "Missing value for $arg" }; $AdminToken = [string]$args[$i] }
        "--notify"                   { $NotifyMqtt = $true }
        "--topic"                    { $i++; if ($i -ge $args.Count -or -not [string]$args[$i]) { Fail "Missing value for $arg" }; $MqttTopic = [string]$args[$i] }
        "--info"                     { $i++; if ($i -ge $args.Count -or -not [string]$args[$i]) { Fail "Missing project for --info" }; $Mode = "info"; $QueryTarget = [string]$args[$i] }
        "--logs" {
            $i++
            if ($i -ge $args.Count -or -not [string]$args[$i]) { Fail "Missing device name for --logs" }
            $Mode = "logs"
            $QueryTarget = [string]$args[$i]
            if (($i + 1) -lt $args.Count -and ([string]$args[$i + 1] -match '^\d+$')) {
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
    try {
        $rawJson = Invoke-HttpGetUtf8 -Url "$BaseUrl/ota/$QueryTarget/latest.json"
        $rawJson | ConvertFrom-Json | ConvertTo-Json -Depth 6 | Write-Output
        exit 0
    } catch {
        Fail $_.Exception.Message
    }
}

if ($Mode -eq "logs") {
    try {
        $rawLogs = Invoke-HttpGetUtf8 -Url "$BaseUrl/api/logs/$QueryTarget?limit=$LogLimit&format=text"
        if ($rawLogs) {
            [Console]::Out.Write($rawLogs)
            if (-not $rawLogs.EndsWith("`n")) {
                [Console]::Out.WriteLine()
            }
        }
        exit 0
    } catch {
        Fail $_.Exception.Message
    }
}

# Determine project name
if (-not $Project) {
    $Project = Sanitize-Id (Split-Path -Leaf (Get-Location).Path) "esp32-app"
} else {
    $Project = Sanitize-Id $Project ""
    if (-not $Project) { Fail "Invalid project name: must start with an alphanumeric character" }
}

# Determine version & git state safely under $ErrorActionPreference = "Stop"
$inGit = ((Invoke-GitSafe @("rev-parse", "--is-inside-work-tree")) -eq "true")

if (-not $Version) {
    $fallbackVer = "0.0.0-" + (Get-Date -Format "yyyyMMdd.HHmmss")
    if ($inGit) {
        $gitVer = Invoke-GitSafe @("describe", "--tags", "--always", "--dirty")
        if ($gitVer) {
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
if (-not $NotesSet -and -not $Notes -and $inGit) {
    $commitSubj = Invoke-GitSafe @("log", "-1", "--pretty=%s")
    if ($commitSubj) { $Notes = $commitSubj }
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
        $flasher = Get-Content -Raw -Encoding UTF8 "build\flasher_args.json" | ConvertFrom-Json
        if ($flasher.PSObject.Properties['app'] -and $flasher.app -and $flasher.app.PSObject.Properties['file'] -and $flasher.app.file) {
            $BinPath = Join-Path "build" ([string]$flasher.app.file)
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

$httpClient = New-Object System.Net.Http.HttpClient
if ($AdminToken -and $AdminToken.Trim()) {
    $AdminToken = $AdminToken.Trim()
} else {
    $AdminToken = (Read-TokenFile "OTA_ADMIN_TOKEN").Trim()
}
if ($AdminToken) {
    $httpClient.DefaultRequestHeaders.Authorization = New-Object System.Net.Http.Headers.AuthenticationHeaderValue("Bearer", $AdminToken)
}
$content = New-Object System.Net.Http.MultipartFormDataContent
$fileStream = $null
try {
    Add-FormStringPart -Form $content -FieldName "project" -Value $Project
    Add-FormStringPart -Form $content -FieldName "version" -Value $Version
    Add-FormStringPart -Form $content -FieldName "notes" -Value $Notes

    $fileStream = [System.IO.File]::OpenRead($resolvedBin)
    $streamContent = New-Object System.Net.Http.StreamContent($fileStream)
    $streamContent.Headers.ContentType = [System.Net.Http.Headers.MediaTypeHeaderValue]::Parse("application/octet-stream")
    $fileDisp = New-Object System.Net.Http.Headers.ContentDispositionHeaderValue("form-data")
    $fileDisp.Name = '"file"'
    $safeLeaf = (Split-Path -Leaf $resolvedBin).Replace('"', '_')
    $fileDisp.FileName = '"' + $safeLeaf + '"'
    $streamContent.Headers.ContentDisposition = $fileDisp
    $content.Add($streamContent)

    $response = $httpClient.PostAsync("$BaseUrl/api/upload", $content).GetAwaiter().GetResult()
    $respBytes = $response.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult()
    $respBody = [System.Text.Encoding]::UTF8.GetString($respBytes)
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
        $latestPayload = Invoke-HttpGetUtf8 -Url "$BaseUrl/ota/$Project/latest.json" -TimeoutSeconds 5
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
