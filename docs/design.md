# Thermal dashboard: design spec

Status: implemented · Layout: the chosen mock's zones and tiles plus its detail chart

## 1. Goal

A single always-on web page, shown on a wall monitor, that gives the **global thermal state of GPU Node 1 and
GPU Node 2**: every GPU's temperatures and every IPMI/BIOS fan speed, both servers on one screen. It exists so the
user can tune cooling and **catch failing fans early**. It must answer:

1. What is hot right now, and is anything near its limit?
2. How fast was each fan spinning, when, and for how long?
3. When a GPU heated up, did the fans react, and how quickly?
4. Which workload (model) was running on the GPUs that got hot?
5. Is anything behaving differently from **its own normal** (e.g. a GPU 13 °C hotter than usual at full load, which
   points to a failing fan)?

Non-goals for v1: authentication (LAN only), mobile layout beyond "still usable at 720 px", controlling fans,
multi-user features, scaling beyond two hosts (more hosts should work, but they aren't designed for).

## 2. What the user said vs. what we assumed

| Item | Source |
|---|---|
| Both servers on one page, switchable to either one alone | User |
| Charts default to 72 h, expandable to 7 d; zoom, maximize, manipulable | User |
| GPU temperatures for every card; all BIOS fans | User |
| React frontend, any backend, Docker on **the dashboard host**, SSH pull from both hosts | User |
| Data and logs rotate after one month | User |
| Fans read via IPMI; SSH + `sudo ipmitool` first, BMC over LAN as fallback | User (Q&A) |
| 15 s poll interval | User (Q&A) |
| Single container, FastAPI + SQLite + React + ECharts | User (Q&A) |
| Layout = mock F's zones and tiles + mock E's detail chart | User (Q&A) |
| Per-GPU workload labels | User |
| Per-sensor "normal" baselines with deviation notifications; failed-fan detection | User |
| Future: show which OpenCode session / job is using a GPU | User (**phase 2**, §10) |
| Notifications pop up on the website, and warning/critical ones push to the phone via ntfy on a dedicated alerts topic | User |
| Temperatures shown in °C with a °F toggle (user said "50 °F"; °C assumed meant) | **Assumption** |
| No GPU hotspot sensor: `nvidia-smi` doesn't expose it on these cards | Hardware fact |

## 3. Architecture

One Docker container (`thermal`) on the dashboard host, with one named volume `thermal-data` for SQLite and logs.

```
 ┌───────────── the dashboard host: container "thermal" ─────────────┐
 │ collector (asyncio) ──► store (SQLite WAL) ◄── api (FastAPI) ──► React SPA (static, same origin)
 │      │                        ▲                                   ▲
 │      │                 jobs: rollup · retention · baselines · events
 └──────┼──────────────────────────────────────────────────────────┘
        ├─ SSH ──► gpu-01 / gpu-02: nvidia-smi, ps, sudo -n ipmitool sensor
        └─ LAN ──► gpu-01-bmc / gpu-02-bmc: ipmitool -I lanplus sensor   (fallback)
```

### 3.1 Units and their single responsibilities

| Unit | Does | Depends on |
|---|---|---|
| `config` | Loads and validates `hosts.yaml` and env | – |
| `sources/ssh.py` | Holds one persistent asyncssh connection per host; runs commands; reconnects with backoff | config |
| `sources/bmc.py` | Runs `ipmitool -I lanplus … sensor` locally in the container | config |
| `parsers/nvidia.py` | nvidia-smi CSV → GPU readings | – (pure) |
| `parsers/ipmi.py` | `ipmitool sensor` text → fan / temp readings | – (pure) |
| `parsers/workload.py` | compute-apps + `ps` output + label rules → workload per GPU | – (pure) |
| `collector.py` | Every 15 s per host: gather → parse → write; picks SSH or BMC path; records the poll result | sources, parsers, store |
| `store.py` | Schema, inserts, range queries with min/max bucket downsampling | SQLite |
| `jobs/rollup.py` | 1-min min/avg/max rollups | store |
| `jobs/retention.py` | Hourly: delete raw, rollup and events older than 30 days | store |
| `jobs/baseline.py` | Hourly: recompute per-sensor, per-load-bucket baselines | store |
| `events.py` | After each poll: evaluate rules (§6) → open, update or close events; hand new/closed events to notify | store, config |
| `notify/ntfy.py` | Push warning/critical events to the ntfy topic, with rate limit and retries | config, httpx |
| `api.py` | REST endpoints (§7); serves the built SPA | store |
| `web/` | React + TypeScript + Vite + ECharts SPA (§8) | api |

## 4. Collection

Each host gets an independent asyncio task. Every 15 s (aligned to wall-clock multiples of 15 s):

1. **SSH path** (preferred): run in one SSH exec, with output split by a marker line:
   - `nvidia-smi --query-gpu=index,uuid,name,temperature.gpu,temperature.memory,fan.speed,power.draw,utilization.gpu --format=csv,noheader,nounits`
   - `nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory --format=csv,noheader,nounits`
   - `ps -o pid=,args= -p <pids>` (second exec, only when there are compute apps)
   - `sudo -n ipmitool sensor`
2. **BMC fallback**: if the SSH exec fails or times out (8 s), run `ipmitool -I lanplus -H <bmc> -U <user> -E sensor`
   (password via `IPMI_PASSWORD` env, per host). GPU readings are marked unavailable for that poll.
3. Write the readings, workload state and a `polls` row (`path = ssh|bmc|none`, `ok`, `duration_ms`, `error`).

A sensor's identity is `(host, key)`, e.g. `gpu-01/gpu3.core`, `gpu-01/gpu3.memjct`, `gpu-01/ipmi.SYS_FAN3`.
New sensors register themselves; nothing about the hardware is hard-coded. IPMI readings of `na`/`disabled`
are stored as missing, never as zero.

Host freshness, shown in the banner:
- **live**: last SSH poll was OK
- **bmc**: SSH failing but the BMC answers; GPU tiles frozen and greyed
- **stale**: 3 or more consecutive failed polls

### 4.1 Workload labels

GPU → workload is derived on every poll: compute apps give GPU-UUID → PID; `ps` gives the command line; label rules from
`hosts.yaml` (ordered regex → label) give a label such as **"Llama 3.3 70B"** or **"Qwen2.5 32B"**.
No matching process → **Unassigned**; no processes at all → **Idle**. The store keeps workload *intervals*
(`start_ts`, `end_ts`, host, gpu_index, label, pid, cmd); a new row starts only when the label changes. Zones in the UI
are built from the current labels, so moving a model to other cards is picked up automatically.

## 5. Data model (SQLite, WAL)

```sql
sensors(id INTEGER PK, host TEXT, key TEXT, kind TEXT,      -- gpu_core|gpu_memjct|gpu_fan_pct|gpu_power|gpu_util|fan_rpm|cpu_temp|board_temp
        label TEXT, unit TEXT, gpu_index INT NULL, first_seen INT, last_seen INT, UNIQUE(host,key))
readings(sensor_id INT, ts INT, value REAL, PRIMARY KEY(sensor_id, ts)) WITHOUT ROWID       -- 15 s raw
rollup_1m(sensor_id INT, ts INT, vmin REAL, vavg REAL, vmax REAL, PRIMARY KEY(sensor_id, ts)) WITHOUT ROWID
workload(id INTEGER PK, host TEXT, gpu_index INT, label TEXT, pid INT, cmd TEXT, start_ts INT, end_ts INT NULL)
baselines(sensor_id INT, bucket TEXT, n INT, p50 REAL, p95 REAL, p05 REAL, updated_at INT, PRIMARY KEY(sensor_id,bucket))
events(id INTEGER PK, host TEXT, sensor_id INT NULL, rule TEXT, severity TEXT, -- info|warning|critical
       message TEXT, start_ts INT, end_ts INT NULL, last_value REAL, acked_at INT NULL)
polls(host TEXT, ts INT, path TEXT, ok INT, duration_ms INT, error TEXT)
```

Volume: about 60 sensors in total (GPU Node 1 ≈ 42, GPU Node 2 ≈ 18) × 5,760 polls/day × 30 d ≈ 10 M raw rows, under 1 GB. Retention (hourly) deletes
`readings`, `rollup_1m`, `polls`, closed `events` and ended `workload` rows older than **30 days**, then runs
`PRAGMA incremental_vacuum`.

## 6. Baselines, deviations and notifications

### 6.1 Load buckets
A temperature only means something next to the load. Each sample is tagged with a bucket:
- GPU sensors use **that GPU's** utilisation: `idle` < 10 %, `partial` 10–70 %, `full` > 70 %.
- Fans and chassis/CPU temps use **the host's maximum GPU utilisation**, with the same thresholds.

### 6.2 Baselines
Every hour, for each sensor × bucket, compute p05 / p50 / p95 from the last **14 days** of 1-minute averages,
**excluding** minutes covered by an open or closed warning or critical event, so a failure doesn't become "normal".
A bucket needs at least **6 h** of samples before it is used; until then the tile shows "learning".

### 6.3 Rules (evaluated after every poll, all thresholds configurable)

| Rule | Condition (sustained 10 min unless noted) | Severity |
|---|---|---|
| `fan_dead` | fan reads 0 RPM or is missing while host is live, for 2 consecutive polls | critical |
| `fan_stuck` | fan RPM changes < 5 % over 10 min while a GPU on the host is > 80 °C. Fans listed in `steady_fans` (default: names matching `PUMP`) are exempt | warning |
| `fan_low_vs_normal` | fan 10-min avg < **75 %** of its p50 for the current bucket | warning |
| `fan_high_vs_normal` | fan 10-min avg > **125 %** of its p50 for the current bucket (something else is heating) | info |
| `gpu_hot_vs_normal` | GPU core 10-min avg > its bucket p95 **+ 5 °C** | warning |
| `memjct_hot_vs_normal` | as above for mem-junction, + 6 °C | warning |
| `gpu_abs_warn` / `gpu_abs_hot` | core ≥ 83 °C / ≥ 90 °C (no sustain) | warning / critical |
| `memjct_abs_warn` / `hot` | ≥ 95 °C / ≥ 105 °C | warning / critical |
| `host_stale` | 3+ failed polls | warning |

An event **opens** when its rule first holds, **updates** `last_value` while it holds, and **closes** after the condition
has been clear for 5 min. The same rule on the same sensor never has two open events. Messages compare against normal
in plain words, for example:

> **GPU4 (Qwen2.5) is running 85 °C at full load. Its usual full-load temperature is 72 °C (14-day median).**
> Nearby fan SYS_FAN3 is at 620 RPM, usually 2,050 RPM at this load. A failed or stuck fan is the likely cause.

The "nearby fan" hint lists fans on the same host that currently have a `fan_*` event; v1 has no physical airflow map.

### 6.4 Where notifications appear
- **Banner**: the most severe open event, as a sentence with its duration.
- **Notification feed**: a bell with a count in the header, opening a panel of open and recent events. Each entry has an
  "acknowledge" action (dims it; it does not close it) and "show in chart", which plots the sensor and zooms the chart to the event window.
- **Tiles**: a tile with an open event gets a coloured border, and every tile has a small line: "usual at this load: 72 °C".
- **Chart**: event windows are drawn as shaded bands.
- **Pop-ups on the site**: when an event opens while the page is open, a toast appears in the top-right corner: severity colour,
  the sentence, and "show in chart". Critical toasts stay until dismissed; warning and info fade after 20 s. When the page loads,
  every open, unacknowledged warning or critical event since the last visit pops up once (stacked, max 5, then "+N more").
  Tracking uses `localStorage` `lastSeenEventId`.
- **Phone push via ntfy** (`notify/ntfy.py`): on **open** of a warning or critical event, and on **close** of a critical one,
  POST the message to `{ntfy.server}/{ntfy.topic}` with these headers:
  - `Title: "<HOST> · <rule label>"`
  - `Priority`: critical = `5` (urgent), warning = `4`
  - `Tags`: `rotating_light` or `warning`, plus host
  - `Click`: dashboard URL with `?event=<id>`, which opens the page zoomed to the event
  - `Authorization: Bearer $NTFY_TOKEN` if set

  Info events never push. A rate limit of **1 push per rule+sensor per 30 min** prevents flapping spam.
  Push failures are logged and retried 3× with backoff; they never block the collector.
  `notify.ntfy.enabled: false` turns phone push off, and in-page pop-ups still work.
- **ntfy server**: a self-hosted ntfy instance on the dashboard host
  (`https://ntfy.example.com`, also reachable over Tailscale).
  - Publisher user `thermal` has **write-only** access to topic `thermal-alerts`.
  - Phone user `operator` has **read-only** access to `thermal-alerts`.
  - Anonymous access is denied (verified 403).
  - The publisher token is stored at `~/.config/thermal/ntfy.env` (mode 600, keys `NTFY_URL`, `NTFY_TOPIC`, `NTFY_TOKEN`),
    and compose loads it with `env_file`.
  - HTTPS only, certificate verification on, no redirects followed, token never logged (HTTPS only, no redirects, Bearer token).
    A 401/403 disables push until restart.

## 7. API

| Endpoint | Returns |
|---|---|
| `GET /api/hosts` | hosts, freshness state, last poll path and time |
| `GET /api/sensors` | all sensors with current value, bucket, baseline p50/p95, open-event flag |
| `GET /api/series?ids=1,2&from=&to=&points=2000` | per sensor `[ts, min, max, avg]` buckets. Uses `readings` when the range is ≤ 12 h, otherwise `rollup_1m` |
| `GET /api/workloads?from=&to=` | workload intervals per host/GPU |
| `GET /api/events?from=&to=&open=1` | events |
| `POST /api/events/{id}/ack` | acknowledge |
| `GET /api/summary?range=72h` | per sensor min/avg/max and time over threshold, plus colour-band data (≤ 300 bins) for tiles |
| `GET /healthz` | 200 if the collector looped within the last 60 s |

The SPA polls `/api/hosts`, `/api/sensors` and `/api/events?open=1` every 15 s, and `/api/series` and `/api/summary` when the range or
selection changes or every 60 s.

## 8. Page (mock F layout + mock E chart)

Target is 1920×1080 with no scrolling; narrower screens stack and scroll.

1. **Header (one line)**: title, LIVE/SAMPLE badge, view switch **Both** | GPU Node 1 | GPU Node 2, range 1h/6h/24h/**72h**/7d
   (default 72h), °C/°F toggle, notification bell.
2. **Server banners**, side by side: OK / WARM / HOT, hottest sensor, the most severe event as a sentence with its duration,
   and freshness (`polled 9s ago via SSH` / `via BMC, GPU data unavailable` / stale greyed).
3. **Workload zones** per server: one zone per current workload label, plus **Chassis cooling** (fans, CPU, board temps).
   - Zone header: idle/loaded, hottest GPU, total W.
   - GPU tile: core °C large; mem-jct, W and util % small; "usual at this load"; colour band over the range.
   - Fan tile: RPM large, usual RPM, colour band. A stuck or dead fan shows its value **bright red** (never dimmed).
   - Clicking a tile toggles it in the chart; clicking a zone header plots that zone's GPUs plus the host's fans.
4. **Detail chart** (ECharts), filling all remaining height (≥ 400 px at 1080p):
   - two Y axes (°C left, RPM right)
   - workload lanes above the plot, shaded load periods and event bands
   - drag-zoom with an inside slider; double-click to reset; maximize to fullscreen overlay
   - legend chips that wrap (never scroll), click to toggle a series
   - time axis showing weekday + HH:mm
   - default selection: all GPU cores plus all fans of the visible hosts

## 9. Configuration and deployment

`hosts.yaml` (mounted read-only):
```yaml
poll_interval_s: 15
retention_days: 30
hosts:
  - name: gpu-01
    ssh: { host: gpu-01, user: thermal, key: /run/secrets/ssh_key }
    bmc: { host: gpu-01-bmc, user: ADMIN, password_env: GPU_01_IPMI_PASSWORD }
  - name: gpu-02
    ssh: { host: gpu-02, user: thermal, key: /run/secrets/ssh_key }
    bmc: { host: gpu-02-bmc, user: ADMIN, password_env: GPU_02_IPMI_PASSWORD }
workload_labels:            # first match wins, matched against the process command line
  - { match: "(?i)llama", label: "Llama 3.3 70B" }
  - { match: "(?i)qwen",     label: "Qwen2.5 32B" }
thresholds: {}              # overrides for §6.3 defaults
steady_fans: ["(?i)pump"]   # regexes; exempt from fan_stuck
notify:
  dashboard_url: "http://dashboard.example.com:8080"
  ntfy: { enabled: true, server: "https://dashboard.example.ts.net:8095", topic: "thermal-alerts" }
```

Host prep, documented in the README: a `thermal` user with the SSH key, plus
`thermal ALL=(root) NOPASSWD: /usr/bin/ipmitool sensor` in sudoers.

`docker-compose.yml` on the dashboard host:
- one service, multi-stage image (node build → python:3.12-slim with `ipmitool`)
- port `8080`
- volume `thermal-data:/data`
- ssh key as a compose secret; BMC passwords via `.env`
- `restart: unless-stopped`, healthcheck on `/healthz`

Logs:
- Docker `json-file` with `max-size: 10m`, `max-file: 5`
- app log at `/data/logs/thermal.log`, rotated daily, **30 kept**

## 10. Phase 2 (not in v1): job context on each GPU

Goal: highlight a hot GPU and see *what it is working on*, e.g. the OpenCode session title sending requests to that model.

Design hook: a `ContextSource` interface returning intervals `{host, workload_label, start_ts, end_ts, title, source}`,
stored in a `job_context` table and joined to GPUs through the workload label. The first source would poll the
OpenCode/OpenChamber server for **busy sessions and their model/provider** (provider ids such as
`gpu-01-llama-v41-flash` and `gpu-01-qwen38-flash-next` already identify the zone) and record each busy session's title.
The UI then shows the session titles in the workload lane and in tile tooltips. The exact OpenCode API calls are
specified in the phase-2 spec. v1 only guarantees that workload labels are stable keys to join on.

## 11. Error handling

- **SSH failure or timeout**: fall back to the BMC for that poll; reconnect SSH in the background with backoff (5 s → 60 s).
- **BMC also fails**: write a `polls` row with `path=none`, keep the last values on screen but greyed, and raise `host_stale` after 3 failures.
- **Parser error on one line**: log it with the raw line, skip that sensor, keep the rest of the poll.
- **`sudo -n` denied**: log once per hour; fans come from the BMC path even though SSH works for GPUs.
- **SQLite busy**: WAL mode with a single writer task and a 5 s busy timeout.
- **A job crashes**: log it; it runs again on the next schedule; the collector is unaffected.

## 12. Testing

- **Parsers**: golden-file tests over captured `nvidia-smi` and `ipmitool sensor` output from both hosts, including `na` rows.
- **Workload labelling**: compute-apps and ps fixtures → expected labels, Unassigned and Idle.
- **Rules (§6.3)**: synthetic series for each rule, checking open, update and close behaviour plus de-duplication; baselines excluding event windows; the "learning" state.
- **Store**: series downsampling keeps min/max peaks; retention deletes exactly the rows older than 30 days.
- **API**: FastAPI TestClient against a seeded DB.
- **ntfy**: against a mock HTTP server, check headers, priority mapping, that info events never push, the 30-min rate limit, and that retries don't block the collector.
- **End-to-end**: run the collector against a fake host (local sshd container with stub `nvidia-smi` and `ipmitool` scripts) for 2 minutes and assert readings, workload and poll rows.
- **Frontend**: Vitest for formatting, unit conversion and selection logic; a Playwright screenshot at 1920×1080 asserting no vertical scroll and the chart at least 400 px tall.

## 13. Build assignment (for the implementation plan)

- Backend (collector, parsers, store, jobs, events, API): local **Llama 3.3 70B** (GPU Node 1 GPU0–3).
- Frontend and Docker/compose: local **Qwen2.5 32B** (GPU Node 1 GPU4–5).
- Claude (coordinator): plan, task review against this spec, integration.
- No OpenRouter usage.

## 14. Amendment (2026-11-23): real hardware and deployment facts

These facts come from live captures (`backend/tests/fixtures/`). Where they conflict with earlier sections, this section wins.

**GPUs**
- Both hosts have **6 GPU slots**. All are RTX PRO 6000 Blackwell Max-Q (blower cards), except one H100 PCIe in GPU Node 2 at `21:00.0`.
- On GPU Node 2, `nvidia-smi` prints `Unable to determine the device handle for GPU2: 0000:21:00.0: Unknown Error` and leaves out index 2.
  - The parser turns that line into an **unreachable GPU** `(index, bus_id)`. That GPU appears as a tile in an "Unavailable" zone.
  - New rule `gpu_unreachable` (warning, no sustain period): *"GPU Node 2 GPU2 (0000:21:00.0) is not reachable by the NVIDIA driver."*
- `temperature.memory` is `N/A` on every card. `N/A` values are skipped, so no mem-junction sensors are created; the memjct rules stay in place for cards that report it.
- `fan.speed` is the card's **own blower fan %**, stored as kind `gpu_fan_pct` and shown on every GPU tile.

**Workload labels**
- Process names are `VLLM::Worker_*`, so the label comes from the **nearest ancestor command line containing `vllm serve`**, by walking `ps -eo pid=,ppid=,args=`.
- Label rules match against that command line, e.g. `--served-model-name llama-v41-flash` → "Llama 3.3 70B".
- Current live state: GPU Node 1 GPU0–3 run Llama (DP4/EP), GPU Node 1 GPU4–5 run Qwen2.5 (TP2), GPU Node 2 GPU0, 1, 3 and 4 run Qwen2.5 (TP4), and GPU Node 2 GPU5 is idle.

**IPMI sensors (ASRock Rack style)**
- Fans are rows with unit `RPM`:
  - GPU Node 1 has CPU_FAN, CPU_OPT, W_PUMP+, USB4_FAN, M.2_FAN, VRME_HS_FAN and VRMW_HS_FAN, plus CHA_FAN1–5, which read `na`.
  - Temps are rows with unit `degrees C`: CPU Package Temp → `cpu_temp`; everything else (LAN, DIMM*, PCIE0x Temp) → `board_temp`.
  - Voltage, watts, amps and discrete rows are ignored, and so are lines that aren't `|`-separated (e.g. `Received a response with unexpected ID 0 vs. 1`).
- **Fan presence:** a fan is *present* once it has read > 0 RPM. A fan that has never been > 0 (`na`, or a constant 0 like VRME_HS_FAN) is hidden by default and never alerts. `fan_dead` applies only to present fans.
- `steady_fans` default: `["(?i)pump", "(?i)usb4", "(?i)m\\.2"]`.
- **GPU Node 2** `sudo -n ipmitool` currently fails with "interactive authentication is required".
  - The host stays live for GPUs.
  - The banner says *"Fans unavailable: ipmitool needs passwordless sudo"* until the sudoers line is added.
  - No BMC credentials are configured, so the BMC fallback stays disabled until `bmc:` is set.

**Access and deployment** (these replace §9's `thermal` user and hostnames)
- **SSH:** Tailscale SSH policy blocks the dashboard host → hosts, so the collector uses the **LAN**: GPU Node 1 `192.0.2.11` and GPU Node 2 `192.0.2.12`, user `thermal`, key `~/.config/thermal/collector_ed25519`, mounted read-only.
- **Code:** the repository itself. The dashboard host clones it, and deploying is `./deploy.sh`, which does `git pull --ff-only && docker compose up -d --build`.
- **Serving:** the app listens on host port **8099**. `tailscale serve --https=8445 → http://127.0.0.1:8099` gives the laptop link **https://dashboard.example.ts.net:8445** (tailnet only). The LAN fallback is `http://198.51.100.10:8099`.
- **Build:** the whole build is done by the local **Llama 3.3 70B** (GPU Node 1 GPU0–3), per the user. This supersedes §13.
