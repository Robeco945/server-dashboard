# Server Dashboard

A small self-hosted dashboard for a home server setup. It monitors one or more
hosts (local and remote over SSH), tracks their power draw and daily energy
use, and shows the status of your systemd and Docker services with start/stop
controls and logs.

![Dashboard](docs/showcase/dashboard.png)

## Features

- **Multi-host monitoring** — local host plus any number of remote hosts over
  SSH. Each host card shows:
  - CPU usage, thread count, memory and disk usage (configurable mount point),
    load average (1/5/15m), uptime, process count and top processes.
  - Temperatures from `hwmon`: CPU (`coretemp`/`k10temp`), GPU edge/junction,
    iGPU and NVMe.
  - Power estimate: CPU package watts from the RAPL energy counter, GPU watts
    from the `amdgpu` hwmon sensor, plus a configurable fixed `extra_w`
    estimate for board/RAM/drives/fans, divided by `psu_efficiency` to
    estimate wall draw. Battery-only periods are not counted.
- **Energy accounting** — a background loop samples each host every
  `sample_seconds` (default 30) and appends readings to
  `data/energy-<host_id>.csv` (git-ignored). Per host it shows metered kWh
  for the current month, projected kWh/month (average wall draw over 730 h),
  average wall watts, max kWh/day, the date range covered and an inline SVG
  chart: daily bars for up to 7 days, an area sparkline for up to 31 days.
  The configured price per kWh (`price_per_kwh`, EUR) and last-month kWh are
  included in the `/api/status` energy payload.
