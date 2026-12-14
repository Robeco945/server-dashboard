#!/usr/bin/env python3
"""Single-shot host probe. Prints JSON. Runs locally or over SSH (stdin).

Reports: cpu/mem/load/uptime/processes, hwmon temps (cpu, gpu edge/junction/mem,
igpu, nvme), RAPL energy counter (cpu watts computed by the caller from deltas),
GPU watts, battery state, and top processes by instantaneous CPU.
"""
import glob
import json
import os
import shutil
import socket
import time

READ_TWICE_S = 0.3


def rd(path):
    try:
        return open(path).read().strip()
    except Exception:
        return None


def temps_and_gpu_power():
    t = {}
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        name = rd(d + "/name")

        def val(i):
            v = rd(f"{d}/temp{i}_input")
            try:
                return round(int(v) / 1000, 1)
            except Exception:
                return None

        if name == "coretemp":
            for i in range(1, 12):
                lbl = rd(f"{d}/temp{i}_label")
                if lbl and lbl.startswith("Package"):
                    t["cpu"] = val(i)
                    break
        elif name == "k10temp":
            vals = [v for v in (val(i) for i in range(1, 5)) if v is not None]
            if vals:
                t["cpu"] = max(vals)
        elif name == "amdgpu":
            p = rd(d + "/power1_average")
            if p is not None:
                t["gpu_edge"], t["gpu_junction"], t["gpu_memory"] = val(1), val(2), val(3)
                try:
                    t["gpu_w"] = round(int(p) / 1e6, 1)
                except Exception:
                    pass
            else:
                g = val(1)
                if g is not None and (t.get("igpu") is None or g > t["igpu"]):
                    t["igpu"] = g
        elif name == "nvme":
            t["nvme"] = val(1)
    return t


def battery():
    out = {}
    for b in glob.glob("/sys/class/power_supply/BAT*"):
        pct = rd(b + "/capacity")
        out["pct"] = int(pct) if pct else None
        out["status"] = rd(b + "/status")
        pn = rd(b + "/power_now") or rd(b + "/power")
        try:
            out["w"] = round(int(pn) / 1e6, 1) if pn and int(pn) > 0 else None
        except Exception:
            out["w"] = None
    ac = glob.glob("/sys/class/power_supply/A*")
    out["ac"] = (rd(ac[0] + "/online") == "1") if ac else True
    return out


def proc_ticks():
    d = {}
    for p in glob.glob("/proc/[0-9]*/stat"):
        try:
            s = open(p).read()
            i, j = s.index("("), s.rindex(")")
            d[int(p.split("/")[2])] = (int(s[j + 2:].split()[11]) + int(s[j + 2:].split()[12]), s[i + 1:j][:18])
        except Exception:
            pass
    return d


def top_procs(n=5):
    a = proc_ticks()
    time.sleep(READ_TWICE_S)
    b = proc_ticks()
    hz = os.sysconf("SC_CLK_TCK")
    rows = []
    for pid, (ticks, comm) in b.items():
        if pid in a:
            delta = ticks - a[pid][0]
            if delta > 0:
                rows.append((round(delta / (READ_TWICE_S * hz) * 100, 1), pid, comm))
    rows.sort(reverse=True)
    return [{"name": c, "pid": p, "pct": pc} for pc, p, c in rows[:n]]


def main():
    disk_path = os.environ.get("PROBE_DISK", "/")
    try:
        du = shutil.disk_usage(disk_path)
        disk = {"path": disk_path, "percent": round(du.used / du.total * 100, 1),
                "used_gb": round(du.used / 1024**3, 1), "total_gb": round(du.total / 1024**3, 1)}
    except Exception:
        disk = {}
    mi = {}
    for line in open("/proc/meminfo"):
        if ":" in line:
            k, v = line.split(":", 1)
            mi[k] = int(v.split()[0])
    mem = {"percent": round((mi["MemTotal"] - mi["MemAvailable"]) / mi["MemTotal"] * 100, 1),
           "used_gb": round((mi["MemTotal"] - mi["MemAvailable"]) / 1024**2, 1),
           "total_gb": round(mi["MemTotal"] / 1024**2, 1)}
    cpu_times = [int(x) for x in open("/proc/stat").readline().split()[1:]]
    time.sleep(READ_TWICE_S)
    cpu_times2 = [int(x) for x in open("/proc/stat").readline().split()[1:]]
    dt = [cpu_times2[i] - cpu_times[i] for i in range(len(cpu_times))]
    cpu_pct = round((sum(dt) - dt[3] - dt[4]) / sum(dt) * 100, 1) if sum(dt) else 0.0
    rapl = rd("/sys/class/powercap/intel-rapl:0/energy_uj")
    out = {
        "hostname": socket.gethostname(),
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "cpu_percent": cpu_pct,
        "cpu_count": os.cpu_count(),
        "mem": mem,
        "disk": disk,
        "load": [round(x, 2) for x in os.getloadavg()],
        "uptime_seconds": float(rd("/proc/uptime").split()[0]) if rd("/proc/uptime") else None,
        "process_count": len(glob.glob("/proc/[0-9]*")),
        "temps": temps_and_gpu_power(),
        "rapl_uj": int(rapl) if rapl else None,
        "battery": battery(),
        "top": top_procs(),
    }
    print(json.dumps(out))


if __name__ == "__main__":
    main()
