"""Multi-host service dashboard with power accounting.

Runs on the desktop; monitors local + remote hosts (over SSH).
Power model per host:
  cpu_j  : RAPL package energy delta (exact counter)
  gpu_j  : amdgpu power1_average integrated over the sample interval
  rest_j : configured fixed estimate for board/RAM/drives/fans (extra_w)
  wall_j : (cpu_j + gpu_j + rest_j) / psu_efficiency
Battery-only periods are not counted as wall consumption.
"""

from __future__ import annotations

import csv
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psutil
import requests
import yaml
from flask import Flask, jsonify, render_template, request, send_from_directory

try:
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
except Exception:
    pass

BASE = Path(__file__).resolve().parent
CONFIG = yaml.safe_load((BASE / "services.yaml").read_text(encoding="utf-8")) or {}
SERVICES = CONFIG.get("services", [])
HOSTS = CONFIG.get("hosts") or [
    {"id": "local", "name": socket.gethostname(), "local": True}
]
HOST_BY_ID = {h["id"]: h for h in HOSTS}
POWER_CFG = CONFIG.get("power", {})
PRICE = float(POWER_CFG.get("price_per_kwh", 0.12))
DEFAULT_EXTRA_W = float(POWER_CFG.get("extra_w", 35))
DEFAULT_EFFICIENCY = float(POWER_CFG.get("psu_efficiency", 0.90))
ENERGY_INTERVAL = int(POWER_CFG.get("sample_seconds", 30))
DATA_DIR = BASE / "data"
DATA_DIR.mkdir(exist_ok=True)
PROBE_SRC = (BASE / "probe.py").read_text(encoding="utf-8")
ACTION_TOKEN = secrets.token_urlsafe(32)

app = Flask(__name__)

_state_lock = threading.Lock()
_state: dict[str, dict] = {}      # host_id -> last probe result (+ derived watts)
_prev_energy: dict[str, dict] = {}  # host_id -> {"rapl": uj, "ts": epoch}


@app.after_request
def prevent_stale_controls(response):
    if request.endpoint in {"index", "api_status"}:
        response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------- utilities


def run(cmd: list[str], timeout: int = 5, host: dict | None = None,
        stdin: str | None = None) -> tuple[int, str, str]:
    if host and not host.get("local"):
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
               host["ssh"], " ".join(cmd)]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False,
            input=stdin,
        )
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except Exception as error:  # noqa: BLE001 - dashboard must not crash
        return 1, "", f"{type(error).__name__}: {error}"


