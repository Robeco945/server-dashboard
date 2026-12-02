"""Small service dashboard for the laptop server."""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import time
from datetime import datetime, timezone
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
ACTION_TOKEN = secrets.token_urlsafe(32)
DISK_PATH = Path(CONFIG.get("disk_path", "/home/roberto/storage"))

app = Flask(__name__)


@app.after_request
def prevent_stale_controls(response):
    if request.endpoint in {"index", "api_status"}:
        response.headers["Cache-Control"] = "no-store"
    return response


def run(cmd: list[str], timeout: int = 5) -> tuple[int, str, str]:
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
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


def systemd_info(unit: str, user_unit: bool) -> dict:
    cmd = ["systemctl"]
    if user_unit:
        cmd.append("--user")
    cmd += [
        "show",
        unit,
        "--property=ActiveState,SubState,MainPID,MemoryCurrent,CPUUsageNSec,"
        "ActiveEnterTimestamp,ActiveEnterTimestampMonotonic,Unit",
    ]
    code, out, err = run(cmd)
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
    mono = props.get("ActiveEnterTimestampMonotonic", "")
    if mono.isdigit() and int(mono) > 0:
        try:
            host_uptime = float(Path("/proc/uptime").read_text().split()[0])
            uptime_seconds = max(0, host_uptime - int(mono) / 1_000_000)
        except Exception:
            pass

    return {
        "status": props.get("ActiveState", "unknown"),
        "substate": props.get("SubState"),
        "pid": int(props["MainPID"]) if props.get("MainPID", "").isdigit() else None,
        "memory_mb": memory_mb,
        "cpu_time": cpu_time,
        "uptime_seconds": uptime_seconds,
        "uptime": human_duration(uptime_seconds),
        "unit": props.get("Unit", unit),
    }


def docker_info(container: str) -> dict:
    code, out, err = run(["docker", "inspect", container])
    if code != 0:
        return {
            "status": "unknown",
            "substate": None,
            "memory_mb": None,
            "cpu_time": None,
            "uptime_seconds": None,
            "error": err[:200],
        }
    try:
        data = json.loads(out)[0]
    except (ValueError, IndexError):
        return {"status": "unknown", "error": "invalid docker inspect output"}

    state = data.get("State", {})
    status = state.get("Status", "unknown")
    started = parse_iso(state.get("StartedAt"))
    uptime_seconds = None
    if started and status == "running":
        uptime_seconds = (datetime.now(timezone.utc) - started).total_seconds()

    memory_mb = None
    cpu_time = None
    code, stats_out, _ = run(
        ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}|{{.CPUPerc}}", container],
        timeout=8,
    )
    if code == 0 and stats_out:
        parts = stats_out.split("|")
        if parts:
            used = parts[0].split("/")[0].strip()
            match = re.match(r"([\d.]+)\s*([KMG]i?B)", used)
            if match:
                value = float(match.group(1))
                unit = match.group(2)
                factor = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3,
                          "kB": 1000, "MB": 1000**2, "GB": 1000**3}.get(unit, 1)
                memory_mb = round(value * factor / 1024 / 1024, 1)
        if len(parts) > 1 and parts[1].strip():
            cpu_time = parts[1].strip()

    ports = []
    for port, bindings in (data.get("NetworkSettings", {}).get("Ports") or {}).items():
        if bindings:
            for binding in bindings:
                host_port = binding.get("HostPort")
                if host_port:
                    ports.append(f"{host_port}->{port}")
    return {
        "status": status,
        "substate": None,
        "memory_mb": memory_mb,
        "cpu_time": cpu_time,
        "uptime_seconds": uptime_seconds,
        "uptime": human_duration(uptime_seconds),
        "image": data.get("Config", {}).get("Image"),
        "ports": ports,
    }


def health_check(url: str | None) -> dict | None:
    if not url:
        return None
    start = time.perf_counter()
    try:
        response = requests.get(
            url, timeout=3, allow_redirects=True, verify=False
        )
        elapsed = round((time.perf_counter() - start) * 1000)
        return {
            "ok": response.status_code < 500,
            "code": response.status_code,
            "ms": elapsed,
        }
    except Exception as error:  # noqa: BLE001 - external check boundary
        elapsed = round((time.perf_counter() - start) * 1000)
        return {
            "ok": False,
            "code": None,
            "ms": elapsed,
            "error": type(error).__name__,
        }


