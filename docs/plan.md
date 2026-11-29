# Thermal Dashboard Implementation Plan

> Implementation plan, kept for the design rationale and the order the pieces were built in. The steps are the original task list.

**Goal:** Ship "The One Page to Rule Them All [Thermal]": a single Docker container on the dashboard host that polls GPU Node 1 and GPU Node 2 every 15 s over SSH, stores 30 days in SQLite, detects deviations from each sensor's normal, pushes warning and critical events to ntfy, and serves a React page (mock F layout + mock E chart).

**Architecture:** Python 3.12 FastAPI app. An asyncio collector task per host, a single SQLite (WAL) writer, periodic jobs (rollup, retention, baselines) and a rules engine run in-process. A Vite/React/TypeScript/ECharts SPA is built in a Node stage and served as static files by FastAPI.

**Tech Stack:** Python 3.12, FastAPI, uvicorn, asyncssh, httpx, PyYAML, pytest, pytest-asyncio · Node 22, Vite, React 18, TypeScript, ECharts 5 (`echarts-for-react` not used; wrap `echarts` directly) · Docker Compose.

**Spec:** [`docs/design.md`](design.md). **§14 overrides earlier sections.**

## Global Constraints

- Poll interval 15 s; SSH command timeout 8 s; retention 30 days; baselines from the last 14 days, needing ≥ 6 h of samples per bucket.
- Timestamps are **integer unix seconds (UTC)** everywhere: DB, API, frontend.
- Sensor key format: `gpu{i}.core`, `gpu{i}.memjct`, `gpu{i}.fan_pct`, `gpu{i}.power`, `gpu{i}.util`, `ipmi.{NAME}` (NAME exactly as ipmitool prints it, trimmed).
- Sensor kinds: `gpu_core | gpu_memjct | gpu_fan_pct | gpu_power | gpu_util | fan_rpm | cpu_temp | board_temp`.
- Load buckets: `idle` < 10 %, `partial` 10–70 %, `full` > 70 % (GPU sensors use their own GPU's util; everything else uses the host's max GPU util).
- Severity values: `info | warning | critical`. ntfy priority: critical `5`, warning `4`; info never pushes. At most 1 push per (rule, sensor) per 30 min.
- No secrets in the repo. Secrets come from `/secrets` (mounted from `~/.config/thermal`, read-only) and `env_file`.
- The app listens on port 8080 in the container, published as host `8099`.
- All Python lives under `backend/thermal/`, tests under `backend/tests/`. Run tests with `cd backend && python -m pytest -q`.

### API contract (backend produces, frontend consumes; both must match exactly)

```
GET  /api/hosts    -> [{name, state:"live"|"bmc"|"stale"|"fans_unavailable", last_poll_ts, last_path:"ssh"|"bmc"|"none", last_error:str|null}]
GET  /api/sensors  -> [{id, host, key, kind, label, unit, gpu_index:int|null, value:float|null, ts:int|null,
                        bucket:"idle"|"partial"|"full"|null, baseline:{p05,p50,p95}|null, learning:bool,
                        present:bool, workload:str|null, open_event:{id,rule,severity}|null}]
GET  /api/series?ids=1,2&from=<ts>&to=<ts>&points=2000
                   -> {from, to, series:[{id, points:[[ts, min, max, avg], ...]}]}
GET  /api/summary?from=<ts>&to=<ts>&bins=300
                   -> {from, to, sensors:[{id, min, avg, max, over_threshold_s, band:[float|null] (len == bins)}]}
GET  /api/workloads?from=<ts>&to=<ts> -> [{host, gpu_index, label, start_ts, end_ts:int|null}]
GET  /api/unreachable -> [{host, gpu_index, bus_id, since_ts}]
GET  /api/events?from=<ts>&to=<ts>&open=0|1 -> [{id, host, sensor_id:int|null, rule, severity, message, start_ts, end_ts:int|null, last_value:float|null, acked_at:int|null}]
POST /api/events/{id}/ack -> {ok:true}
GET  /healthz      -> 200 {"ok":true} if every host task looped within 60 s, else 503
```
`over_threshold_s` thresholds: temps > 80 °C; fans > 2400 RPM.

## Review Focus