def human_duration(seconds: float | int | None) -> str | None:
    if seconds is None:
        return None
    seconds = int(max(0, seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def human_ns(ns: int | None) -> str | None:
    if ns is None or ns <= 0:
        return None
    return human_duration(ns / 1_000_000_000)


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    cleaned = value.replace("Z", "+00:00")
    match = re.match(r"(.*\.\d{6})\d*(.*)", cleaned)
    if match:
        cleaned = match.group(1) + match.group(2)
    try:
        return datetime.fromisoformat(cleaned)
    except ValueError:
        return None


# ------------------------------------------------------------- host probing


def host_setting(host: dict, key: str, default=None):
    return host.get(key, POWER_CFG.get(key, default))


def probe_host(host: dict) -> dict | None:
    """Run probe.py locally or over SSH and derive instantaneous watts."""
    disk = host.get("disk_path", "/")
    if host.get("local"):
        code, out, err = run(
            [sys.executable, str(BASE / "probe.py")], timeout=20,
            stdin=None,
        )
        if code != 0:
            # fall back to PATH python with env
            env = dict(os.environ, PROBE_DISK=disk)
            try:
                proc = subprocess.run([sys.executable, str(BASE / "probe.py")],
                                      capture_output=True, text=True,
                                      timeout=20, env=env)
                code, out, err = proc.returncode, proc.stdout, proc.stderr
            except Exception as error:  # noqa: BLE001
                code, out, err = 1, "", str(error)
    else:
        code, out, err = run(
            ["PROBE_DISK=" + disk, "python3", "-"], timeout=30,
            host=host, stdin=PROBE_SRC,
        )
    if code != 0 or not out.startswith("{"):
        return {"host_id": host["id"], "online": False, "error": (err or "no output")[:200]}

    data = json.loads(out)
    data["host_id"] = host["id"]
    data["online"] = True

    now = time.time()
    extra_w = float(host_setting(host, "extra_w", DEFAULT_EXTRA_W))
    eff = float(host_setting(host, "psu_efficiency", DEFAULT_EFFICIENCY))

    with _state_lock:
        prev = _prev_energy.get(host["id"])
    cpu_w = None
    cpu_j = None
    rapl = data.get("rapl_uj")
    if rapl is not None and prev and prev.get("rapl") is not None:
        dt = max(1e-3, now - prev["ts"])
        delta = rapl - prev["rapl"]
        if delta < 0:  # counter wrapped
            delta += 262143328850
        cpu_w = round(delta / 1e6 / dt, 1)
        cpu_j = delta / 1e6
    with _state_lock:
        _prev_energy[host["id"]] = {"rapl": rapl, "ts": now}

    t = data.get("temps") or {}
    gpu_w = t.get("gpu_w")
    batt = data.get("battery") or {}
    on_ac = bool(batt.get("ac", True))

    wall_w = None
    if cpu_w is not None and on_ac:
        wall_w = round(((cpu_w or 0) + (gpu_w or 0) + extra_w) / eff, 1)

    data["power"] = {
        "cpu_w": cpu_w,
        "gpu_w": gpu_w,
        "extra_w": extra_w,
        "wall_w": wall_w,
        "on_ac": on_ac,
        "battery": batt,
        "efficiency": eff,
    }
    data["cpu_j"] = cpu_j
    return data


def refresh_host(host: dict, record: bool = False) -> dict:
    data = probe_host(host)
    with _state_lock:
        _state[host["id"]] = data
    if record and data.get("online"):
        record_energy(host, data)
    return data


def energy_path(host_id: str) -> Path:
    return DATA_DIR / f"energy-{host_id}.csv"


def record_energy(host: dict, data: dict):
    path = energy_path(host["id"])
    new = not path.exists()
    t = data.get("temps") or {}
    pwr = data.get("power") or {}
    batt = pwr.get("battery") or {}
    with path.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["ts", "cpu_w", "gpu_w", "wall_w", "on_ac",
                        "cpu_c", "gpu_junction_c", "batt_pct"])
        w.writerow([data.get("ts"), pwr.get("cpu_w"), pwr.get("gpu_w"),
                    pwr.get("wall_w"), int(pwr.get("on_ac", True)),
                    t.get("cpu"), t.get("gpu_junction"), batt.get("pct")])


def energy_loop():
    while True:
        for host in HOSTS:
            try:
                refresh_host(host, record=True)
            except Exception:  # noqa: BLE001 - never kill the thread
                pass
        time.sleep(ENERGY_INTERVAL)


# ---------------------------------------------------------------- services


def systemd_info(unit: str, user_unit: bool, host: dict | None = None) -> dict:
    cmd = ["systemctl"]
    if user_unit:
        cmd.append("--user")
    cmd += [
        "show",
        unit,
        "--property=ActiveState,SubState,MainPID,MemoryCurrent,CPUUsageNSec,"
        "ActiveEnterTimestamp,ActiveEnterTimestampMonotonic,Unit",
    ]
    code, out, err = run(cmd, host=host)
    props = {}
    for line in out.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            props[key] = value

    if code != 0 and not props:
        return {
            "status": "unknown",
            "substate": None,
            "pid": None,
            "memory_mb": None,
            "cpu_time": None,
            "uptime_seconds": None,
            "error": err[:200],
        }

    memory = props.get("MemoryCurrent", "")
    memory_mb = None
    if memory.isdigit() and int(memory) > 0:
        memory_mb = round(int(memory) / 1024 / 1024, 1)

    cpu_ns = props.get("CPUUsageNSec", "")
    cpu_time = human_ns(int(cpu_ns)) if cpu_ns.isdigit() else None

    uptime_seconds = None
    stamp = props.get("ActiveEnterTimestampMonotonic", "")
    if stamp.isdigit() and int(stamp) > 0:
        try:
            with open("/proc/uptime") as f:
                system_uptime = float(f.read().split()[0])
            uptime_seconds = max(0, system_uptime - int(stamp) / 1_000_000)
        except OSError:
            pass

    pid = props.get("MainPID", "")
    return {
        "status": props.get("ActiveState") or "unknown",
        "substate": props.get("SubState"),
        "pid": int(pid) if pid.isdigit() and int(pid) > 0 else None,
        "memory_mb": memory_mb,
        "cpu_time": cpu_time,
        "uptime_seconds": uptime_seconds,
        "uptime": human_duration(uptime_seconds),
        "error": None,
    }


def docker_info(container: str, host: dict | None = None) -> dict:
    code, out, err = run(
        ["docker", "inspect", "--format",
         "{{.State.Status}} {{.State.StartedAt}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
         container],
        host=host,
    )
    if code != 0 or not out:
        return {"status": "unknown", "substate": None, "pid": None,
                "memory_mb": None, "cpu_time": None, "uptime_seconds": None,
                "error": err[:200] or "container not found"}
    parts = out.split()
    status = parts[0] if parts else "unknown"
    started = parse_iso(parts[1]) if len(parts) > 1 else None
    uptime_seconds = None
    if started:
        uptime_seconds = (datetime.now(timezone.utc) - started).total_seconds()
    return {
        "status": status,
        "substate": parts[2] if len(parts) > 2 and parts[2] != "none" else None,
        "pid": None,
        "memory_mb": None,
        "cpu_time": None,
        "uptime_seconds": uptime_seconds,
        "uptime": human_duration(uptime_seconds),
        "error": None,
    }


def health_check(url: str | None, host: dict | None = None) -> dict | None:
    if not url:
        return None
    started = time.time()
    # localhost URLs must be checked on the machine the service runs on
    if host and not host.get("local") and ("127.0.0.1" in url or "localhost" in url):
        code, out, err = run(
            ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "4", url],
            timeout=15, host=host,
        )
        try:
            status = int(out.strip()[-3:])
        except ValueError:
            status = None
        return {
            "ok": bool(status and status < 500),
            "code": status,
            "ms": int((time.time() - started) * 1000),
            "error": None if status else (err or "no response")[:80],
        }
    try:
        response = requests.get(url, timeout=4, verify=False)
        return {
            "ok": response.status_code < 500,
            "code": response.status_code,
            "ms": int((time.time() - started) * 1000),
        }
    except Exception as error:  # noqa: BLE001
        return {
            "ok": False,
            "code": None,
            "ms": int((time.time() - started) * 1000),
            "error": type(error).__name__,
        }


