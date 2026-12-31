#!/usr/bin/env python3
"""
ESP32 LAN OTA Firmware Server & Remote Debug Log Collector.
Zero external dependencies (Python 3.12 stdlib only).
"""

from __future__ import annotations

from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import hmac
import json
import os
import re
import shutil
import threading
import urllib.error
import urllib.parse
import urllib.request

PORT = int(os.environ.get("PORT", "8090"))
DATA_DIR = os.environ.get("DATA_DIR", "./data")
OTA_DIR = os.path.join(DATA_DIR, "ota")
LOG_DIR = os.path.join(DATA_DIR, "logs")
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "32")) * 1024 * 1024
MAX_LOG_REQ_BYTES = 256 * 1024
MAX_LOG_FILE_BYTES = int(
    os.environ.get("MAX_LOG_BYTES")
    or (int(os.environ.get("MAX_LOG_MB", "5")) * 1024 * 1024)
)
LOG_BACKUPS = 2
_TZ_OFFSET_ENV = os.environ.get("TZ_OFFSET_HOURS", "").strip()
TZ = timezone(timedelta(hours=int(_TZ_OFFSET_ENV))) if _TZ_OFFSET_ENV else datetime.now().astimezone().tzinfo

BARK_URL = os.environ.get("BARK_URL", "").strip().rstrip("/")
BARK_KEY = os.environ.get("BARK_KEY", "").strip().strip("/")
SERVERCHAN_KEY = os.environ.get("SERVERCHAN_KEY", "").strip()
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
DEFAULT_HOST = os.environ.get("DEFAULT_HOST", f"localhost:{PORT}").strip()
OTA_ADMIN_TOKEN = os.environ.get("OTA_ADMIN_TOKEN", "").strip()
ALLOWED_HOSTS = {
    h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()
}
ALLOWED_ORIGINS = {
    o.strip().lower().rstrip("/") for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()
}
TRUST_PROXY_HEADERS = os.environ.get("TRUST_PROXY_HEADERS", "0").strip().lower() in {"1", "true", "yes", "on"}
SOCKET_TIMEOUT_SEC = max(5.0, float(os.environ.get("SOCKET_TIMEOUT_SEC", "30")))
MAX_LOG_LOCKS = max(32, int(os.environ.get("MAX_LOG_LOCKS", "256")))

NAME_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
RESERVED_NAMES = {"latest.json", "latest.bin"}

_ota_lock = threading.Lock()
_log_locks: OrderedDict[str, threading.Lock] = OrderedDict()
_log_locks_guard = threading.Lock()


def ensure_dirs() -> None:
    os.makedirs(OTA_DIR, exist_ok=True)
    os.makedirs(LOG_DIR, exist_ok=True)


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def now_log_ts() -> str:
    return datetime.now(TZ).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def valid_name(val: str) -> bool:
    return bool(
        val
        and NAME_RE.match(val)
        and ".." not in val
        and val.lower() not in RESERVED_NAMES
    )


def get_log_lock(device: str, create: bool = True) -> threading.Lock | None:
    with _log_locks_guard:
        lk = _log_locks.get(device)
        if lk is not None:
            _log_locks.move_to_end(device)
            return lk
        if not create:
            return None
        lk = threading.Lock()
        _log_locks[device] = lk
        while len(_log_locks) > MAX_LOG_LOCKS:
            _log_locks.popitem(last=False)
        return lk


def drop_log_lock(device: str) -> None:
    with _log_locks_guard:
        _log_locks.pop(device, None)


def notify_bark_async(title: str, body: str) -> None:
    if not BARK_KEY:
        return

    def _send():
        try:
            if BARK_KEY.startswith(("http://", "https://")):
                base = BARK_KEY.rstrip("/")
            elif BARK_URL:
                base = f"{BARK_URL}/{urllib.parse.quote(BARK_KEY, safe='')}"
            else:
                return
            url = f"{base}/{urllib.parse.quote(title, safe='')}/{urllib.parse.quote(body, safe='')}"
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                print(f"[{now_log_ts()}] [Bark] push HTTP {resp.status}", flush=True)
        except urllib.error.HTTPError as e:
            print(f"[{now_log_ts()}] [Bark] push failed: HTTPError status={e.code}", flush=True)
        except Exception as e:
            print(f"[{now_log_ts()}] [Bark] push failed: {type(e).__name__}", flush=True)

    threading.Thread(target=_send, daemon=True).start()


def notify_serverchan_async(title: str, desp: str) -> None:
    if not SERVERCHAN_KEY:
        return

    def _send():
        try:
            url = f"https://sctapi.ftqq.com/{urllib.parse.quote(SERVERCHAN_KEY, safe='')}.send"
            form = urllib.parse.urlencode({
                "title": title[:32],
                "desp": desp,
                "noip": "1",
            }).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=form,
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                sc_code = None
                try:
                    sc_code = json.loads(raw).get("code")
                except Exception:
                    pass
                print(f"[{now_log_ts()}] [ServerChan] push HTTP {resp.status} code={sc_code}", flush=True)
        except urllib.error.HTTPError as e:
            print(f"[{now_log_ts()}] [ServerChan] push failed: HTTPError status={e.code}", flush=True)
        except Exception as e:
            print(f"[{now_log_ts()}] [ServerChan] push failed: {type(e).__name__}", flush=True)

    threading.Thread(target=_send, daemon=True).start()


def parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    """Binary-safe RFC 7578 multipart/form-data parser."""
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    m = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, re.IGNORECASE)
    if not m:
        raise ValueError("Missing multipart boundary")
    boundary = (m.group(1) or m.group(2)).encode("latin-1")
    delim = b"--" + boundary
    parts = body.split(delim)
    for part in parts[1:]:
        if part.startswith(b"--"):
            break
        if part.startswith(b"\r\n"):
            part = part[2:]
        elif part.startswith(b"\n"):
            part = part[1:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        elif part.endswith(b"\n"):
            part = part[:-1]
        sep = b"\r\n\r\n"
        idx = part.find(sep)
        if idx == -1:
            sep = b"\n\n"
            idx = part.find(sep)
            if idx == -1:
                continue
        raw_hdr = part[:idx].decode("utf-8", errors="replace")
        payload = part[idx + len(sep):]
        disp = ""
        for line in raw_hdr.splitlines():
            if line.lower().startswith("content-disposition:"):
                disp = line.split(":", 1)[1].strip()
                break
        nm = re.search(r'(?:^|[;\s])name=(?:"([^"]+)"|([^;\s\r\n]+))', disp, re.IGNORECASE)
        if not nm:
            continue
        field_name = nm.group(1) if nm.group(1) is not None else nm.group(2)
        fn = re.search(r'(?:^|[;\s])filename=(?:"([^"]*)"|([^;\s\r\n]*))', disp, re.IGNORECASE)
        if fn is not None:
            filename = fn.group(1) if fn.group(1) is not None else fn.group(2)
            files[field_name] = (filename, payload)
        else:
            fields[field_name] = payload.decode("utf-8", errors="replace").strip()
    return fields, files


def atomic_write_bytes(path: str, data: bytes) -> None:
    tmp = f"{path}.tmp.{threading.get_ident()}"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: str, obj: dict) -> None:
    atomic_write_bytes(path, (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def read_json(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def list_projects_data(base_url: str) -> list[dict]:
    projects = []
    if not os.path.isdir(OTA_DIR):
        return projects
    for proj in sorted(os.listdir(OTA_DIR)):
        pdir = os.path.join(OTA_DIR, proj)
        if not os.path.isdir(pdir) or not valid_name(proj):
            continue
        latest = read_json(os.path.join(pdir, "latest.json"))
        version_entries: list[tuple[str, int, str, dict]] = []
        for item in os.listdir(pdir):
            vdir = os.path.join(pdir, item)
            if os.path.isdir(vdir) and valid_name(item):
                meta_path = os.path.join(vdir, "meta.json")
                fw_path = os.path.join(vdir, "firmware.bin")
                meta = read_json(meta_path)
                if meta and os.path.isfile(fw_path):
                    try:
                        mtime_ns = os.stat(meta_path).st_mtime_ns
                    except OSError:
                        mtime_ns = 0
                    meta["url"] = f"{base_url}/ota/{proj}/{item}/firmware.bin"
                    version_entries.append((meta.get("updated_at", ""), mtime_ns, item, meta))
        version_entries.sort(key=lambda r: (r[0], r[1], r[2]), reverse=True)
        versions = [r[3] for r in version_entries]
        if not latest and not versions:
            continue
        if latest:
            latest = dict(latest)
            latest["url"] = f"{base_url}/ota/{proj}/{latest.get('version', '')}/firmware.bin"
            latest["latest_bin_url"] = f"{base_url}/ota/{proj}/latest.bin"
            latest["latest_json_url"] = f"{base_url}/ota/{proj}/latest.json"
        projects.append({
            "project": proj,
            "latest": latest,
            "versions": versions,
        })
    return projects


def append_device_log(device: str, raw_body: bytes, content_type: str) -> int:
    text = raw_body.decode("utf-8", errors="replace").strip()
    if not text:
        return 0
    ts = now_log_ts()
    lines_to_write: list[str] = []
    if "json" in (content_type or "").lower() or (text.startswith("{") and text.endswith("}")):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                lvl = str(obj.get("level", obj.get("lvl", "INFO"))).upper()
                tag = obj.get("tag", "")
                msg = obj.get("msg", obj.get("message", ""))
                extras = {k: v for k, v in obj.items() if k not in ("level", "lvl", "tag", "msg", "message")}
                prefix = f"[{ts}] [{lvl}]" + (f" [{tag}]" if tag else "")
                if msg != "":
                    extra_s = (" " + json.dumps(extras, ensure_ascii=False)) if extras else ""
                    lines_to_write.append(f"{prefix} {msg}{extra_s}\n")
                else:
                    lines_to_write.append(f"[{ts}] {json.dumps(obj, ensure_ascii=False)}\n")
            else:
                lines_to_write.append(f"[{ts}] {json.dumps(obj, ensure_ascii=False)}\n")
        except Exception:
            for ln in text.splitlines():
                if ln.strip():
                    lines_to_write.append(f"[{ts}] {ln}\n")
    else:
        for ln in text.splitlines():
            if ln.strip():
                lines_to_write.append(f"[{ts}] {ln}\n")

    if not lines_to_write:
        return 0

    ensure_dirs()
    lk = get_log_lock(device)
    log_path = os.path.join(LOG_DIR, f"{device}.log")
    with lk:
        if os.path.exists(log_path) and os.path.getsize(log_path) >= MAX_LOG_FILE_BYTES:
            for idx in range(LOG_BACKUPS, 0, -1):
                src = log_path if idx == 1 else f"{log_path}.{idx - 1}"
                dst = f"{log_path}.{idx}"
                if os.path.exists(src):
                    os.replace(src, dst)
        with open(log_path, "a", encoding="utf-8") as f:
            f.writelines(lines_to_write)
    return len(lines_to_write)


def read_device_logs(device: str, limit: int) -> list[str]:
    limit = max(1, min(limit, 2000))
    log_path = os.path.join(LOG_DIR, f"{device}.log")
    candidates = [*(f"{log_path}.{i}" for i in range(LOG_BACKUPS, 0, -1)), log_path]
    if not any(os.path.exists(p) for p in candidates):
        return []
    buf: deque[str] = deque(maxlen=limit)
    lk = get_log_lock(device, create=True)
    assert lk is not None
    with lk:
        paths = [p for p in candidates if os.path.exists(p)]
        for p in paths:
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        buf.append(line.rstrip("\r\n"))
            except Exception:
                pass
    return list(buf)


def list_devices_data() -> list[dict]:
    out = []
    if not os.path.isdir(LOG_DIR):
        return out
    for fn in sorted(os.listdir(LOG_DIR)):
        if not fn.endswith(".log"):
            continue
        dev = fn[:-4]
        if not valid_name(dev):
            continue
        p = os.path.join(LOG_DIR, fn)
        st = os.stat(p)
        out.append({
            "device": dev,
            "size": st.st_size,
            "updated_at": datetime.fromtimestamp(st.st_mtime, TZ).isoformat(timespec="seconds"),
        })
    out.sort(key=lambda x: x["updated_at"], reverse=True)
    return out


INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ESP32 LAN OTA Server &amp; Remote Logs</title>
<style>
  :root {
    --bg: #0f172a; --card: #1e293b; --border: #334155;
    --text: #e2e8f0; --muted: #94a3b8; --accent: #38bdf8;
    --green: #22c55e; --amber: #f59e0b; --red: #ef4444;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: var(--bg); color: var(--text); line-height: 1.5; }
  header { padding: 18px 24px; border-bottom: 1px solid var(--border); display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; background: #111c33; }
  header h1 { margin: 0; font-size: 18px; }
  header .sub { font-size: 12px; color: var(--muted); }
  main { max-width: 1180px; margin: 20px auto; padding: 0 18px 40px; display: grid; gap: 18px; }
  .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 18px; }
  @media (max-width: 860px) { .grid-2 { grid-template-columns: 1fr; } }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px 18px; }
  .card h2 { margin: 0 0 12px; font-size: 15px; display: flex; align-items: center; justify-content: space-between; }
  label { display: block; font-size: 12px; color: var(--muted); margin: 8px 0 4px; }
  input[type=text], input[type=file], select { width: 100%; padding: 8px 10px; border-radius: 6px; border: 1px solid var(--border); background: #0f172a; color: var(--text); font-size: 13px; }
  button { cursor: pointer; border: none; border-radius: 6px; padding: 7px 12px; font-size: 12px; font-weight: 600; background: var(--accent); color: #0b1120; }
  button:hover { filter: brightness(1.08); }
  button.sec { background: #334155; color: var(--text); }
  button.warn { background: var(--amber); color: #0b1120; }
  button.danger { background: var(--red); color: #fff; }
  button.sm { padding: 4px 8px; font-size: 11px; }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .proj { border: 1px solid var(--border); border-radius: 8px; padding: 12px; margin-bottom: 10px; background: #162033; }
  .badge { display: inline-block; font-size: 11px; padding: 2px 7px; border-radius: 999px; background: rgba(56,189,248,.16); color: var(--accent); font-family: monospace; }
  .badge.ok { background: rgba(34,197,94,.16); color: var(--green); }
  .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
  .muted { color: var(--muted); font-size: 12px; }
  pre { background: #0b1120; border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; overflow: auto; font-size: 12px; margin: 8px 0 0; }
  #logBox { height: 340px; white-space: pre-wrap; word-break: break-all; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
  table { width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 12px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #263248; }
  th { color: var(--muted); font-weight: 500; }
  #toast { position: fixed; right: 18px; bottom: 18px; background: #22c55e; color: #052e16; padding: 8px 14px; border-radius: 8px; font-size: 13px; font-weight: 600; display: none; box-shadow: 0 8px 24px rgba(0,0,0,.35); }
</style>
</head>
<body>
<header>
  <div>
    <h1>ESP32 LAN OTA Firmware Server &amp; Remote Debug Logs</h1>
    <div class="sub">Plain HTTP (ESP-IDF / Arduino / PlatformIO) &middot; Endpoint <span id="originText" class="mono"></span></div>
  </div>
  <div class="row">
    <input type="password" id="adminToken" placeholder="Admin Bearer Token" style="width:190px;padding:6px 10px;border-radius:6px;border:1px solid var(--border);background:#0f172a;color:var(--text);font-size:12px">
    <button class="sec" onclick="refreshAll()">Refresh</button>
  </div>
</header>

<main>
  <div class="grid-2">
    <section class="card">
      <h2>Upload Firmware (.bin)</h2>
      <form id="uploadForm">
        <div class="grid-2" style="gap:10px">
          <div>
            <label>Project (project)</label>
            <input type="text" name="project" placeholder="e.g. esp32-sensor" required pattern="[A-Za-z0-9][A-Za-z0-9._-]{0,63}">
          </div>
          <div>
            <label>Version (version)</label>
            <input type="text" name="version" placeholder="e.g. 1.0.1" required pattern="[A-Za-z0-9][A-Za-z0-9._-]{0,63}">
          </div>
        </div>
        <label>Release Notes (notes, optional)</label>
        <input type="text" name="notes" placeholder="Fix Wi-Fi reconnect / add MQTT heartbeat">
        <label>Firmware Binary (.bin)</label>
        <input type="file" name="file" accept=".bin,application/octet-stream" required>
        <div class="row" style="margin-top:12px">
          <button type="submit" id="uploadBtn">Upload &amp; Set Latest</button>
          <span id="uploadStatus" class="muted"></span>
        </div>
      </form>
      <pre id="curlHint" class="mono"></pre>
    </section>

    <section class="card">
      <h2>Projects &amp; OTA Releases <span id="projCount" class="badge">0</span></h2>
      <div id="projectsList" class="muted">Loading...</div>
    </section>
  </div>

  <section class="card">
    <h2>
      <span>ESP32 Remote Debug Logs</span>
      <span class="row">
        <select id="deviceSelect" style="width:auto;min-width:170px" onchange="loadLogs()"></select>
        <input type="text" id="logFilter" placeholder="Filter keyword..." style="width:160px" oninput="renderLogs()">
        <label style="margin:0;display:flex;align-items:center;gap:4px;cursor:pointer">
          <input type="checkbox" id="autoRefresh" onchange="toggleAuto()"> Auto-refresh (3s)
        </label>
        <button class="sec sm" onclick="loadLogs()">Fetch</button>
        <button class="danger sm" onclick="clearLogs()">Clear</button>
      </span>
    </h2>
    <pre id="logBox">No device logs yet. Send plain text or JSON logs via POST /api/log/&lt;device&gt;.</pre>
    <pre id="logHint" class="mono"></pre>
  </section>
</main>
<div id="toast"></div>

<script>
const ORIGIN = location.origin;
document.getElementById('originText').textContent = ORIGIN;
document.getElementById('curlHint').textContent =
  `# One-liner firmware upload:\ncurl -F project=my-esp32 -F version=1.0.0 -F notes="init" -F file=@firmware.bin ${ORIGIN}/api/upload`;
document.getElementById('logHint').textContent =
  `# Push remote debug log:\ncurl -X POST -H "Content-Type: text/plain" -d "boot ok, rssi=-52" ${ORIGIN}/api/log/esp32-01`;

let rawLogLines = [];
let timer = null;

function toast(msg, isErr) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.background = isErr ? '#ef4444' : '#22c55e';
  el.style.color = isErr ? '#fff' : '#052e16';
  el.style.display = 'block';
  clearTimeout(el._t);
  el._t = setTimeout(() => el.style.display = 'none', 2400);
}

async function copyText(txt) {
  try {
    await navigator.clipboard.writeText(txt);
    toast('Copied: ' + txt);
  } catch {
    prompt('Copy manually:', txt);
  }
}

function fmtSize(n) {
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
  return (n / 1024 / 1024).toFixed(2) + ' MB';
}

function authHeaders(extra = {}) {
  const el = document.getElementById('adminToken');
  const tok = el ? el.value.trim() : '';
  return tok ? Object.assign({'Authorization': 'Bearer ' + tok}, extra) : extra;
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

async function loadProjects() {
  const res = await fetch('/api/projects');
  const data = await res.json();
  const list = data.projects || [];
  document.getElementById('projCount').textContent = list.length;
  const box = document.getElementById('projectsList');
  if (!list.length) {
    box.innerHTML = '<div class="muted">No firmware projects yet. Upload your first .bin using the form or curl.</div>';
    return;
  }
  box.innerHTML = list.map(p => {
    const l = p.latest || {};
    const rows = (p.versions || []).map(v => `
      <tr>
        <td class="mono">${esc(v.version)} ${v.version === l.version ? '<span class="badge ok">latest</span>' : ''}</td>
        <td class="mono">${fmtSize(v.size || 0)}</td>
        <td class="mono" title="${esc(v.sha256)}">${esc((v.sha256 || '').slice(0, 12))}...</td>
        <td>${esc(v.notes || '-')}</td>
        <td class="muted">${esc((v.updated_at || '').replace('T', ' '))}</td>
        <td class="row">
          <a href="${esc(v.url)}" style="color:#38bdf8;text-decoration:none">Download</a>
          ${v.version !== l.version ? `<button class="warn sm" onclick="rollback('${esc(p.project)}','${esc(v.version)}')">Rollback</button>` : ''}
          <button class="danger sm" onclick="delVer('${esc(p.project)}','${esc(v.version)}')">Del</button>
        </td>
      </tr>`).join('');
    return `
      <div class="proj">
        <div class="row" style="justify-content:space-between">
          <div><strong>${esc(p.project)}</strong> <span class="badge ok">v${esc(l.version || '-')}</span> <span class="muted">${fmtSize(l.size || 0)}</span></div>
          <div class="row">
            <button class="sec sm" onclick="copyText('${esc(l.latest_json_url || '')}')">Copy latest.json</button>
            <button class="sec sm" onclick="copyText('${esc(l.latest_bin_url || '')}')">Copy latest.bin</button>
          </div>
        </div>
        <div class="muted mono" style="margin-top:4px">SHA256: ${esc(l.sha256 || '-')}</div>
        <table>
          <thead><tr><th>Version</th><th>Size</th><th>SHA256</th><th>Notes</th><th>Updated</th><th>Actions</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>`;
  }).join('');
}

async function rollback(project, version) {
  if (!confirm(`Roll back ${project} latest to ${version}?`)) return;
  const r = await fetch(`/api/projects/${encodeURIComponent(project)}/rollback`, {
    method: 'POST',
    headers: authHeaders({'Content-Type': 'application/json'}),
    body: JSON.stringify({version}),
  });
  if (r.ok) { toast(`Rolled back ${project} -> ${version}`); loadProjects(); }
  else toast('Rollback failed', true);
}

async function delVer(project, version) {
  if (!confirm(`Delete ${project} version ${version}?`)) return;
  const r = await fetch(`/api/projects/${encodeURIComponent(project)}/${encodeURIComponent(version)}`, {method: 'DELETE', headers: authHeaders()});
  if (r.ok) { toast(`Deleted ${project} ${version}`); loadProjects(); }
  else toast('Delete failed', true);
}

async function loadDevices() {
  const sel = document.getElementById('deviceSelect');
  const prev = sel.value;
  const r = await fetch('/api/devices');
  const d = await r.json();
  const devs = d.devices || [];
  if (!devs.length) {
    sel.innerHTML = '<option value="">(no devices)</option>';
    rawLogLines = [];
    renderLogs();
    return;
  }
  sel.innerHTML = devs.map(x => `<option value="${esc(x.device)}">${esc(x.device)} (${fmtSize(x.size)})</option>`).join('');
  if (prev && devs.some(x => x.device === prev)) sel.value = prev;
  await loadLogs();
}

async function loadLogs() {
  const dev = document.getElementById('deviceSelect').value;
  if (!dev) return;
  const r = await fetch(`/api/logs/${encodeURIComponent(dev)}?limit=200`);
  const d = await r.json();
  rawLogLines = d.lines || [];
  renderLogs();
}

function renderLogs() {
  const box = document.getElementById('logBox');
  const q = document.getElementById('logFilter').value.trim().toLowerCase();
  const lines = q ? rawLogLines.filter(l => l.toLowerCase().includes(q)) : rawLogLines;
  box.textContent = lines.length ? lines.join('\n') : '(no matching logs for this device)';
  box.scrollTop = box.scrollHeight;
}

async function clearLogs() {
  const dev = document.getElementById('deviceSelect').value;
  if (!dev || !confirm(`Clear all logs for device ${dev}?`)) return;
  const r = await fetch(`/api/logs/${encodeURIComponent(dev)}`, {method: 'DELETE', headers: authHeaders()});
  if (r.ok) { toast('Logs cleared'); loadDevices(); }
}

function toggleAuto() {
  clearInterval(timer);
  if (document.getElementById('autoRefresh').checked) {
    timer = setInterval(loadLogs, 3000);
  }
}

document.getElementById('uploadForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const btn = document.getElementById('uploadBtn');
  const st = document.getElementById('uploadStatus');
  btn.disabled = true; st.textContent = 'Uploading...';
  try {
    const fd = new FormData(e.target);
    const r = await fetch('/api/upload', {method: 'POST', headers: authHeaders(), body: fd});
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || 'Upload failed');
    toast(`Uploaded: ${d.project} v${d.version}`);
    st.textContent = `SHA256: ${d.sha256.slice(0, 16)}...`;
    e.target.reset();
    loadProjects();
  } catch (err) {
    toast(err.message, true);
    st.textContent = err.message;
  } finally {
    btn.disabled = false;
  }
});

async function refreshAll() {
  await Promise.all([loadProjects(), loadDevices()]);
}
refreshAll();
</script>
</body>
</html>
"""


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.request.settimeout(SOCKET_TIMEOUT_SEC)

    def _verify_admin(self) -> bool:
        try:
            if ALLOWED_HOSTS:
                raw_host = (self.headers.get("Host") or "").strip()
                host_only = (urllib.parse.urlsplit(f"//{raw_host}").hostname or "").strip().lower()
                if not host_only or host_only not in ALLOWED_HOSTS:
                    self._send_json({"error": "disallowed Host header"}, 403)
                    return False
            origin = (self.headers.get("Origin") or "").strip().lower().rstrip("/")
            if origin:
                o_parsed = urllib.parse.urlsplit(origin)
                o_host = (o_parsed.hostname or "").strip().lower()
                o_scheme = (o_parsed.scheme or "").strip().lower()
                o_port = o_parsed.port or (443 if o_scheme == "https" else 80 if o_scheme == "http" else None)

                raw_req_host = (self.headers.get("Host") or "").strip()
                r_parsed = urllib.parse.urlsplit(f"//{raw_req_host}")
                req_host = (r_parsed.hostname or "").strip().lower()
                if TRUST_PROXY_HEADERS:
                    req_scheme = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip().lower()
                else:
                    req_scheme = "http"
                req_port = r_parsed.port or (443 if req_scheme == "https" else 80)

                pub_origin = PUBLIC_BASE_URL.lower().rstrip("/")
                same_origin = bool(o_host and o_host == req_host and o_scheme == req_scheme and o_port == req_port)
                if origin not in ALLOWED_ORIGINS and origin != pub_origin and not same_origin:
                    self._send_json({"error": "disallowed Origin"}, 403)
                    return False
        except ValueError:
            self._send_json({"error": "invalid Host or Origin header"}, 403)
            return False
        if OTA_ADMIN_TOKEN:
            auth = self.headers.get("Authorization") or ""
            tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            if not tok or not hmac.compare_digest(tok, OTA_ADMIN_TOKEN):
                raw = (json.dumps({"error": "unauthorized"}, ensure_ascii=False) + "\n").encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("WWW-Authenticate", "Bearer")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(raw)
                return False
        return True

    def log_message(self, fmt, *args):
        print(f"[{now_log_ts()}] {self.client_address[0]} {fmt % args}", flush=True)

    def _base_url(self) -> str:
        if PUBLIC_BASE_URL:
            return PUBLIC_BASE_URL
        host = (self.headers.get("Host") or DEFAULT_HOST).strip()
        if TRUST_PROXY_HEADERS:
            proto = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip()
        else:
            proto = "http"
        return f"{proto}://{host}"

    def _send_json(self, obj: dict, status: int = 200) -> None:
        raw = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def _send_text(self, text: str, status: int = 200, ctype: str = "text/plain; charset=utf-8") -> None:
        raw = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def _send_file(self, path: str, meta: dict | None = None, head_only: bool = False) -> None:
        if not os.path.isfile(path):
            self._send_json({"error": "firmware not found"}, 404)
            return
        size = os.path.getsize(path)
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename="{os.path.basename(path)}"')
        self.send_header("Cache-Control", "no-cache")
        if meta:
            if meta.get("sha256"):
                self.send_header("ETag", f'"{meta["sha256"]}"')
                self.send_header("X-Firmware-SHA256", str(meta["sha256"]))
            if meta.get("version"):
                self.send_header("X-Firmware-Version", str(meta["version"]))
        self.end_headers()
        if head_only:
            return
        with open(path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _read_body(self, max_bytes: int) -> bytes:
        cl = self.headers.get("Content-Length")
        if cl is None:
            self.close_connection = True
            raise ValueError("Missing Content-Length")
        try:
            length = int(cl)
        except ValueError as exc:
            self.close_connection = True
            raise ValueError("Invalid Content-Length") from exc
        if length < 0 or length > max_bytes:
            self.close_connection = True
            raise ValueError(f"Body too large ({length} > {max_bytes})")
        return self.rfile.read(length)

    def do_HEAD(self):
        self._handle_get(head_only=True)

    def do_GET(self):
        self._handle_get(head_only=False)

    def _handle_get(self, head_only: bool):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/health":
            self._send_json({"status": "ok", "time": now_iso()})
            return

        if path == "/" or path == "/index.html":
            raw = INDEX_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not head_only:
                self.wfile.write(raw)
            return

        if path == "/api/projects":
            self._send_json({"projects": list_projects_data(self._base_url())})
            return

        if path == "/api/devices":
            self._send_json({"devices": list_devices_data()})
            return

        m = re.match(r"^/api/logs/([^/]+)$", path)
        if m:
            dev = urllib.parse.unquote(m.group(1))
            if not valid_name(dev):
                self._send_json({"error": "invalid device name"}, 400)
                return
            try:
                limit = int((qs.get("limit") or ["100"])[0])
            except ValueError:
                limit = 100
            lines = read_device_logs(dev, limit)
            fmt = (qs.get("format") or ["json"])[0].lower()
            if fmt == "text":
                self._send_text("\n".join(lines) + ("\n" if lines else ""))
            else:
                self._send_json({"device": dev, "count": len(lines), "lines": lines})
            return

        m = re.match(r"^/ota/([^/]+)/latest\.json$", path)
        if m:
            proj = urllib.parse.unquote(m.group(1))
            if not valid_name(proj):
                self._send_json({"error": "invalid project"}, 400)
                return
            meta = read_json(os.path.join(OTA_DIR, proj, "latest.json"))
            if not meta:
                self._send_json({"error": "project not found"}, 404)
                return
            out = {
                "project": meta["project"],
                "version": meta["version"],
                "url": f"{self._base_url()}/ota/{proj}/{meta['version']}/firmware.bin",
                "sha256": meta["sha256"],
                "size": meta["size"],
                "updated_at": meta["updated_at"],
                "notes": meta.get("notes", ""),
            }
            self._send_json(out)
            return

        m = re.match(r"^/ota/([^/]+)/latest\.bin$", path)
        if m:
            proj = urllib.parse.unquote(m.group(1))
            if not valid_name(proj):
                self._send_json({"error": "invalid project"}, 400)
                return
            pdir = os.path.join(OTA_DIR, proj)
            meta = read_json(os.path.join(pdir, "latest.json"))
            self._send_file(os.path.join(pdir, "latest.bin"), meta=meta, head_only=head_only)
            return

        m = re.match(r"^/ota/([^/]+)/([^/]+)/firmware\.bin$", path)
        if m:
            proj = urllib.parse.unquote(m.group(1))
            ver = urllib.parse.unquote(m.group(2))
            if not valid_name(proj) or not valid_name(ver):
                self._send_json({"error": "invalid project or version"}, 400)
                return
            vdir = os.path.join(OTA_DIR, proj, ver)
            meta = read_json(os.path.join(vdir, "meta.json"))
            self._send_file(os.path.join(vdir, "firmware.bin"), meta=meta, head_only=head_only)
            return

        self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/api/upload":
            if not self._verify_admin():
                return
            try:
                body = self._read_body(MAX_UPLOAD_BYTES)
                ctype = self.headers.get("Content-Type", "")
                fields, files = parse_multipart(ctype, body)
                proj = fields.get("project", "")
                ver = fields.get("version", "")
                notes = fields.get("notes", "")
                if not valid_name(proj) or not valid_name(ver):
                    self._send_json({"error": "invalid project or version (use A-Za-z0-9._-)"}, 400)
                    return
                if "file" not in files:
                    self._send_json({"error": "missing multipart file field 'file'"}, 400)
                    return
                _, fw_bytes = files["file"]
                if not fw_bytes:
                    self._send_json({"error": "empty firmware file"}, 400)
                    return
                sha256 = hashlib.sha256(fw_bytes).hexdigest()
                size = len(fw_bytes)
                updated_at = now_iso()
                meta = {
                    "project": proj,
                    "version": ver,
                    "sha256": sha256,
                    "size": size,
                    "updated_at": updated_at,
                    "notes": notes,
                }
                ensure_dirs()
                with _ota_lock:
                    pdir = os.path.join(OTA_DIR, proj)
                    vdir = os.path.join(pdir, ver)
                    os.makedirs(vdir, exist_ok=True)
                    atomic_write_bytes(os.path.join(vdir, "firmware.bin"), fw_bytes)
                    atomic_write_json(os.path.join(vdir, "meta.json"), meta)
                    atomic_write_bytes(os.path.join(pdir, "latest.bin"), fw_bytes)
                    atomic_write_json(os.path.join(pdir, "latest.json"), meta)
                base = self._base_url()
                resp = dict(meta)
                resp["url"] = f"{base}/ota/{proj}/{ver}/firmware.bin"
                resp["latest_bin_url"] = f"{base}/ota/{proj}/latest.bin"
                resp["latest_json_url"] = f"{base}/ota/{proj}/latest.json"
                notify_bark_async(
                    f"ESP32 OTA: {proj} {ver}",
                    f"Size {size} B | {notes or 'New firmware published'}",
                )
                sc_title = f"ESP32 OTA: {proj} v{ver}"
                sc_desp = (
                    f"- **Project**: `{proj}`\n"
                    f"- **Version**: `{ver}`\n"
                    f"- **Size**: {size} B\n"
                    f"- **SHA256**: `{sha256[:16]}...`\n"
                    f"- **Notes**: {notes or 'none'}\n"
                    f"- **OTA JSON**: {resp['latest_json_url']}\n"
                    f"- **Firmware URL**: {resp['url']}\n"
                )
                notify_serverchan_async(sc_title, sc_desp)
                self._send_json(resp, 200)
            except Exception as e:
                self._send_json({"error": str(e)}, 400)
            return

        m = re.match(r"^/api/projects/([^/]+)/rollback$", path)
        if m:
            if not self._verify_admin():
                return
            proj = urllib.parse.unquote(m.group(1))
            if not valid_name(proj):
                self._send_json({"error": "invalid project"}, 400)
                return
            try:
                payload = json.loads(self._read_body(16384).decode("utf-8"))
                ver = str(payload.get("version", ""))
                if not valid_name(ver):
                    self._send_json({"error": "invalid version"}, 400)
                    return
                with _ota_lock:
                    pdir = os.path.join(OTA_DIR, proj)
                    vdir = os.path.join(pdir, ver)
                    meta = read_json(os.path.join(vdir, "meta.json"))
                    fw_path = os.path.join(vdir, "firmware.bin")
                    if not meta or not os.path.isfile(fw_path):
                        self._send_json({"error": "version not found"}, 404)
                        return
                    with open(fw_path, "rb") as f:
                        fw_bytes = f.read()
                    atomic_write_bytes(os.path.join(pdir, "latest.bin"), fw_bytes)
                    atomic_write_json(os.path.join(pdir, "latest.json"), meta)
                self._send_json({"ok": True, "project": proj, "version": ver})
            except Exception as e:
                self._send_json({"error": str(e)}, 400)
            return

        m = re.match(r"^/api/log/([^/]+)$", path)
        if m:
            dev = urllib.parse.unquote(m.group(1))
            if not valid_name(dev):
                self._send_json({"error": "invalid device name"}, 400)
                return
            try:
                body = self._read_body(MAX_LOG_REQ_BYTES)
                n = append_device_log(dev, body, self.headers.get("Content-Type", ""))
                self._send_json({"ok": True, "device": dev, "accepted": n})
            except Exception as e:
                self._send_json({"error": str(e)}, 400)
            return

        self._send_json({"error": "not found"}, 404)

    def do_DELETE(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        m = re.match(r"^/api/logs/([^/]+)$", path)
        if m:
            if not self._verify_admin():
                return
            dev = urllib.parse.unquote(m.group(1))
            if not valid_name(dev):
                self._send_json({"error": "invalid device name"}, 400)
                return
            lk = get_log_lock(dev, create=False)
            if lk is not None:
                with lk:
                    for suf in ("", *(f".{i}" for i in range(1, LOG_BACKUPS + 1))):
                        p = os.path.join(LOG_DIR, f"{dev}.log{suf}")
                        if os.path.exists(p):
                            os.remove(p)
                drop_log_lock(dev)
            else:
                for suf in ("", *(f".{i}" for i in range(1, LOG_BACKUPS + 1))):
                    p = os.path.join(LOG_DIR, f"{dev}.log{suf}")
                    if os.path.exists(p):
                        os.remove(p)
            self._send_json({"ok": True, "device": dev})
            return

        m = re.match(r"^/api/projects/([^/]+)/([^/]+)$", path)
        if m:
            if not self._verify_admin():
                return
            proj = urllib.parse.unquote(m.group(1))
            ver = urllib.parse.unquote(m.group(2))
            if not valid_name(proj) or not valid_name(ver):
                self._send_json({"error": "invalid project or version"}, 400)
                return
            with _ota_lock:
                pdir = os.path.join(OTA_DIR, proj)
                vdir = os.path.join(pdir, ver)
                if not os.path.isdir(vdir):
                    self._send_json({"error": "version not found"}, 404)
                    return
                shutil.rmtree(vdir)
                # Refresh latest if the deleted version was latest (or latest is missing/stale)
                rem: list[tuple[str, int, str, dict]] = []
                for item in os.listdir(pdir):
                    d = os.path.join(pdir, item)
                    if os.path.isdir(d) and valid_name(item):
                        meta_path = os.path.join(d, "meta.json")
                        fw_path = os.path.join(d, "firmware.bin")
                        mt = read_json(meta_path)
                        if mt and os.path.isfile(fw_path):
                            try:
                                mtime_ns = os.stat(meta_path).st_mtime_ns
                            except OSError:
                                mtime_ns = 0
                            rem.append((mt.get("updated_at", ""), mtime_ns, item, mt))
                if not rem:
                    shutil.rmtree(pdir, ignore_errors=True)
                else:
                    cur = read_json(os.path.join(pdir, "latest.json"))
                    cur_ver = str(cur.get("version", "")) if cur else ""
                    cur_fw = os.path.join(pdir, cur_ver, "firmware.bin") if valid_name(cur_ver) else ""
                    if (
                        not cur
                        or cur_ver == ver
                        or not cur_fw
                        or not os.path.isfile(cur_fw)
                        or not os.path.isfile(os.path.join(pdir, "latest.bin"))
                    ):
                        rem.sort(key=lambda r: (r[0], r[1], r[2]), reverse=True)
                        _, _, new_ver, new_meta = rem[0]
                        with open(os.path.join(pdir, new_ver, "firmware.bin"), "rb") as f:
                            atomic_write_bytes(os.path.join(pdir, "latest.bin"), f.read())
                        atomic_write_json(os.path.join(pdir, "latest.json"), new_meta)
            self._send_json({"ok": True, "project": proj, "deleted": ver})
            return

        self._send_json({"error": "not found"}, 404)


def main():
    ensure_dirs()
    server = ReusableThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(
        f"[{now_log_ts()}] ESP32 OTA & Log Server listening on 0.0.0.0:{PORT} (data={DATA_DIR})",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