1. **Partial `nvidia-smi` output** (the GPU Node 2 GPU2 error line mixed into the CSV) must not drop the other GPUs. Pinned in Task 2.
2. **Fans that never spin** (`na`, constant 0) must never raise `fan_dead`. Only fans that were once > 0 can. Pinned in Task 5.
3. **Host unreachable mid-run:** stale state after 3 failures, last values kept, collector loop keeps running, and SSH reconnects. Pinned in Task 4.
4. **Empty database at first start:** every endpoint returns empty lists or nulls (no 500), and the page shows "learning". Pinned in Tasks 6 and 8.
5. **7-day range performance:** `/api/series` for ~60 sensors × 7 d returns ≤ `points` buckets per series in < 1 s (uses `rollup_1m`). Pinned in Task 3.

---

## Part A: backend (Tasks 1–7)

### Task 1: Project skeleton and config

**Files:** Create `backend/pyproject.toml`, `backend/thermal/__init__.py`, `backend/thermal/config.py`, `config/hosts.yaml`, `backend/tests/test_config.py`

**Interfaces:**
- Produces: `load_config(path: str) -> Config`. `Config` is a dataclass with `poll_interval_s:int=15`, `retention_days:int=30`, `hosts:list[HostCfg]`, `workload_labels:list[LabelRule]`, `steady_fans:list[str]`, `thresholds:dict`, `notify:NotifyCfg`, `db_path:str="/data/thermal.db"`.
  - `HostCfg(name, ssh_host, ssh_user, ssh_key, bmc:BmcCfg|None)`
  - `LabelRule(match:str, label:str)`
  - `NotifyCfg(dashboard_url:str, ntfy_enabled:bool, ntfy_url:str, ntfy_topic:str, ntfy_token:str)`, where the token is read from env `NTFY_TOKEN` and `__repr__` masks it as `***`.
  - Environment variables `NTFY_URL` and `NTFY_TOPIC` override the YAML values.

- [ ] Step 1: Write `config/hosts.yaml` with the real values from spec §14:
  - gpu-01 `192.0.2.11`, gpu-02 `192.0.2.12`, user `thermal`, key `/secrets/collector_ed25519`, `bmc: null`
  - labels `(?i)served-model-name\s+llama` → `Llama 3.3 70B` and `(?i)served-model-name\s+qwen` → `Qwen2.5 32B`
  - `steady_fans: ["(?i)pump","(?i)usb4","(?i)m\\.2"]`
  - ntfy server `https://dashboard.example.ts.net:8095`, topic `thermal-alerts`, dashboard_url `https://dashboard.example.ts.net:8445`
- [ ] Step 2: Write tests:
  - `test_loads_repo_hosts_yaml` asserts 2 hosts with names `gpu-01` and `gpu-02`
  - `test_token_masked_in_repr` asserts `"***" in repr(cfg.notify)` and the token is not in it
- [ ] Step 3: Implement. Run `python -m pytest -q tests/test_config.py`; expect PASS.
- [ ] Step 4: Commit `feat(backend): config loading`.

### Task 2: Parsers (pure functions, golden files)

**Files:** Create `backend/thermal/parsers/{__init__,nvidia,ipmi,workload}.py`, `backend/tests/test_parsers.py`. Use the existing fixtures in `backend/tests/fixtures/`.

**Interfaces:**
- Produces:
  - `Reading(key:str, kind:str, label:str, unit:str, value:float|None, gpu_index:int|None)`
  - `parse_nvidia_gpus(text) -> tuple[list[Reading], list[GpuInfo], list[Unreachable]]`, with `GpuInfo(index:int, uuid:str, name:str)` and `Unreachable(index:int, bus_id:str)`
  - `parse_ipmi(text) -> list[Reading]`
  - `parse_compute_apps(text) -> dict[str, list[int]]` (uuid → pids)
  - `label_gpus(gpus:list[GpuInfo], apps:dict[str,list[int]], ps_text:str, rules:list[LabelRule]) -> dict[int, str]` (gpu_index → label, or `"Unassigned"`, or `"Idle"`)

