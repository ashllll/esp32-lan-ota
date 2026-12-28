# esp32-lan-ota

Lightweight self-hosted **ESP32 LAN HTTP OTA firmware server**, **remote debug log collector**, **EMQX MQTT broker**, and **one-command PlatformIO / ESP-IDF build & deploy CLI** (macOS, Linux, and Windows).

Built with **zero external Python dependencies** (Python 3.12 stdlib only) for minimal memory footprint and effortless deployment on any NAS, home server, Raspberry Pi, or workstation.

---

## Architecture

```
                         ┌──────────────────────────────────────────────┐
                         │        Docker Host (NAS / Linux / Pi)        │
  PlatformIO / ESP-IDF   │                                              │
  ┌──────────────────┐   │  ┌────────────────────────────────────────┐  │
  │   esp32-ota CLI  │───┼─▶│  esp32-ota (Python 3.12, :8090)        │  │
  │  (Bash / PS1)    │   │  │  • Web UI + REST API                   │  │
  └────────┬─────────┘   │  │  • Versioned firmware + SHA-256 + roll │  │
           │ --notify    │  │  • Per-device rotating remote logs     │  │
           │             │  │  • Optional Bark / ServerChan alerts   │  │
           ▼             │  └──────────────────▲─────────────────────┘  │
  ┌──────────────────┐   │                     │ GET /ota/<proj>/latest │
  │  EMQX 5.8 (:1883)│◀──┼─────────────────────┤ POST /api/log/<dev>    │
  │  topic: ota/…    │   │                     │                        │
  └────────┬─────────┘   └─────────────────────┼────────────────────────┘
           │ MQTT trigger                      │
           ▼                                   │
     ┌─────────────────────────────────────────┴──┐
     │             ESP32 Devices (LAN)            │
     └────────────────────────────────────────────┘
```

## Features

- **Plain-HTTP LAN OTA**: Ideal for ESP32 / ESP32-S3 / ESP32-C3 devices without TLS certificate overhead on a trusted local network.
- **Versioned Releases & Instant Rollback**: Stores every uploaded `.bin` with atomic writes, SHA-256 checksums (`ETag` & `X-Firmware-SHA256` headers), release notes, Web UI rollback, and automatic `latest` promotion on delete.
- **Remote Debug Log Collector**: Accepts plain-text or structured JSON logs over `POST /api/log/<device>` with automatic size-based rotation and a live filterable Web UI viewer.
- **Bundled EMQX 5.8 Broker**: Optional instant OTA push notifications to ESP32 devices over MQTT (`ota/<project>/update`).
- **One-Command Cross-Platform CLI**: Auto-detects PlatformIO (`platformio.ini`) and ESP-IDF (`CMakeLists.txt` + `build/flasher_args.json`), builds, uploads, prints OTA URLs, queries metadata (`--info`), tails remote logs (`--logs`), and publishes MQTT triggers (`--notify`).
- **Optional Upload Notifications**: Asynchronous Bark and ServerChan push notifications when new firmware is published.

---

## Quick Start

### 1. Configure & Start Services

```bash
git clone https://github.com/ashllll/esp32-lan-ota.git
cd esp32-lan-ota
cp .env.example .env
```

Edit `.env` and set a strong `EMQX_DASHBOARD_PASSWORD` (required by `docker-compose.yml`), plus optional timezone or port overrides:

```bash
docker compose up -d
```

Open the Web Dashboard at `http://<YOUR_HOST>:8090/` and the EMQX Dashboard at `http://<YOUR_HOST>:18083/`.

Verify health:

```bash
curl http://<YOUR_HOST>:8090/health
```

### Note for Linux 10GbE NICs (e.g., AQC113C `atlantic` driver)

On some Linux hosts using Marvell/Aquantia 10GbE NICs (`atlantic` driver with GRO enabled), Docker bridge NAT may stall large HTTP transfers. If you encounter upload/download timeouts, switch `esp32-ota` in `docker-compose.yml` from `ports:` to host networking:

```yaml
  esp32-ota:
    image: python:3.12-slim
    container_name: esp32-ota
    restart: unless-stopped
    network_mode: host
    environment:
      - PORT=${OTA_PORT:-8090}
```

---