def service_host(service: dict) -> dict | None:
    host_id = service.get("host") or CONFIG.get("services_host")
    if not host_id:
        return None
    return HOST_BY_ID.get(host_id)


def service_status(service: dict) -> dict:
    host = service_host(service)
    kind = service.get("type", "systemd")
    if kind == "systemd":
        info = systemd_info(service.get("unit", ""), bool(service.get("user_unit")), host)
    elif kind == "docker":
        info = docker_info(service.get("container", ""), host)
    else:
        info = {"status": "unknown", "substate": None, "pid": None,
                "memory_mb": None, "cpu_time": None, "uptime_seconds": None,
                "uptime": None, "error": "unsupported type"}
    info.update({
        "id": service.get("id"),
        "name": service.get("name"),
        "description": service.get("description", ""),
        "type": kind,
        "port": service.get("port"),
        "url": service.get("url"),
        "toggle": bool(service.get("toggle", True)),
        "host_id": host["id"] if host else None,
        "host_name": (host.get("name") if host else "—"),
        "host_patch": ((host.get("patch") or host.get("subtitle") or host["id"]) if host else "—"),
        "local_url": service.get("local_url") or service.get("url"),
        "tailnet_url": service.get("tailnet_url"),
    })
    info["health"] = health_check(service.get("health"), host)
    return info


_svc_cache: dict[str, tuple[float, dict]] = {}
SVC_TTL = float(CONFIG.get("service_cache_seconds", 12))


_svc_refreshing: set[str] = set()


def _refresh_service(service: dict):
    sid = service.get("id") or service.get("unit") or service.get("container")
    try:
        data = service_status(service)
        _svc_cache[sid] = (time.time(), data)
    finally:
        _svc_refreshing.discard(sid)