- [ ] Step 1: Write the tests:
  - `test_gpu-01_gpus`: 6 GpuInfo; `gpu0.core == 70.0`; no `memjct` reading (N/A is skipped); `gpu0.fan_pct == 49.0`; `gpu0.power == 85.26`; `gpu0.util == 0.0`
  - `test_gpu-02_partial`: 5 GPUs with indices `[0,1,3,4,5]`; `unreachable == [Unreachable(2, "0000:21:00.0")]`
  - `test_ipmi_gpu-01`:
    - fan readings include `ipmi.CPU_FAN == 2400.0` and `ipmi.W_PUMP+ == 3240.0`
    - `ipmi.CHA_FAN1` value is `None`, kind `fan_rpm`
    - `ipmi.CPU Package Temp` kind `cpu_temp`, value 73.0
    - `ipmi.PCIE03 Temp` kind `board_temp`
    - no Volts, Watts, Amps or discrete rows
    - the `Received a response…` line is ignored
  - `test_ipmi_sudo_error`: `parse_ipmi("sudo: interactive authentication is required\n") == []`
  - `test_labels_gpu-01`: `{0..3: "Llama 3.3 70B", 4..5: "Qwen2.5 32B"}`
  - `test_labels_gpu-02`: `{0,1,3,4: "Qwen2.5 32B", 5: "Idle"}`
  - `test_label_unassigned`: a pid whose ancestors match no rule gives `"Unassigned"`
- [ ] Step 2: Run; expect FAIL (import errors).
- [ ] Step 3: Implement.
  - nvidia: split lines; parse lines matching the CSV shape; turn lines matching `Unable to determine the device handle for GPU(\d+): ([0-9a-fA-F:.]+)` into `Unreachable`; ignore anything else.
  - ipmi: keep only rows with ≥ 3 `|` columns whose unit is `RPM` or `degrees C`.
  - workload: build a pid → (ppid, args) map from `ps -eo pid=,ppid=,args=` and walk up at most 10 levels to the first args containing `vllm serve`; apply the rules in order to that line.
- [ ] Step 4: Run; expect PASS. Commit `feat(backend): nvidia/ipmi/workload parsers`.

### Task 3: Store (schema, writes, downsampled reads, rollup, retention)

**Files:** Create `backend/thermal/store.py`, `backend/tests/test_store.py`

**Interfaces:**
- Produces: `Store(path)` with:
  - `upsert_sensor(host, r:Reading, ts) -> int`
  - `write_readings(host, ts, readings:list[Reading]) -> None` (skips `value is None` but still updates `last_seen`; sets `sensors.present=1` the first time a `fan_rpm` value > 0)
  - `record_poll(host, ts, path, ok, duration_ms, error)`
  - `set_workloads(host, ts, labels:dict[int,str])` (closes the old interval and opens a new one only when the label changes)
  - `set_unreachable(host, ts, items:list[Unreachable])`
  - `series(ids, frm, to, points) -> dict[int, list[tuple[int,float,float,float]]]`
  - `summary(frm, to, bins) -> list[dict]`
  - `latest() -> list[dict]`
  - `rollup(now)`
  - `retention(now, days)`
  - event CRUD: `open_event(...)->int`, `update_event(id, value, ts)`, `close_event(id, ts)`, `open_events()`, `events(frm,to,open_only)`, `ack(id, ts)`
  - `baselines_get(sensor_id)->dict[str,dict]`, `baselines_put(sensor_id, bucket, n, p05, p50, p95, ts)`
  - Schema as spec §5, plus `sensors.present INTEGER DEFAULT 0` and a `bucket TEXT` column on `readings` (the bucket at write time; needed for baselines).
  - Table `unreachable(host, gpu_index, bus_id, since_ts, PRIMARY KEY(host,gpu_index))`.
- `series` uses `readings` when `to-frm ≤ 12 h`, otherwise `rollup_1m`. Bucket width = `ceil((to-frm)/points)`; it returns (bucket_start, min, max, avg).

- [ ] Step 1: Write the tests:
  - `test_series_preserves_peak`: 10,000 raw points with a single spike of 99; `series(points=100)` has max 99 and ≤ 100 rows
  - `test_retention_deletes_only_old`
  - `test_workload_interval_only_on_change`: the same labels 3× give 1 row per GPU; a change closes the old row
  - `test_fan_present_flag`: a fan that always reads 0 gives `present == 0`; reading 500 once makes it 1 permanently
  - `test_empty_db_endpoints_data`: `latest()==[]`, `series([],..)=={}`
  - `test_7d_series_fast`: 60 sensors × 7 d of 1-min rollups; `series` with points=2000 takes < 1.0 s
- [ ] Step 2: Implement with stdlib `sqlite3`: WAL, `busy_timeout=5000`, one connection owned by the store (writes come only from the collector/jobs event loop; the API uses a separate read-only connection per request).
- [ ] Step 3: Run; expect PASS. Commit `feat(backend): sqlite store`.

### Task 4: Sources and collector

**Files:** Create `backend/thermal/sources.py`, `backend/thermal/collector.py`, `backend/tests/test_collector.py`