- **Service cards** — systemd units (system or `--user`) and Docker
  containers, on the local machine or a remote host:
  - status badge, HTTP health check (code + latency; 401/403 shown as "auth
    required"), uptime, memory, CPU time, PID, port and type;
  - `Local` and `Tailnet` links (from `local_url`/`tailnet_url`), and a
    `Logs` link;
  - start/stop toggle (with confirmation for stop; disable per service with
    `toggle: false`) and stale-token retry when the dashboard restarts.
- **Logs page** — `/logs/<service_id>` shows the last 200 lines from
  `journalctl` (system or `--user`) or `docker logs`, with an error banner
  only on a real non-zero exit and a friendly empty state.
- **Auto-refresh** — host and service data refresh every `refresh_seconds`
  (default 5 s); service status uses a stale-while-revalidate cache
  (`service_cache_seconds`, default 12 s) so the page stays responsive.
- **Phone QR** — button opens the static phone QR image (`static/phone-qr.png`).
- **PWA manifest and icons** — `/manifest.webmanifest` with standalone
  display, theme colour, 192/512/maskable icons, apple touch icon, favicon
  and SVG icon.

## Screenshots

![Dashboard](docs/showcase/dashboard.png)

| Service cards | Logs | Mobile |
|---|---|---|
| ![Service cards](docs/showcase/services.png) | ![Logs](docs/showcase/logs.png) | ![Mobile](docs/showcase/dashboard-mobile.png) |

All screenshots are from the live dashboard at 1440x900 (mobile at 390x844).

## Configuration

Copy `services.example.yaml` to `services.yaml` (git-ignored — it holds your
hosts, usernames and URLs) and edit it. See `services.example.yaml` for a
fully commented example.

### Top-level keys

| Key | Default | Description |
|---|---|---|
| `title` | `Servers` | Page heading and title |
| `subtitle` | empty | Subtitle under the heading |
| `refresh_seconds` | `5` | Browser refresh interval |
| `service_cache_seconds` | `12` | Service status cache TTL before background refresh |
| `services_host` | none | Host id used by services that omit `host` (otherwise the dashboard host) |
| `power` | see below | Shared power/energy settings |
| `hosts` | single local host | List of hosts to monitor |
| `services` | `[]` | List of service cards |

### `power`

| Key | Default | Description |
|---|---|---|
| `price_per_kwh` | `0.12` | Electricity price in EUR/kWh (returned in `/api/status`) |
| `extra_w` | `35` | Default fixed estimate for board/RAM/drives/fans |
| `psu_efficiency` | `0.90` | AC/DC efficiency used to convert component draw to wall draw |
| `sample_seconds` | `30` | Energy sampling interval and CSV sample duration |

### `hosts[]`

| Key | Default | Description |
|---|---|---|
| `id` | required | Unique host id (referenced by `services[].host` and `services_host`) |
| `name` | `id` | Display name |
| `subtitle` | empty | Small line under the host name |
| `patch` | `subtitle` or `id` | Short badge shown next to the name (e.g. `main`, `media`) |
| `local` | `false` | `true` probes this machine directly; otherwise `ssh` is used |
| `ssh` | — | Remote target as `user@host` (key-based auth, `BatchMode=yes`) |
| `disk_path` | `/` | Mount point reported for disk usage (`PROBE_DISK`) |
| `extra_w` | `power.extra_w` | Per-host override for the fixed power estimate |
| `psu_efficiency` | `power.psu_efficiency` | Per-host PSU efficiency override |

If `hosts` is omitted, a single local host named after the machine hostname
is used.

### `services[]`

| Key | Default | Description |
|---|---|---|
| `id` | required | Unique id used in `/logs/<id>` and the toggle API |
| `name` | — | Display name |
| `description` | empty | Line under the service name |
| `type` | `systemd` | `systemd` or `docker` |
| `unit` | — | systemd unit name (e.g. `app.service`) |
| `user_unit` | `false` | `true` for `systemctl --user` / `journalctl --user` |
| `companions` | `[]` | Extra systemd units started/stopped together with the main unit |
| `container` | — | Docker container name when `type: docker` |
| `host` | `services_host` | Host id where the service runs |
| `health` | none | HTTP(S) URL checked for the Health field; loopback URLs on remote hosts are checked there with `curl` |
| `port` | none | Port shown on the card |
| `toggle` | `true` | Show the start/stop switch |
| `local_url` | falls back to `url` | Target of the `Local` button (omit/empty to disable) |
| `tailnet_url` | none | Target of the `Tailnet` button (omit to disable) |
| `url` | none | Legacy alias used as `local_url` when `local_url` is absent |
| `icon` | none | Optional metadata; cards currently display the name initial |

## Usage

### Local run

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp services.example.yaml services.yaml    # edit for your setup
.venv/bin/python app.py
```

Open <http://127.0.0.1:8790>. The development server binds `127.0.0.1` and
uses port `8790` by default; override it with the `PORT` environment variable:

```bash
PORT=9000 .venv/bin/python app.py
```

### Production (gunicorn + systemd)

State (host samples, action token, service cache) is kept in-process, so run a
single worker with threads so blocking SSH/probe calls do not stall requests:

```bash
.venv/bin/gunicorn --workers 1 --threads 4 --bind 127.0.0.1:8790 app:app
```

Example user unit at `~/.config/systemd/user/server-dashboard.service`:

```ini
[Unit]
Description=Server dashboard
After=network-online.target

[Service]
WorkingDirectory=/home/<user>/server-dashboard
ExecStart=/home/<user>/server-dashboard/.venv/bin/gunicorn --workers 1 --threads 4 --bind 127.0.0.1:8790 app:app
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now server-dashboard.service
```

### Remote hosts

Remote hosts are probed by piping `probe.py` into `python3` over SSH
(`ssh -o BatchMode=yes -o ConnectTimeout=6 <user>@<host> ...`). The remote
machine needs:

- key-based SSH login from the dashboard host (no password prompt);
- `python3` (the probe itself only uses the standard library);
- `systemctl`/`journalctl`, `docker` or `curl` as needed for the services and
  health checks that live on that host;
- permissions for the units/containers being queried or toggled (e.g. user in
  the `docker` group, or polkit rules for system units).

### Controlling system units (polkit)

User units (`user_unit: true`) work without extra privileges. To start/stop
**system** units, install a polkit rule once:

1. Edit `polkit/50-server-dashboard.rules` to match your username and the
   unit(s) you want to control.
2. Run `sudo ./setup-polkit.sh`.

### Network exposure (LAN / Tailscale)

The dashboard has no built-in user authentication. The form token is only
there to reject actions from stale tabs after a restart. Keep it on loopback
or a private network:

- **Tailscale Serve**: `tailscale serve --https=8790 http://127.0.0.1:8790`
  exposes it at `https://<desktop>.<tailnet>.ts.net:8790`. The same pattern
  works per service port for the `Tailnet` button URLs
  (`https://<host>.<tailnet>.ts.net:<port>`).
- **SSH tunnel**: `ssh -L 8790:127.0.0.1:8790 <user>@<desktop>`.
- **LAN reverse proxy**: put an authenticating proxy in front of it; do not
  expose the app directly to the public internet.

## HTTP endpoints

| Method | Path | Notes |
|---|---|---|
| `GET` | `/` | Dashboard page (no caching) |
| `GET` | `/healthz` | `{"ok": true}` |
| `GET` | `/api/status` | JSON: hosts, energy summaries, services, action token, price |
| `POST` | `/api/service/<id>/<start\|stop>` | Requires `X-Dashboard-Token` header matching `/api/status` |
| `GET` | `/logs/<id>` | Last 200 log lines for a service |
| `GET` | `/manifest.webmanifest` | PWA manifest |
| `GET` | `/favicon.ico` | Favicon |

## Tech

- Python 3, Flask, PyYAML, requests, gunicorn (psutil is also listed in
  `requirements.txt`; `probe.py` reads `/proc` and `/sys` directly using only
  the standard library)
- Vanilla HTML/CSS/JS, inline SVG energy charts, PWA manifest and icons
- systemd (`systemctl`, `journalctl`), Docker, SSH for remote hosts, optional
  polkit rule for system units

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Roberto Caretto.
