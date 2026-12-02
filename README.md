# Server Dashboard

A small self-hosted dashboard for a home laptop server. It shows host CPU,
memory, disk, load and uptime, plus the status, health, memory, port and logs of
each service. Services can be started and stopped from the web UI.

## Usage

1. Copy `services.example.yaml` to `services.yaml` (git-ignored) and list your
   services:

   ```yaml
   services:
     - id: shelf
       name: Shelf
       description: Self-hosted ebook reader
       type: systemd          # or: docker
       unit: shelf.service
       user_unit: false
       url: http://192.168.1.20:8000
       health: http://127.0.0.1:8000/
       port: 8000
       toggle: true
   ```

   For Docker use `type: docker` and `container: <name>` instead of `unit`.

2. Install and run:

   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   .venv/bin/python app.py
   ```

3. Open <http://localhost:3000>.

To toggle **system** units, install the polkit rule once with
`sudo ./setup-polkit.sh`. User units work without it.

For a permanent install, run `app.py` under systemd (or any process manager) and
point it at your `services.yaml`. The default bind is `0.0.0.0:3000`; keep it on
your LAN or behind a private network such as Tailscale.

## Tech

Python, Flask, PyYAML, psutil, requests, vanilla HTML/CSS/JS, systemd and Docker
integration, optional polkit.