def service_status(service: dict) -> dict:
    item = {
        "id": service.get("id"),
        "name": service.get("name"),
        "description": service.get("description"),
        "url": service.get("url"),
        "port": service.get("port"),
        "icon": service.get("icon"),
        "type": service.get("type"),
        "toggle": bool(service.get("toggle", True)),
    }
    if service.get("type") == "docker":
        info = docker_info(service.get("container", ""))
    else:
        info = systemd_info(
            service.get("unit", ""), bool(service.get("user_unit"))
        )
    item.update(info)
    item["health"] = health_check(service.get("health"))
    return item


def host_stats() -> dict:
    memory = psutil.virtual_memory()
    try:
        disk = psutil.disk_usage(str(DISK_PATH))
        disk_path = str(DISK_PATH)
    except OSError:
        disk = psutil.disk_usage("/")
        disk_path = "/"
    root = psutil.disk_usage("/")
    load1, load5, load15 = os.getloadavg()
    boot = psutil.boot_time()
    code, docker_out, _ = run(["docker", "ps", "-q"], timeout=5)
    docker_running = len(docker_out.splitlines()) if code == 0 else None
    return {
        "hostname": socket.gethostname(),
        "platform": f"{os.uname().sysname} {os.uname().release}",
        "cpu_percent": psutil.cpu_percent(interval=0.1),
        "cpu_count": psutil.cpu_count(logical=True),
        "memory_percent": memory.percent,
        "memory_used_gb": round(memory.used / 1024**3, 1),
        "memory_total_gb": round(memory.total / 1024**3, 1),
        "disk_path": disk_path,
        "disk_percent": disk.percent,
        "disk_used_gb": round(disk.used / 1024**3, 1),
        "disk_total_gb": round(disk.total / 1024**3, 1),
        "root_percent": root.percent,
        "root_used_gb": round(root.used / 1024**3, 1),
        "root_total_gb": round(root.total / 1024**3, 1),
        "load": [round(load1, 2), round(load5, 2), round(load15, 2)],
        "uptime_seconds": time.time() - boot,
        "process_count": len(psutil.pids()),
        "docker_running": docker_running,
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def service_units(service: dict) -> list[str]:
    if service.get("type") != "systemd":
        return []
    return [service.get("unit")] + list(service.get("companions", []))


def set_service_state(service: dict, action: str) -> tuple[bool, str]:
    if action not in {"start", "stop"}:
        return False, "Unknown action"
    if not service.get("toggle", True):
        return False, "Toggle disabled for this service"

    if service.get("type") == "docker":
        code, out, err = run(["docker", action, service.get("container", "")], timeout=30)
        if code != 0:
            return False, (err or out or f"docker {action} failed").strip()
        time.sleep(0.4)
        return True, f"{service.get('name')} {action} requested"

    units = service_units(service)
    if not units:
        return False, "No unit configured"
    ordered = units if action == "start" else list(reversed(units))
    for unit in ordered:
        cmd = ["systemctl"]
        if service.get("user_unit"):
            cmd.append("--user")
        cmd += ["--no-block", action, unit]
        code, out, err = run(cmd, timeout=15)
        if code != 0:
            message = (err or out or f"systemctl {action} {unit} failed").strip()
            if "Interactive authentication required" in message or "Access denied" in message:
                message += (
                    " — install the polkit rule: sudo ./setup-polkit.sh "
                    "(or run this action with sudo)."
                )
            return False, message
    time.sleep(0.5)
    return True, f"{service.get('name')} {action} requested (may take a few seconds)"


def find_service(service_id: str) -> dict | None:
    for service in SERVICES:
        if service.get("id") == service_id:
            return service
    return None




def status_class(status: str | None) -> str:
    value = (status or "").lower()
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
        if health.get("code") in {401, 403}:
            return f"{health['code']} · auth required", "warn"
        return f"{health.get('code')} · {health.get('ms')} ms", "good"
    code = f"{health['code']} · " if health.get("code") else ""
    error = f" ({health['error']})" if health.get("error") else ""
    return f"{code}down{error}", "bad"


def service_view(service: dict) -> dict:
    item = service_status(service)
    item["status_class"] = status_class(item.get("status"))
    item["health_text"], item["health_class"] = health_view(item.get("health"))
    item["uptime_text"] = item.get("uptime") or human_duration(item.get("uptime_seconds"))
    item["memory_text"] = (
        f"{item['memory_mb']} MB" if item.get("memory_mb") is not None else "—"
    )
    item["cpu_text"] = item.get("cpu_time") or "—"
    item["pid_text"] = item.get("pid") if item.get("pid") else "—"
    item["port_text"] = item.get("port") if item.get("port") else "—"
    return item


def host_view(host: dict) -> dict:
    return {
        **host,
        "cpu_text": f"{host['cpu_percent']:.0f}%",
        "cpu_detail": f"{host['cpu_count']} threads",
        "memory_text": f"{host['memory_percent']:.0f}%",
        "memory_detail": f"{host['memory_used_gb']} / {host['memory_total_gb']} GB",
        "disk_text": f"{host['disk_percent']:.0f}%",
        "disk_detail": (
            f"{host['disk_used_gb']} / {host['disk_total_gb']} GB"
            f" · root {host['root_percent']:.0f}%"
        ),
        "load_text": " / ".join(str(value) for value in host["load"]),
        "load_detail": "1 / 5 / 15 min",
        "uptime_text": human_duration(host["uptime_seconds"]),
        "uptime_detail": f"{host['process_count']} processes",
        "docker_text": "—" if host["docker_running"] is None else str(host["docker_running"]),
        "docker_detail": "running containers",
    }


@app.get("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "favicon.ico", mimetype="image/x-icon")


@app.get("/manifest.webmanifest")
def manifest():
    response = send_from_directory(app.static_folder, "manifest.webmanifest")
    response.mimetype = "application/manifest+json"
    return response


@app.get("/")
def index():
    host = host_stats()
    return render_template(
        "index.html",
        title=CONFIG.get("title", "Laptop"),
        subtitle=CONFIG.get("subtitle", ""),
        refresh_seconds=CONFIG.get("refresh_seconds", 5),
        action_token=ACTION_TOKEN,
        host=host_view(host),
        services=[service_view(service) for service in SERVICES],
    )


@app.get("/api/status")
def api_status():
    return jsonify(
        {
            "host": host_stats(),
            "services": [service_status(service) for service in SERVICES],
            "action_token": ACTION_TOKEN,
        }
    )


@app.post("/api/service/<service_id>/<action>")
def api_service_action(service_id: str, action: str):
    if request.headers.get("X-Dashboard-Token") != ACTION_TOKEN:
        return jsonify({"ok": False, "error": "invalid action token", "error_code": "stale_action_token"}), 403
    if not request.is_json:
        return jsonify({"ok": False, "error": "JSON body required"}), 415
    service = find_service(service_id)
    if service is None:
        return jsonify({"ok": False, "error": "unknown service"}), 404
    ok, message = set_service_state(service, action)
    payload = {
        "ok": ok,
        "message": message,
        "service": service_status(service),
    }
    return jsonify(payload), (200 if ok else 500)


@app.get("/logs/<service_id>")
def logs(service_id: str):
    service = find_service(service_id)
    if service is None:
        return "Unknown service", 404
    lines = max(10, min(int(request.args.get("lines", 200)), 2000))
    if service.get("type") == "docker":
        cmd = ["docker", "logs", "--tail", str(lines), service.get("container", "")]
    else:
        cmd = ["journalctl"]
        if service.get("user_unit"):
            cmd.append("--user")
        cmd += ["-u", service.get("unit", ""), "-n", str(lines), "--no-pager", "-o", "short-iso"]
    code, out, err = run(cmd, timeout=10)
    body = out or err or "No log output."
    return render_template(
        "logs.html", service=service, body=body, code=code
    )


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "3005")), debug=False)