def service_status_cached(service: dict) -> dict:
    """Stale-while-revalidate: always answer instantly, refresh in background."""
    sid = service.get("id") or service.get("unit") or service.get("container")
    now = time.time()
    hit = _svc_cache.get(sid)
    if hit is None:
        # first ever call: must wait once
        data = service_status(service)
        _svc_cache[sid] = (now, data)
        return data
    if now - hit[0] >= SVC_TTL and sid not in _svc_refreshing:
        _svc_refreshing.add(sid)
        threading.Thread(target=_refresh_service, args=(service,), daemon=True).start()
    return hit[1]


def service_units(service: dict) -> list[str]:
    if service.get("type") != "systemd":
        return []
    return [service.get("unit")] + list(service.get("companions", []))


def set_service_state(service: dict, action: str) -> tuple[bool, str]:
    if action not in {"start", "stop"}:
        return False, "Unknown action"
    if not service.get("toggle", True):
        return False, "Toggle disabled for this service"
    host = service_host(service)
    if service.get("type") == "systemd":
        failures = []
        for unit in service_units(service):
            if not unit:
                continue
            cmd = ["systemctl"]
            if service.get("user_unit"):
                cmd.append("--user")
            cmd.append(action)
            cmd.append(unit)
            code, out, err = run(cmd, timeout=20, host=host)
            if code != 0:
                failures.append(f"{unit}: {(err or out)[:120]}")
        if failures:
            return False, "; ".join(failures)
        return True, f"{action} ok"
    if service.get("type") == "docker":
        code, out, err = run(["docker", action, service.get("container", "")],
                             timeout=25, host=host)
        if code != 0:
            return False, (err or out)[:160]
        return True, f"{action} ok"
    return False, "Unsupported service type"


def find_service(service_id: str) -> dict | None:
    for service in SERVICES:
        if service.get("id") == service_id:
            return service
    return None


# ------------------------------------------------------------------- views


def status_class(status: str | None) -> str:
    value = str(status or "").lower()
    if value in {"active", "running"}:
        return "good"
    if value in {"inactive", "failed", "dead", "exited"}:
        return "bad"
    if value in {"activating", "deactivating", "reloading"}:
        return "warn"
    return "muted"


def health_view(health: dict | None) -> tuple[str, str]:
    if not health:
        return "not checked", "muted"
    if health.get("ok"):
        auth = health.get("code") in (401, 403)
        return (f"{health['code']} · auth required" if auth else
                f"{health['code']} · {health['ms']} ms",
                "warn" if auth else "good")
    code = f"{health['code']} · " if health.get("code") else ""
    return f"{code}down", "bad"


def service_view(service: dict, cached: bool = False) -> dict:
    status = service_status_cached(service) if cached else service_status(service)
    text, cls = health_view(status.get("health"))
    return {**status, "status_class": status_class(status.get("status")),
            "health_text": text, "health_class": cls,
            "memory_text": (f"{status['memory_mb']} MB" if status.get("memory_mb") is not None else "—"),
            "cpu_text": status.get("cpu_time") or "—",
            "pid_text": status.get("pid") or "—",
            "port_text": status.get("port") or "—"}


def host_view(data: dict, host: dict) -> dict:
    t = data.get("temps") or {}
    p = data.get("power") or {}
    b = p.get("battery") or {}
    temps = []
    if t.get("cpu") is not None:
        temps.append(f"cpu {t['cpu']:.0f}°C")
    if t.get("gpu_edge") is not None:
        temps.append(f"gpu {t['gpu_edge']:.0f}°C edge / {t.get('gpu_junction', 0):.0f}°C junc")
    if t.get("igpu") is not None:
        temps.append(f"igpu {t['igpu']:.0f}°C")
    if t.get("nvme") is not None:
        temps.append(f"nvme {t['nvme']:.0f}°C")
    pwr = []
    if p.get("cpu_w") is not None:
        pwr.append(f"cpu {p['cpu_w']:.1f} W")
    if p.get("gpu_w") is not None:
        pwr.append(f"gpu {p['gpu_w']:.1f} W")
    if b.get("pct") is not None:
        pwr.append(f"battery {b['pct']}% ({b.get('status', '?')})")
    if p.get("wall_w") is not None:
        pwr.append(f"≈ {p['wall_w']:.0f} W wall")
    return {
        "id": host["id"],
        "name": host.get("name", host["id"]),
        "subtitle": host.get("subtitle", ""),
        "patch": host.get("patch") or host.get("subtitle") or host["id"],
        "online": bool(data.get("online")),
        "hostname": data.get("hostname", "—"),
        "cpu_percent": data.get("cpu_percent"),
        "cpu_count": data.get("cpu_count"),
        "mem_percent": (data.get("mem") or {}).get("percent"),
        "mem_used": (data.get("mem") or {}).get("used_gb"),
        "mem_total": (data.get("mem") or {}).get("total_gb"),
        "disk_percent": (data.get("disk") or {}).get("percent"),
        "disk_used": (data.get("disk") or {}).get("used_gb"),
        "disk_total": (data.get("disk") or {}).get("total_gb"),
        "load": data.get("load") or [],
        "uptime_seconds": data.get("uptime_seconds"),
        "process_count": data.get("process_count"),
        "uptime_text": human_duration(data.get("uptime_seconds")) or "—",
        "load_text": str((data.get("load") or ["—"])[0]),
        "load_detail": "5m %s · 15m %s" % (
            (data.get("load") or ["—", "—", "—"])[1],
            (data.get("load") or ["—", "—", "—"])[2]),
        "temps_text": "\n".join(temps) or "no sensors",
        "power_text": "\n".join(pwr) or "no power data",
        "top": data.get("top") or [],
        "error": data.get("error"),
        "time": data.get("ts", ""),
    }


