# proxnut-manager

A web-based UPS manager that monitors power via [NUT](https://networkupstools.org/) and automatically shuts down Proxmox VMs (and optionally k3s nodes) during a power outage, then restarts them when power is restored.

## Features

- **Power state monitoring** — distinguishes brownouts (brief, configurable duration) from full outages (zero input voltage or sustained battery drain)
- **Automated VM lifecycle** — shuts down Proxmox VMs in reverse boot order on outage; restarts them in boot order once power is stable
- **k3s integration** — optional Kubernetes node visibility alongside VM status
- **Notifications** — per-event alerts via any [Apprise](https://github.com/caronc/apprise)-compatible service (ntfy, Slack, email, etc.)
- **Web dashboard** — live UPS stats, power state, VM list with manual start/stop controls, event log, and settings UI
- **Battery thresholds** — configurable warning, critical, and shutdown percentages plus runtime cutoff

## Quick Start

**1. Run with Docker Compose:**

```bash
docker compose up -d
```

**2. Open the web UI at `http://localhost:8080` and complete setup through the Settings page.**

Alternatively, copy the example config and edit it manually before starting:

```bash
cp config.example.yaml config/config.yaml
$EDITOR config/config.yaml
docker compose up -d
```

You will be prompted to change the password on first login.

## Configuration

All configuration is in `config/config.yaml` (see [`config.example.yaml`](config.example.yaml) for a fully annotated reference).

| Section | Key settings |
|---|---|
| `nut` | NUT server host/port, UPS name, polling interval |
| `thresholds` | Brownout duration, battery %, runtime cutoffs, stability window |
| `proxmox` | Host, API token, node name |
| `k3s` | API URL, token, node list |
| `notifications` | Apprise URLs, per-event toggles |
| `vms` | Shutdown order, startup delay, excluded VMIDs |

### NUT setup

proxnut-manager expects a NUT server running in `netserver` mode. If running on the same host as Proxmox, install NUT and point `nut.host` at the Proxmox IP.

The container ships with a default `upsd.users` (from `nut/upsd.users.example`). To use custom NUT credentials, mount your own file:

```yaml
volumes:
  - ./nut/upsd.users:/etc/nut/upsd.users
```

### Proxmox API token

Create a dedicated token in **Datacenter → API Tokens** with the following permissions on the node:

- `VM.PowerMgmt`
- `VM.Audit`
- `Sys.Audit` (for startup config reads)

## Power States

| State | Meaning |
|---|---|
| `ONLINE` | Mains power present |
| `BROWNOUT` | On battery, within the `brownout_duration` window |
| `OUTAGE` | Input voltage is zero, brownout window exceeded, or battery/runtime below shutdown threshold |
| `RECOVERING` | Mains restored, waiting for `power_stability_duration` before restarting VMs |
| `UNKNOWN` | Not yet polled |

## Docker Image

Images are published to GHCR:

```
ghcr.io/jordanruthe/proxnut-manager:latest   # latest release
ghcr.io/jordanruthe/proxnut-manager:dev      # main branch
```
