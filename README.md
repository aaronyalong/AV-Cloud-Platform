# AV Cloud Platform

A multi-tenant cloud platform for simulated autonomous vehicles. CMPE 281 (Cloud Technologies) team project, San José State University, Fall 2026.

**Team:** Pradeep Vuyyuru (cloud lead) · Jose Quinteros (edge) · Aaron Yalong (back end) · Ralph Tchaya (AI and UI)

## What it does

Simulated vehicles send telemetry, heartbeats, and events. The platform stores them, tracks whether each vehicle is connected, and raises an alert when a vehicle reports a collision. Fleet staff respond from a web page: they send the vehicle a pull-over or slow-down command, then resolve the alert. Each fleet (tenant) sees only its own data.

## Components

| Component | Pages | Code |
|---|---|---|
| Data and IoT data management | Vehicles (`/`) | `avdata/`, `workers/`, `api/app/routes/vehicles.py`, `commands.py`, `media.py` |
| IoT Device Manager | `/devices` | `devices.py` in `api/app/routes/`, `avdata/src/avdata/`, and `workers/src/workers/` |
| Alert tracking | `/alerts`, `/alert-simulator` | `api/app/routes/alerts.py`, `avdata/src/avdata/alerts.py` |
| System dashboard | `/dashboard`, `/statistics`, `/system-health` | `api/app/routes/dashboard.py`, `statistics.py`, `system.py`; HTML pages share the team API and databases. |

The integrated team application is started from the repository root with `make demo`. See [TEAM_HANDOFF.md](TEAM_HANDOFF.md) for the component contracts, verification, deployment update, and remaining work. The original `smartfleet-dashboard/` component is preserved as a reference; it is not required by the shared application.

## How it works

```
Vehicle simulator ──► queue ──► ingest worker ──► PostgreSQL  (vehicles, devices, commands)
        ▲                                    └──► MongoDB     (telemetry, events, alerts)
        │                                              ▲
        └────────── commands ◄── FastAPI ──────────────┘
                                    ▲
                              browser pages
```

1. **Simulator:** 8 vehicles send telemetry twice a second and a heartbeat every 10 s. Four of them (`t-acme`: veh-07, veh-09, veh-12; `t-beta`: veh-01) also report a scripted collision every 45 s. The other four only drive, so the fleet map has traffic.
2. **Ingest worker:** checks each message and stores it exactly once, using its message id. Telemetry and events go to MongoDB; heartbeats update PostgreSQL.
3. **Alerts:** a collision event raises an alert. A vehicle has at most one open alert of each type.
4. **API:** every query is limited to the caller's tenant, by PostgreSQL row-level security and a tenant-scoped MongoDB wrapper.
5. **Commands:** staff send a command from the alert. The vehicle acknowledges it about 2 s later and holds the lower speed for 25 s.

**Connectivity:** Online ≤30 s since the last heartbeat, Stale 30–90 s, Offline >90 s or after a disconnect, Never connected before the first heartbeat, Suspended if the tenant is suspended.

Everything runs on one machine. The AWS services in the team's design are replaced by local stand-ins:

| In the design | In this repo |
|---|---|
| CARLA and the edge agent | Vehicle simulator |
| AWS IoT Core and SQS | In-process queue |
| DocumentDB | MongoDB 7 |
| S3 presigned URLs | Signed links to files in `media/` |
| Cognito sign-in | A sign-in page with demo users and signed tokens, or the `X-Tenant-Id` header when signed out |

## Run it