**Interfaces:**
- Consumes: Tasks 1–3.
- Produces:
  - `class SshSource(host:HostCfg)` with `async run(cmd:str, timeout=8) -> tuple[int,str,str]`. It keeps a persistent asyncssh connection, reconnects with backoff 5→60 s, and uses `known_hosts=None` (LAN-only, documented).
  - `async poll_host(host:HostCfg, src, store, cfg, now:int) -> PollResult`
  - `async run_collector(cfg, store, on_poll:Callable[[str,int],Awaitable])` loops forever, aligned to multiples of 15 s.
  - Host state is derived from `polls`:
    - `stale` = last 3 polls not ok
    - `fans_unavailable` = SSH ok but the ipmi output had 0 fan rows or contained `sudo:`
    - `bmc` = last path was bmc
    - otherwise `live`
- The single SSH exec runs:
  ```
  nvidia-smi --query-gpu=index,uuid,name,temperature.gpu,temperature.memory,fan.speed,power.draw,utilization.gpu --format=csv,noheader,nounits 2>&1; echo '@@APPS'; nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory --format=csv,noheader,nounits 2>&1; echo '@@PS'; ps -eo pid=,ppid=,args= | cut -c1-400; echo '@@IPMI'; sudo -n ipmitool sensor 2>&1
  ```
  Split the output on the `@@` markers. Each reading's bucket is computed at write time.
- [ ] Step 1: Write the tests with a `FakeSource` that returns the fixture texts joined by the markers:
  - `test_poll_writes_readings_and_workloads` (gpu-01: 6 GPUs × 4 readings + fans + temps)
  - `test_gpu-02_fans_unavailable_state`
  - `test_three_failures_go_stale_and_loop_continues` (a FakeSource that raises; the 4th call succeeds and the state returns to `live`)
- [ ] Step 2: Implement; run; PASS. Commit `feat(backend): ssh collector`.

### Task 5: Baselines, rules engine, ntfy

**Files:** Create `backend/thermal/baseline.py`, `backend/thermal/rules.py`, `backend/thermal/notify.py`, `backend/tests/test_rules.py`, `backend/tests/test_notify.py`

**Interfaces:**
- Produces:
  - `recompute_baselines(store, now)` (14 d, excludes minutes inside warning/critical events, requires n ≥ 1440 samples of 15 s, i.e. 6 h)
  - `evaluate(store, cfg, host, now) -> list[EventChange]`, with `EventChange(kind:"open"|"close", event:dict)`
  - `class Ntfy(cfg.notify, transport=None)` with `async send(change)`, which sends with: HTTPS only, no redirects, Bearer token, `Title` latin-1 encoded, `Click: {dashboard_url}/?event={id}`, retry 3× on 429/5xx/network errors, disabled after 401/403.
- Rules: exactly spec §6.3 plus `gpu_unreachable` (§14), with sustain 10 min and close after 5 min clear. Plus:
  - `fan_dead` only if `present`
  - `fan_stuck` skips `steady_fans`
  - `*_vs_normal` rules skip a bucket that is still learning
  - messages follow spec §6.3, e.g. `"GPU4 (Qwen2.5 32B) is running 85 °C at full load. Its usual full-load temperature is 72 °C (14-day median)."`
- [ ] Step 1: Write the tests on synthetic series:
  - `test_fan_dead_only_when_present`
  - `test_fan_stuck_ignores_pump`
  - `test_gpu_hot_vs_normal_opens_after_10min_and_closes_after_5min_clear`
  - `test_no_duplicate_open_event`
  - `test_learning_bucket_no_deviation_event`
  - `test_gpu_unreachable_opens_immediately`
  - `test_baseline_excludes_event_minutes`
  - ntfy: `test_headers_and_priority` (via `httpx.MockTransport`), `test_info_never_pushes`, `test_rate_limit_30min`, `test_401_disables`
- [ ] Step 2: Implement; run; PASS. Commit `feat(backend): baselines, rules, ntfy`.

### Task 6: API and app entrypoint

**Files:** Create `backend/thermal/api.py`, `backend/thermal/main.py`, `backend/tests/test_api.py`