def spark_svg(days: dict, height: int = 96, width: int = 640) -> str:
    """Inline SVG energy chart: bars for short ranges, area for long. Renders without JS."""
    keys = sorted(days)
    padL = padR = 4
    padT, padB = 8, 2
    plotW = width - padL - padR
    plotH = height - padT - padB
    baseY = height - padB
    base = (f'<line x1="{padL}" y1="{baseY}" x2="{width - padR}" y2="{baseY}" '
            f'stroke="rgba(255,255,255,0.08)"/>')
    if not keys:
        return (f'<svg viewBox="0 0 {width} {height}" class="energy-chart" preserveAspectRatio="none">'
                f'{base}<text x="6" y="{height // 2}" fill="#7d8794" font-size="12">no history yet</text></svg>')
    vals = [days[k] for k in keys]
    mx = max(max(vals), 1e-6) * 1.15
    n = len(vals)

    def y_of(v):
        return baseY - max(0.0, plotH * (v / mx))

    parts = [base]
    if n <= 7:
        slot = plotW / n
        bw = max(10, min(46, slot * 0.55))
        for i, v in enumerate(vals):
            cx = padL + slot * (i + 0.5)
            y = y_of(v)
            h = max(2 if v > 0 else 0, baseY - y)
            parts.append(
                f'<rect x="{cx - bw / 2:.1f}" y="{baseY - h:.1f}" width="{bw:.1f}" '
                f'height="{h:.1f}" rx="3" fill="#4a90d9" fill-opacity="0.55"/>'
            )
    else:
        def x_at(i):
            return padL + plotW * i / (n - 1)
        pts = " ".join(f"{x_at(i):.1f},{y_of(v):.1f}" for i, v in enumerate(vals))
        area = f"{padL},{baseY} {pts} {x_at(n - 1):.1f},{baseY}"
        parts.append(f'<polygon points="{area}" fill="#3a7bc0" fill-opacity="0.35"/>')
        parts.append(f'<polyline points="{pts}" fill="none" stroke="#5aa2e8" stroke-width="2" '
                     f'stroke-linejoin="round"/>')
    return (f'<svg viewBox="0 0 {width} {height}" class="energy-chart" '
            f'preserveAspectRatio="none">' + "".join(parts) + "</svg>")