You need [Docker](https://docs.docker.com/engine/install/) with Compose and [uv](https://docs.astral.sh/uv/getting-started/installation/). uv installs the right Python version (3.13) by itself.

```bash
make demo
```

This starts the databases, applies migrations and indexes, seeds the demo tenants, then runs the API, the simulator, and the ingest worker. Open **http://localhost:8000**. Ctrl-C stops everything; the vehicles send a disconnect and show **Offline**.

Things to try:

| Show | How |
|---|---|
| Fleet overview | Open **Dashboard**: status tiles, the fleet map, and the live alert feed. Click a vehicle on the map for its details. |
| Fleet statistics | Open **Statistics** for alert trends, UTC heatmaps, response times, and a complete tenant-scoped CSV export. |
| Service health | Open **System Health** for actual database checks, tenant inventory, and recent API measurements. |
| Alert history | In **Alert Management**, choose **All alerts and history**, select a closed alert, and review its status changes and notes. |
| Live status and telemetry | On the **Vehicles** page, click a vehicle row. The page refreshes every 2 seconds. |
| Alert to resolution | Open **Alert Management** and select a collision alert. Click **Send pull-over**: the command shows **Sent**, then **Acked**. Then click **Resolve**. |
| Manual alert | Open **Alert Simulator**, pick a vehicle and alert type, and click **Generate Alert**. |
| Sensors | Open **IoT Device Manager**, select a vehicle and a sensor, change a setting, and run diagnostics. |
| Tenant isolation | Switch the tenant picker to `t-beta`: only Beta Mobility's two vehicles are visible. |
| Lost connection | `make demo ARGS="--stop veh-09"`. veh-09 goes silent after 20 s, then shows **Stale**, then **Offline**. |
| Duplicates stored once | `make demo ARGS="--replay-duplicates 20"`. The worker's log shows `'duplicate': 20`. |
| Tests | `make test` |

## Deploy on EC2

Tested on a `t3.small` instance running Ubuntu 26.04 with 20 GiB of storage.

1. In the instance's security group, allow TCP ports 22 and 8000 from your own IPv4 address only. Sign-in has no passwords, so the security group is the only access control.
2. Connect over SSH and install the tools:
   ```bash
   sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 git make curl tmux
   sudo usermod -aG docker $USER
   curl -LsSf https://astral.sh/uv/install.sh | sh
   exit
   ```
3. Connect again, so the Docker permission takes effect, then start the demo:
   ```bash
   git clone https://github.com/aaronyalong/AV-Cloud-Platform.git
   cd AV-Cloud-Platform
   tmux new -s demo
   API_HOST=0.0.0.0 make demo
   ```
4. Open `http://<public IPv4 address>:8000`.

`API_HOST=0.0.0.0` makes the API reachable from other machines. `tmux` keeps the demo running after you disconnect: press Ctrl-b then d to detach, and run `tmux attach -t demo` to return. The public address changes each time the instance is stopped and started.

## Sign-in and roles

Open **Sign in** in the navigation (or `/login`) and pick a demo user. The page then acts as that user: the API takes the tenant and role from a signed token, the navigation shows only the pages that role may open, and the tenant picker is fixed to the user's tenant. The roles and their permissions follow the system dashboard design on the `vla_dashboard_andres` branch.

| Role | Can do |
|---|---|
| Platform admin | View everything, open any tenant, see system health. Cannot act on alerts. |
| Tenant admin | Everything within one tenant, including system health |
| Fleet operator | Respond to alerts, command vehicles, manage sensors, create test alerts, export statistics |
| Support staff | Respond to alerts and view statistics |
| AI engineer | View, create test alerts, export statistics |
| Vehicle owner | View only |

Signed out, every page works as before with the tenant picker. To make sign-in mandatory, set `AUTH_REQUIRED=true` in `.env`; a signed-out visit then goes to the sign-in page. The rules are in one table in `api/app/auth.py`. An external vehicle agent signs in as `edge-agent@example.com` through `POST /api/v1/auth/login`.

## API

All routes need a sign-in token or an `X-Tenant-Id` header (see [Sign-in and roles](#sign-in-and-roles)). Full details are at `/docs` while the API is running.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/dashboard/summary` | Status tiles and the newest open alerts |
| GET | `/api/v1/dashboard/map` | Each vehicle's last position, connectivity, and worst open alert |
| GET | `/api/v1/stats/alerts` | Alert totals, timeline, heatmap, false-alarm rate, and recorded response measurements (`from`, `to`, `bucket`, `group_by`) |
| GET | `/api/v1/stats/alerts.csv` | Stream all matching authorized alert rows as CSV |
| GET | `/api/v1/system/health` | Database probes, tenant inventory, and recent process-local API measurements |
| GET | `/api/v1/vehicles` | Vehicles with connectivity status and open alert count |
| GET | `/api/v1/telemetry` | A vehicle's telemetry |
| GET | `/api/v1/events` | A vehicle's events |
| GET | `/api/v1/media/download-url` | A 5-minute signed link to a media file |
| GET, POST | `/api/v1/alerts` | List or create alerts |
| GET, PATCH | `/api/v1/alerts/{alert_id}` | Read history or change status; optional `version` prevents lost updates, and `note` records context |
| GET, POST | `/internal/v1/vehicles/{vehicle_id}/commands` | List or send pull-over and slow-down commands. Sending returns 409 if the vehicle is offline. |
| GET, POST | `/api/v1/vehicles/{vehicle_id}/devices` | List or register sensors |
| PUT | `/api/v1/vehicles/{vehicle_id}/config` | Change a sensor's settings |
| GET | `/api/v1/vehicles/{vehicle_id}/connectivity` | Sensor connectivity |
| GET, POST | `/api/v1/vehicles/{vehicle_id}/commands` | List or send sensor maintenance commands |

The device routes also need `X-User-Role: staff` or `owner`. `owner` is read-only.

## Development

```bash
cp .env.example .env                                  # local-only passwords and URLs
docker compose up -d --wait                           # PostgreSQL 16 and MongoDB 7
uv sync --all-packages                                # Python dependencies
uv run --env-file .env alembic upgrade head           # tables and security policies
uv run --env-file .env python -m avdata.mongo         # MongoDB indexes
make test                                             # all tests should pass
uv run --env-file .env uvicorn app.main:app --reload  # API on http://localhost:8000
```

Things to know:

- **Tenant isolation:** the API connects to PostgreSQL as `av_app`, which sees only the rows of the tenant set on the current transaction. Set the tenant with `avdata.postgres.tenant_transaction`. Never connect the app as the `postgres` superuser, because superusers skip row-level security.
- **Schema changes are migrations.** Add a file under `avdata/migrations/versions/`. Every table with a `tenant_id` column needs row-level security; a test fails if it's missing.
- **Tests use separate databases** named `av_test`, rebuilt on every run, so they never touch your demo data.
- **Resetting:** `docker compose down -v` deletes all local data. You need it after changing passwords in `.env`.
- **Port conflicts:** if 5432 or 27017 is taken, change `POSTGRES_PORT` or `MONGO_PORT` in `.env`, and update the matching URLs in the same file.

## Not built yet

- **Real sign-in:** the demo users have no passwords, and signed-out callers can still name any tenant in a header unless `AUTH_REQUIRED` is set. Vehicle owners see their whole tenant, not only their own vehicle, and pages don't yet hide the buttons a role can't use (the API refuses them).
- **CARLA:** the vehicles are simulated in Python.
- **Sound-based detection:** alerts come from vehicle events or the alert simulator, not from an audio model.
- **Managed AWS services:** IoT Core, SQS, S3, Cognito, and DocumentDB are replaced by the local stand-ins above.
- **Command expiry:** a vehicle command that is never acknowledged stays **Sent**.
- **More of the dashboard design:** model registry/deployment, authenticated roles, preferences, asynchronous exports, and rollup caching remain future integration work. Statistics and service health now use the shared platform directly.
- **Measurement scope:** first API delivery is recorded when an alert enters the dashboard feed; it is not browser display latency. Health metrics cover recent requests in one API process and reset on restart.