**Interfaces:**
- Consumes: everything above.
- Produces: the FastAPI `app` implementing the **API contract** above exactly.
  - The startup lifespan launches `run_collector`, plus a jobs loop (rollup every 60 s, retention and baselines every 3600 s), and calls `evaluate` and `Ntfy.send` after each poll.
  - Serves `frontend/dist` (path from env `STATIC_DIR`, default `/app/static`) at `/` with an SPA fallback.
  - App logging uses `TimedRotatingFileHandler('/data/logs/thermal.log', when='midnight', backupCount=30)` plus stdout.
  - `python -m thermal.main` runs uvicorn on `0.0.0.0:8080`.
- [ ] Step 1: Write the tests with TestClient on a seeded temp DB, with the collector disabled via env `THERMAL_DISABLE_COLLECTOR=1`:
  - `test_empty_db_all_endpoints_200`
  - `test_series_shape`
  - `test_sensors_shape_has_baseline_and_workload`
  - `test_ack`
- [ ] Step 2: Implement; run the whole backend suite; PASS. Commit `feat(backend): api + entrypoint`.

### Task 7: Docker and deploy

**Files:** Create `Dockerfile`, `docker-compose.yml`, `deploy.sh`, `.dockerignore`, `README.md`

- Dockerfile stages:
  - `node:22-slim` builds `frontend` (`npm ci && npm run build`)
  - `python:3.12-slim` does `apt-get install -y --no-install-recommends ipmitool openssh-client`, `pip install ./backend`, and copies `frontend/dist` to `/app/static`
  - `CMD ["python","-m","thermal.main"]`
- compose service `thermal`:
  - `build: .`, `ports: ["8099:8080"]`, `restart: unless-stopped`
  - volumes: `thermal-data:/data`, `${HOME}/.config/thermal:/secrets:ro`, `./config/hosts.yaml:/app/config/hosts.yaml:ro`
  - `env_file: ${HOME}/.config/thermal/ntfy.env`, `environment: THERMAL_CONFIG=/app/config/hosts.yaml`
  - healthcheck: `python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')"`
  - `logging: {driver: json-file, options: {max-size: 10m, max-file: "5"}}`
- `deploy.sh`: `set -euo pipefail; cd "$(dirname "$0")"; git pull --ff-only; docker compose up -d --build; docker compose ps`
- The container runs as root so it can read the 0600 key mounted from the host; this is documented in the README.
- [ ] Step 1: `docker compose build` succeeds on the dashboard host (done by the coordinator).
- [ ] Step 2: Commit `chore: docker + deploy`.

## Part B: frontend (Tasks 8–9), built against the API contract

### Task 8: Data layer and layout

**Files:** Create `frontend/` (Vite React TS): `package.json`, `vite.config.ts` (dev proxy `/api` → `http://localhost:8080`), `src/api.ts`, `src/types.ts`, `src/zones.ts`, `src/format.ts`, `src/App.tsx`, `src/components/{Header,Banner,Zone,GpuTile,FanTile,ColorBand}.tsx`, `src/styles.css`, `src/__tests__/zones.test.ts`, `src/__tests__/format.test.ts`

**Interfaces:**
- `types.ts` mirrors the API contract.
- `buildZones(sensors, unreachable) -> Zone[]` per host:
  - one zone per distinct GPU `workload` label (in order Llama, Qwen, Unassigned, Idle)
  - then `Unavailable` (unreachable GPUs)
  - then `Chassis cooling` (present fans + cpu_temp + board_temp)
- `fmtTemp(c, unit:"C"|"F")`, `fmtRpm`, `fmtDuration(s)`.
- Polling: `/api/hosts`, `/api/sensors` and `/api/events?open=1` every 15 s; `/api/summary` and `/api/series` on range or selection change and every 60 s.
- Visual language follows the chosen mock (colours, tile anatomy, zone headers, banners) with the fixes from spec §8:
  - a stuck or dead fan's value shows bright red
  - a learning badge appears when `learning`
  - "usual at this load: X" comes from `baseline.p50`
- [ ] Step 1: Tests: `zones.test.ts` (GPU Node 2 fixture-like sensors → zones `[Qwen2.5 32B, Idle, Unavailable, Chassis cooling]`); `format.test.ts` (`fmtTemp(85,"F")=="185 °F"`, `fmtDuration(19800)=="5h 30m"`).
- [ ] Step 2: Implement. `npm run build` succeeds; `npx vitest run` passes. Commit `feat(frontend): zones, tiles, banners`.

### Task 9: Detail chart, notifications, URL state

**Files:** Create `src/components/{DetailChart,Toasts,NotificationPanel}.tsx`, `src/selection.ts`, `src/__tests__/selection.test.ts`