def energy_summary(host_id: str) -> dict:
    """Monthly wall-energy rollup from the CSV history."""
    path = energy_path(host_id)
    months: dict[str, float] = {}
    days: dict[str, float] = {}
    first_ts = None
    samples = 0
    if path.exists():
        with path.open() as f:
            for row in csv.DictReader(f):
                wall = row.get("wall_w")
                ts = row.get("ts")
                if not wall or not ts:
                    continue
                try:
                    w = float(wall)
                except ValueError:
                    continue
                if first_ts is None:
                    first_ts = ts
                samples += 1
                month = ts[:7]
                day = ts[:10]
                kwh = w * ENERGY_INTERVAL / 3600 / 1000
                months[month] = months.get(month, 0) + kwh
                days[day] = days.get(day, 0) + kwh
    current = datetime.now().strftime("%Y-%m")
    this_month = months.get(current, 0.0)
    watts: list[float] = []
    if path.exists():
        with path.open() as f:
            for row in csv.DictReader(f):
                try:
                    watts.append(float(row["wall_w"]))
                except (TypeError, ValueError, KeyError):
                    continue
    avg_w = round(sum(watts) / len(watts), 1) if watts else None
    day_keys = sorted(days)
    max_day = round(max(days.values()), 3) if days else 0.0
    range_text = (f"{day_keys[0]} → {day_keys[-1]}" if day_keys else "")
    # projection: average measured wall draw over a 730 h month
    projected = round((avg_w or 0) * 730 / 1000, 1)
    now = datetime.now()
    return {
        "host_id": host_id,
        "this_month_kwh": round(this_month, 2),
        "projected_month_kwh": projected,
        "last_month_kwh": round(months.get(
            (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m"), 0.0), 2),
        "price_per_kwh": PRICE,
        "avg_w": avg_w,
        "days": {k: round(v, 3) for k, v in sorted(days.items())[-31:]},
        "max_day_kwh": max_day,
        "range_text": range_text,
        "svg": spark_svg({k: round(v, 3) for k, v in sorted(days.items())[-31:]}),
        "first_sample": first_ts,
        "samples": samples,
    }


# ------------------------------------------------------------------ routes


@app.get("/favicon.ico")
def favicon():
    return send_from_directory(BASE / "static", "favicon.ico")


@app.get("/manifest.webmanifest")
def manifest():
    return send_from_directory(BASE / "static", "manifest.webmanifest",
                               mimetype="application/manifest+json")


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True})


@app.get("/")
def index():
    views = []
    for host in HOSTS:
        with _state_lock:
            data = _state.get(host["id"])
        views.append(host_view(data or {"online": False}, host))
    return render_template(
        "index.html",
        title=CONFIG.get("title", "Servers"),
        subtitle=CONFIG.get("subtitle", ""),
        refresh_seconds=CONFIG.get("refresh_seconds", 5),
        action_token=ACTION_TOKEN,
        hosts=views,
        energy={h["id"]: energy_summary(h["id"]) for h in HOSTS},
        services=[service_view(service, cached=True) for service in SERVICES],
    )


@app.get("/api/status")
def api_status():
    views, energy = [], {}
    for host in HOSTS:
        with _state_lock:
            data = _state.get(host["id"])
        if not data:
            data = probe_host(host)
            with _state_lock:
                _state[host["id"]] = data
        views.append(host_view(data, host))
        energy[host["id"]] = energy_summary(host["id"])
    return jsonify({
        "hosts": views,
        "energy": energy,
        "services": [service_status_cached(service) for service in SERVICES],
        "action_token": ACTION_TOKEN,
        "price": PRICE,
    })


@app.post("/api/service/<service_id>/<action>")
def api_service_action(service_id: str, action: str):
    if request.headers.get("X-Dashboard-Token") != ACTION_TOKEN:
        return jsonify({"ok": False, "error": "stale token",
                        "error_code": "stale_action_token"}), 403
    service = find_service(service_id)
    if not service:
        return jsonify({"ok": False, "error": "unknown service"}), 404
    ok, message = set_service_state(service, action)
    return jsonify({"ok": ok, "message": message}), (200 if ok else 500)


@app.get("/logs/<service_id>")
def logs(service_id: str):
    service = find_service(service_id)
    if not service:
        return "unknown service", 404
    host = service_host(service)
    if service.get("type") == "systemd":
        cmd = ["journalctl", "-n", "200", "--no-pager"]
        if service.get("user_unit"):
            cmd.append("--user")
        cmd += ["-u", service.get("unit", "")]
        code, out, err = run(cmd, timeout=15, host=host)
        body = out or err
    elif service.get("type") == "docker":
        code, out, err = run(["docker", "logs", "--tail", "200",
                              service.get("container", "")], timeout=15, host=host)
        body = out or err
    else:
        code, body = 1, "unsupported service type"
    return render_template("logs.html", service=service, body=body, code=code,
                           title=CONFIG.get("title", "Servers"))


threading.Thread(target=energy_loop, daemon=True).start()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "8790")), debug=False)
