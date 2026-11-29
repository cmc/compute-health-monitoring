# Thermal dashboard

One page that shows the thermal state of a rack of GPU servers: GPU core and
memory-junction temperatures, fan speeds, power, utilisation and IPMI
board/fan readings — plus workload labels, per-sensor baselines, and
warning/critical events pushed to [ntfy](https://ntfy.sh).

A single container polls each host over SSH every 15 seconds, stores 30 days of
samples in SQLite, and serves a React page with a live table per host, a
multi-sensor detail chart, and an event log. It is built for a handful of
machines on a LAN or a private overlay network, not for a cloud fleet.

## Screenshots

The page as it opens, every host side by side:

![The dashboard: two GPU hosts, GPU rows, fans, and the 72 h detail chart](docs/screenshots/dashboard.png)

One row per card in a fixed column order — model, core temperature and the
margin to slowdown, blower, power against the cap, load, VRAM, SM clock, what
holds it back, link width, P-state and the range band. Every column edge is
draggable, the widths are shared by all panels and kept in the browser;
double-click an edge to reset them:

![The GPU table: six cards with full model names and the fan column](docs/screenshots/gpu-table.png)

Select any rows — cards, fans, CPU or boards — to plot them together. The chart
is dual-axis (°C and RPM), shades event windows in red, and follows the
header's range selector:

![The detail chart: two GPU cores and a fan over 72 h, with the event band](docs/screenshots/detail.png)

## How it works

```
              ssh + nvidia-smi / ipmitool            SQLite (30 days)
  gpu-01  ─────────────────────────────┐
                                        ├──► collector ──► rules ──► FastAPI ──► React
  gpu-02  ─────────────────────────────┘                    │
                                                             └──► ntfy push
```

- **Collector** (`backend/thermal/collector.py`) keeps one SSH connection per
  host with exponential backoff, parses `nvidia-smi` CSV/XML output and, when
  configured, `ipmitool sensor`. A host that stops answering is reported as
  stale rather than dropped from the page.
- **Store** (`store.py`) writes samples to SQLite, keeps raw data for 30 days,
  and rolls older points into 1-minute buckets hourly.
- **Rules** (`rules.py`) evaluate absolute limits, sibling deltas, learned fan
  baselines and staleness, and open/close events. Events are pushed to ntfy
  with per-rule/per-sensor throttling (info never pushes; warning is priority
  4, critical 5).
- **API** (`api.py`) serves the snapshot, series, summary, workloads and events
  under `/api`, and `/healthz` returns 200 only while every collector looped
  within the last 60 s.
- **Frontend** (`frontend/`) is React + Vite + ECharts, built into `/app/static`
  by the multi-stage Dockerfile.

## Quickstart

```sh
git clone https://github.com/OWNER/compute-health-monitoring.git
cd compute-health-monitoring

# 1. Config. config/hosts.yaml is the default; every option is documented
#    in config/hosts.example.yaml.
$EDITOR config/hosts.yaml

# 2. Secrets: the collector's SSH key and (optionally) ntfy credentials.
mkdir -p config/secrets
ssh-keygen -t ed25519 -N '' -f config/secrets/collector_ed25519
cp config/ntfy.env.example config/ntfy.env && chmod 600 config/ntfy.env
$EDITOR config/ntfy.env

# 3. Check the config and the hosts before starting.
cd backend && pip install -e . && cd ..
thermalctl validate
thermalctl doctor

# 4. Run it.
docker compose up -d --build
```

Open <http://localhost:8099>. The container listens on 8080; compose publishes
it as host port 8099.

Without a backend you can view the page with built-in sample data:
<http://localhost:8099/?mock=1>, or `cd frontend && npm run dev` and open
`http://localhost:5173/?mock=1`.

## `thermalctl`

`thermalctl` is installed with the backend (`pip install -e backend`). It reads
`$THERMAL_CONFIG`, or `config/hosts.yaml`, unless `-c PATH` is given.

| Command | What it does |
| --- | --- |
| `thermalctl init [--force]` | Writes `config/hosts.yaml` and `config/ntfy.env` (mode 600) from the examples. |
| `thermalctl validate` | Parses the config and checks names, regexes, thresholds, URLs and required fields. Exit code 1 on any problem. |
| `thermalctl doctor` | Checks key permissions, SSH + `nvidia-smi` per host, passwordless `ipmitool`, and that the ntfy server answers. |
| `thermalctl version` | Prints the version. |

## Configuration

`config/hosts.yaml` is the only required file. The annotated reference is
[`config/hosts.example.yaml`](config/hosts.example.yaml); the short version:

| Key | Default | Meaning |
| --- | --- | --- |
| `poll_interval_s` | `15` | Seconds between polls of each host |
| `retention_days` | `30` | Days of samples kept |
| `db_path` | `/data/thermal.db` | SQLite file (`THERMAL_DB` overrides) |
| `hosts[]` | — | `name`, `ssh.host`, `ssh.user`, `ssh.key`, optional `bmc` |
| `workload_labels[]` | — | `match` regex against the process command line, `label` to show |
| `steady_fans[]` | — | Regexes for fans exempt from `fan_stuck` |
| `thresholds` | `{}` | Per-rule overrides (`gpu_abs_warn_c`, `stale_polls`, …) |
| `notify.dashboard_url` | — | Link included in pushed messages |
| `notify.ntfy` | — | `enabled`, `server`, `topic`; token from `NTFY_TOKEN` |

Runtime environment:

| Variable | Default | Meaning |
| --- | --- | --- |
| `THERMAL_CONFIG` | `/app/config/hosts.yaml` | Config path |
| `THERMAL_DB` | `db_path` from the YAML | SQLite location |
| `STATIC_DIR` | `/app/static` | Built SPA directory; absent means API only |
| `NTFY_URL` | `notify.ntfy.server` | ntfy base URL |
| `NTFY_TOPIC` | `notify.ntfy.topic` | ntfy topic |
| `NTFY_TOKEN` | empty | Publish token; empty disables push and the page still shows events |
| `THERMAL_DISABLE_COLLECTOR` | unset | `1` skips the collector (tests/debug) |

## Host preparation

Once per monitored host, as the collector's SSH user:

1. Add the collector's public key (`config/secrets/collector_ed25519.pub`) to
   `~/.ssh/authorized_keys`.
2. For fan and board readings, allow `ipmitool sensor` without a password. Put
   this in `/etc/sudoers.d/thermal-ipmitool` (mode `440`, owned by root):

   ```
   thermal ALL=(root) NOPASSWD: /usr/bin/ipmitool sensor
   ```

   Without it `sudo -n ipmitool sensor` fails and the page shows *"Fans
   unavailable: ipmitool needs passwordless sudo"*; GPU data keeps flowing.
3. Make sure `nvidia-smi` and `ipmitool` are on `PATH` for that user.

## Secrets

Nothing secret is committed. Keep them in `config/` (git-ignored) or mount
your own directory with `THERMAL_SECRETS_DIR`:

| Path | Mode | Contents |
| --- | --- | --- |
| `config/secrets/collector_ed25519` | `600` | SSH key the collector uses; mounted read-only at `/secrets` |
| `config/ntfy.env` | `600` | `NTFY_URL`, `NTFY_TOPIC`, `NTFY_TOKEN`; read by compose `env_file` |

The container runs as **root** on purpose: the key is mode 0600 on the host and
root in the container is the only user that can read it through the read-only
mount. `config/hosts.yaml` is also mounted read-only, so host changes need a
`docker compose restart`, not a rebuild.

## Running and deploying

```sh
docker compose up -d --build     # or: ./deploy.sh (git pull --ff-only + rebuild)
docker compose ps
docker compose logs -f thermal
curl -fsS http://127.0.0.1:8099/healthz
```

`deploy.sh` is the update path on the dashboard host: pull, rebuild, restart.

Samples live in the `thermal-data` volume (SQLite at `/data/thermal.db`, logs at
`/data/logs/thermal.log`, rotated daily, 30 files kept). `docker compose down`
keeps it; only `docker compose down -v` discards history.

To expose the page through Tailscale:

```sh
tailscale serve --bg --https=443 http://127.0.0.1:8099
```

## Development

```sh
# backend: Python 3.12+
cd backend
python -m venv .venv && . .venv/bin/activate
pip install -e '.[test]'
pytest -q

# frontend: Node 22+
cd frontend
npm ci
npm run dev      # Vite proxies /api to localhost:8080
npm test
npm run build
```

Tests use fixture files captured from real `nvidia-smi` and `ipmitool` output
(`backend/tests/fixtures/`), so parsers are checked against real formats
without needing a GPU.

Design notes live in [`docs/design.md`](docs/design.md), and the build order and
rationale per module in [`docs/plan.md`](docs/plan.md).

## API

| Endpoint | Returns |
| --- | --- |
| `GET /api/hosts` | Per-host state, last poll time and path |
| `GET /api/sensors` | Current sensor snapshot |
| `GET /api/series?sensor=…&from=…&to=…` | Downsampled series |
| `GET /api/summary` | Per-sensor min/max/avg over the range |
| `GET /api/workloads?from=…&to=…` | Workload intervals per GPU |
| `GET /api/gpus` | GPU cards, including unreachable ones |
| `GET /api/events?…` | Open and recent events |
| `POST /api/events/{id}/ack` | Acknowledge an event |
| `GET /healthz` | `200` when every collector is current, else `503` |

## License

MIT — see [LICENSE](LICENSE).