- DetailChart (ECharts, mock E style):
  - two y-axes (°C left, RPM right)
  - workload lanes as `markArea` bands per GPU group, event windows as red `markArea`
  - `dataZoom` inside plus a slider; double-click resets; a maximize button toggles a fullscreen overlay
  - legend chips wrap, never scroll; `axisPointer` crosshair; x labels `ddd HH:mm`
  - lines for min/max envelope are optional, avg is required
  - default selection: all `gpu_core` + all present `fan_rpm` for visible hosts
  - it fills the remaining viewport height, min 400 px
- Selection (`selection.ts`): clicking a tile toggles its sensor id; clicking a zone header sets the selection to that zone's GPU cores plus the host's present fans.
- Toasts: show events newer than `localStorage.lastSeenEventId`; critical toasts stay until dismissed, the rest fade after 20 s; max 5 then "+N more".
- NotificationPanel: a bell with a count of open events in the header, plus ack.
- URL params: `?event=<id>` opens with the chart zoomed to that event's window and its sensor selected; `?view=gpu-01|gpu-02|both`; `?range=72h|7d|...` (default 72h).
- [ ] Step 1: Tests: `selection.test.ts` (toggle; zone header selection contents; default selection).
- [ ] Step 2: Implement. `npm run build` and `npx vitest run` pass. Commit `feat(frontend): detail chart, toasts, notifications`.

## Coordinator steps (not delegated)

- [ ] C1: Review each task's diff against spec and plan; run the backend and frontend tests locally.
- [ ] C2: On the dashboard host: `cd ~/compute-health-monitoring && ./deploy.sh`; check `curl localhost:8099/healthz` returns 200 and `/api/sensors` contains both hosts.
- [ ] C3: `sudo tailscale serve --bg --https=8445 http://127.0.0.1:8099`; open https://dashboard.example.ts.net:8445 and take a screenshot at 1920×1080.
- [ ] C4: Give the user the link plus the GPU Node 2 sudoers one-liner.

### Task 10: Layout B ("rack strip") rework

Approved by the user on 2026-11-23 after live content (6+5 GPUs, 5+5 fans, about 17 board sensors per host) overflowed the tile layout. This supersedes the Task 8 zone/tile presentation; the data layer (api.ts, types.ts, zones.ts grouping, selection.ts, DetailChart, Toasts, NotificationPanel) is kept.

**Files:**
- Create `frontend/src/components/{ServerBand,GpuCell,FanGauge,HeatGrid}.tsx` and `frontend/src/__tests__/layout.test.tsx`.
- Modify `App.tsx` and `styles.css`.
- Delete `Zone.tsx`, `GpuTile.tsx` and `FanTile.tsx`, plus any tests that only cover them.

**Interfaces:**
- `<ServerBand host={HostZones} hostInfo={Host} sensors summary openEvents apiError onToggle(id) onGroup(ids) selected:Set<number> />`, fixed height 120 px, 4 sections in a grid `120px | 1fr | 250px | 230px`:
  1. **Status:** name, OK/WARM/HOT badge, hottest sensor, the most severe open event as one truncated line, freshness.
  2. **GPU cells:** grouped by workload label using `buildZones()` order, including the Unavailable group. Each group has a small uppercase label (click = `onGroup` with that group's GPU cores plus the host's present fans) and a row of `GpuCell`s.
  3. **Chassis fans:** one `FanGauge` row each (name · bar scaled to 0–5000 RPM · value). Only present fans.
  4. **CPU + board:** `HeatGrid` of small coloured squares, 8 columns with more rows as needed, value inside and name in `title`. Below the grid, the hottest board sensor is labelled in text, e.g. "PCIE03 79°".
- `GpuCell`: large core °C (severity colour), a 3 px top border in the severity colour, a small line `GPUn · W · util%`, and `title` = "usual at this load: X °C · blower Y%". Selected cells get an outline; click = `onToggle(core sensor id)`.
- `FanGauge`: the row is red when the fan is faulted (rules fan_dead/fan_stuck, or present with value 0), with a STUCK/DEAD badge; null value shows "—". Click = toggle.
- Bands never grow: cells flex narrower; the heat grid adds rows inside a fixed-height scroll-free box (cells shrink to fit up to 32 sensors).
- Page grid: header 30 px · band · band · chart `1fr`. The chart legend is a single row with `overflow-x:auto` plus a "+N hidden" count, and never wraps.
- `?view=gpu-01|gpu-02` shows only that band, and the chart gains the height.