## HTTP API Reference

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/` | Built-in dark-mode Web Dashboard (upload, manage releases, view live logs) |
| `GET` | `/health` | Health check (`{"status": "ok", "time": "..."}`) |
| `POST` | `/api/upload` | Multipart upload (`project`, `version`, `notes`, `file`); updates `latest.bin` & `latest.json` |
| `GET` | `/api/projects` | List all projects, latest metadata, and version history |
| `POST` | `/api/projects/<project>/rollback` | Body `{"version": "1.0.0"}` — switch `latest` to an earlier version |
| `DELETE` | `/api/projects/<project>/<version>` | Delete a version (auto-promotes newest remaining release if needed) |
| `GET` | `/ota/<project>/latest.json` | Latest release metadata (`version`, `url`, `sha256`, `size`, `updated_at`, `notes`) |
| `GET`/`HEAD` | `/ota/<project>/latest.bin` | Download latest firmware binary (includes `ETag`, `X-Firmware-SHA256`, `X-Firmware-Version`) |
| `GET`/`HEAD` | `/ota/<project>/<version>/firmware.bin` | Download a specific version binary |
| `POST` | `/api/log/<device>` | Append plain-text or JSON log (`{"level","tag","msg",...}`) |
| `GET` | `/api/devices` | List devices that have uploaded logs |
| `GET` | `/api/logs/<device>?limit=100&format=json\|text` | Fetch recent logs for `<device>` (max `2000` lines) |
| `DELETE` | `/api/logs/<device>` | Clear all log files for `<device>` |

> URLs returned inside `latest.json` and `/api/projects` are derived automatically from the incoming HTTP `Host` header (or overridden via `PUBLIC_BASE_URL` / `DEFAULT_HOST` in `.env`).

---

## CLI Installation & Usage

### macOS / Linux

```bash
install -m 0755 clients/cli/esp32-ota ~/.local/bin/esp32-ota
```

Set your server address in `~/.zshrc` or `~/.bashrc`:

```bash
export ESP32_OTA_URL="http://<YOUR_OTA_HOST>:8090"
# Or provide multiple fallback URLs (probed automatically via /health):
# export ESP32_OTA_URLS="http://ota.local:8090,http://<FALLBACK_HOST>:8090"
```

### Windows (PowerShell / CMD)

Add `clients\cli` to your `PATH` (contains both `esp32-ota.cmd` and `esp32-ota.ps1`), then configure:

```powershell
setx ESP32_OTA_URL "http://<YOUR_OTA_HOST>:8090"
```

### CLI Examples

```bash
# Inside a PlatformIO or ESP-IDF project root: build, auto-version from git, and upload
esp32-ota

# Specify version, release notes, and publish MQTT update notification (ota/<project>/update)
esp32-ota -v 1.2.0 -n "Fix Wi-Fi reconnect" --notify

# Target a specific PlatformIO environment and custom project name
esp32-ota -e esp32s3 -p smart-lamp

# Skip build and upload an existing binary directly
esp32-ota --bin build/app.bin -p sensor -v 0.9.0 -u http://<YOUR_OTA_HOST>:8090

# Inspect latest OTA metadata for a project
esp32-ota --info smart-lamp

# Fetch the last 50 remote debug log lines from a device
esp32-ota --logs esp32-01 50
```

### CLI Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `ESP32_OTA_URL` | `http://127.0.0.1:8090` | Explicit OTA server base URL (overridden by `-u/--url`) |
| `ESP32_OTA_URLS` | *(unset)* | Comma- or space-separated candidate URLs to probe via `/health` |
| `ESP32_MQTT_HOST` | Host of resolved OTA URL | MQTT broker host for `--notify` |
| `ESP32_MQTT_PORT` | `1883` | MQTT broker port for `--notify` |
| `ESP32_MQTT_USER` | *(unset)* | Optional MQTT username |
| `ESP32_MQTT_PASSWORD` | *(unset)* | Optional MQTT password |

---

## ESP32 Client Integration

Full copy-pasteable examples are included in [`examples/`](examples/):

- **Arduino / PlatformIO**: [`examples/arduino_ota_and_log.ino`](examples/arduino_ota_and_log.ino) — checks `GET /ota/<project>/latest.json`, applies `HTTPUpdate`, and posts JSON debug logs to `POST /api/log/<device>`.
- **ESP-IDF 5.x**: [`examples/espidf_ota_and_log.c`](examples/espidf_ota_and_log.c) — uses `esp_https_ota` with `CONFIG_ESP_HTTPS_OTA_ALLOW_HTTP=y` to pull `/ota/<project>/latest.bin` and posts JSON logs via `esp_http_client`.

Quick `curl` test for remote logging:

```bash
curl -X POST -H "Content-Type: application/json" \
  -d '{"level":"INFO","tag":"WIFI","msg":"connected","rssi":-54}' \
  http://<YOUR_OTA_HOST>:8090/api/log/esp32-01
```

---

## Optional Push Notifications

Configure either or both in `.env` to receive instant notifications whenever a firmware binary is uploaded:

- **Bark**: Set `BARK_URL=https://api.day.app` (or your self-hosted Bark URL) and `BARK_KEY=<your-device-key>` (or put the full Bark push URL directly in `BARK_KEY`).
- **ServerChan Turbo**: Set `SERVERCHAN_KEY=<your-sendkey>`.

Leave them empty to disable notifications.

---

## Security Notice

This service is designed for **trusted local networks (LAN)** using plain HTTP so constrained ESP32 devices can update quickly without TLS certificate management. Do **not** expose port `8090` or anonymous MQTT port `1883` directly to the public internet without placing them behind a VPN (e.g., WireGuard / Tailscale) or an authenticated HTTPS reverse proxy. Always set a strong `EMQX_DASHBOARD_PASSWORD` in `.env`.

---

## License

[MIT](LICENSE)