- [ ] Step 1: Tests in `layout.test.tsx` (jsdom), with sensors mirroring the live counts (gpu-01: 6 GPUs, 5 present fans + 2 never-present fans, cpu_temp + 17 board_temp; gpu-02: 5 GPUs, 5 present fans + 4 non-present, cpu_temp + 17 board_temp):
  - each ServerBand renders exactly its GPU cells and present fans, and the HeatGrid has 18 cells
  - non-present fans are absent
  - a fan_stuck event makes its FanGauge red with STUCK
  - an unreachable GPU appears in the Unavailable group
  - clicking a group label calls onGroup with core ids plus fan ids
- [ ] Step 2: Implement and delete the old components. `npx vitest run` and `npm run build` pass.
- [ ] Step 3: Headless check at 1920×1080 with `?mock=1` (update mockData to the live counts above): no vertical scroll; the two bands don't overlap each other or the chart; chart height ≥ 550 px. Record the numbers in the report (don't commit Playwright).
- [ ] Step 4: Commit `feat(frontend): rack-strip layout (B)`.

### Task 11a: Extended nvidia-smi telemetry (backend)

Approved 2026-11-23: the user wants per-GPU model, temps, load and nvidia-smi detail to dominate the page. Real captures: `backend/tests/fixtures/{gpu-01,gpu-02}.nvidia_gpu_v2.txt`.

**Files:** Modify `backend/thermal/collector.py` (query string), `backend/thermal/parsers/nvidia.py`, `backend/thermal/store.py` (gpu_info table + methods), `backend/thermal/api.py` (new endpoint); tests in `backend/tests/test_parsers.py`, `test_store.py`, `test_api.py`, `test_collector.py`.

**Interfaces:**
- nvidia-smi query (exact, in this order): `index,uuid,name,pstate,temperature.gpu,temperature.gpu.tlimit,temperature.memory,fan.speed,power.draw,power.limit,utilization.gpu,utilization.memory,memory.used,memory.total,clocks.sm,clocks.max.sm,clocks_event_reasons.active,pcie.link.gen.current,pcie.link.width.current`, plus `--format=csv,noheader,nounits`. Keep the "Unable to determine the device handle" → Unreachable handling.
- New time-series readings, in addition to the existing `core`, `memjct`, `fan_pct`, `power` and `util`:

  | key | kind | unit | label |
  |---|---|---|---|
  | `gpu{i}.tlimit` | `gpu_tlimit` | `°C` | "GPU{i} to slowdown" |
  | `gpu{i}.mem_util` | `gpu_mem_util` | `%` | — |
  | `gpu{i}.vram_used` | `gpu_vram` | `MiB` | — |
  | `gpu{i}.sm_clock` | `gpu_sm_clock` | `MHz` | — |

  `N/A` → skipped.
- `parse_nvidia_gpus` returns `(readings, gpus, unreachable)`. `GpuInfo` gains `pstate:str|None`, `power_limit_w:float|None`, `vram_total_mib:float|None`, `sm_clock_max_mhz:float|None`, `throttle_mask:int|None` (parsed from hex), `pcie_gen:int|None` and `pcie_width:int|None`.
- Store: table `gpu_info(host, gpu_index, uuid, name, pstate, power_limit_w, vram_total_mib, sm_clock_max_mhz, throttle_mask, pcie_gen, pcie_width, updated_ts, PRIMARY KEY(host,gpu_index))`. `set_gpu_info(host, ts, gpus)` upserts one row per GPU each poll; `gpu_info() -> list[dict]`. Locking via `_write()`.
- `decode_throttle(mask:int) -> list[str]` in parsers/nvidia.py, with bits:
  - `0x4` → "PWR CAP"
  - `0x8` → "HW SLOWDOWN"
  - `0x20` → "SW THERMAL"
  - `0x40` → "HW THERMAL"
  - `0x80` → "PWR BRAKE"
  - `0x1` (idle) and others are ignored.
- API: `GET /api/gpus` → `[{host, gpu_index, uuid, name, pstate, power_limit_w, vram_total_mib, sm_clock_max_mhz, throttle_mask, throttle:[str], pcie_gen, pcie_width, updated_ts}]`, empty list on an empty DB. Unknown kinds in `/api/sensors` are fine (the contract is open).
- [ ] Tests:
  - `test_gpu-01_gpus_v2`: gpu4 tlimit 17, vram_used 91366, sm_clock 2287, mem_util 50; GpuInfo gpu4 throttle_mask 4, pcie 5×16, pstate "P1"; gpu5 pcie_width 8.
  - `test_gpu-02_v2_idle`: P8, throttle_mask 0.
  - `test_decode_throttle`: 0x4 → ["PWR CAP"]; 0x64 → ["PWR CAP","SW THERMAL","HW THERMAL"]; 0x1 → [].
  - `test_gpu_info_upsert`.
  - `test_api_gpus_shape_and_empty`.
  - The collector test uses the v2 fixtures.
- [ ] Commit `feat(backend): extended nvidia-smi telemetry + /api/gpus`.

### Task 11b: GPU table layout (frontend)

Replaces each band's GPU-cell section with a per-server GPU table (the approved mock). Chart shrinks.

**Files:** Create `frontend/src/components/{ServerPanel,GpuTable,FanTable}.tsx` and `frontend/src/__tests__/gputable.test.tsx`. Modify `App.tsx`, `api.ts`, `types.ts` (add `GpuInfo` + `fetchGpus()` for `/api/gpus` per Task 11a), `mockData.ts` and `styles.css`. Delete `ServerBand.tsx`, `GpuCell.tsx`, `FanGauge.tsx` and their now-dead CSS (keep `HeatGrid` only if used).

**Layout at 1920×1080, no vertical scroll:**
- Header 30 px.
- Per server, a `ServerPanel`:
  - **Header line:** name, status pill, "6 × RTX PRO 6000 Blackwell Max-Q" (from gpus[].name, trimmed of "NVIDIA " and "Workstation Edition"), total W of the summed power cap, "N held by power cap" when any GPU has PWR CAP, the most severe open event (truncated), and freshness.
  - **Body grid** `1fr 340px`: the `GpuTable` and, on the right, the `FanTable` plus one line "CPU X° · hottest board: A 79° · B 76° · C 75°" (top 3 board temps).
  - Panel height = content (one table row per GPU, row height 26 px).
- Detail chart: fixed **260 px** (min 220), with Maximize unchanged.

**GpuTable columns, in this order:**
1. GPU (bold "GPU0")
2. MODEL: workload label pill, shown only on the first row of a run, "〃" after
3. CORE °C: 20 px bold, severity colour; title "usual at this load: X °C"
4. TO SLOWDOWN: bar + "12°", from `gpu_tlimit`; red < 10, amber < 20
5. BLOWER: bar + %
6. POWER / CAP: bar + "241 / 250 W", from gpus[].power_limit_w
7. GPU · MEM LOAD: bar(util) + "100% · 35%"
8. VRAM: bar + "95.2 / 97.9 GB", where GB = MiB / 1000, 1 decimal
9. SM CLOCK: bar + "1987 / 3090"
10. HELD BACK BY: badges from throttle[], with PWR CAP amber and any THERMAL/SLOWDOWN/BRAKE red; "none" green chip when empty
11. PCIe: "5×16", amber when width < 16 while pstate is P0/P1 (an idle link downshift is normal)
12. P: pstate
13. 72 h: a ColorBand strip from the summary band of the core sensor

**Row behaviour:**
- Click a row to toggle its core sensor in the chart; selected rows are outlined.
- A row with an open event gets a severity left border.
- Unreachable GPUs render a row "GPUn · unreachable since HH:MM · bus 0000:21:00.0" spanning the columns.
- Frozen or apiError rows are dimmed.
- Learning state: a "LEARN" tag in the CORE cell.

**FanTable:** present fans only. Columns: FAN · RPM (bar 0–5000 + value, red with a STUCK/DEAD badge on fault via `isFanFault`) · 72h MIN–MAX (from summary). Click toggles.

- [ ] Tests (`gputable.test.tsx`, jsdom, mock data mirroring the v2 fixtures):
  - GPU Node 1 renders 6 rows with "PWR CAP" on each loaded GPU.
  - GPU5 shows the amber "5×8".
  - Idle GPU Node 2 rows show "none" and P8 with no amber PCIe (gen 1 while idle).
  - VRAM text "91.4 / 97.9 GB".
  - Row click toggles.
  - An unreachable row renders.
  - FanTable min–max from summary.
- [ ] Headless 1920×1080 `?mock=1`: no vertical scroll, both panels fully visible, chart ≥ 220 px; record the numbers.
- [ ] Commit `feat(frontend): per-GPU nvidia-smi table layout`.
