> **Historical standalone component.** The team application is now the repository-root `make demo` stack. Dashboard, statistics, health, CSV export, and alert history use the shared API and databases there; see [the team handoff](../TEAM_HANDOFF.md). The standalone code below is preserved for reference and future model/authentication work. Its bridge and separate databases are not needed for the integrated demo.

# SmartFleet System Dashboard (component)

The system dashboard component: React UI, FastAPI back end, statistics worker, and a Python fleet simulator. It runs on its own data for now; see "Integration status" below.

## Run locally

Needs Docker, Node 20+, and Python 3.13. Host ports avoid the team stack (8000, 5432, 27017), so both demos can run at the same time.

| Service | Host port |
|---|---|
| Dashboard API | 8100 |
| Dashboard UI (Vite) | 5173 |
| PostgreSQL / MongoDB / S3 emulator | 5433 / 27018 / 9000 |

```bash
cd smartfleet-dashboard
docker compose up --build -d                     # API, worker, PostgreSQL, MongoDB, S3 emulator
cd frontend && npm install && npm run dev        # UI on http://localhost:5173
```

In another terminal:

```bash
cd smartfleet-dashboard/simulator
python3.13 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
python carla_sim.py --backfill 7                 # 7 days of sample history for the charts
python carla_sim.py                              # live fleet: 18 simulated vehicles
python carla_sim.py --scenario collision --vehicle v07   # one critical alert, for demos
python api_unit_demo.py                          # component unit demo: expect 38/38
```

Sign in on the local page with any demo user (for example Jordan Rivera, fleet operator).

### Show the team's vehicles and alerts (team bridge)

Start the team platform first (`make demo` in the repository root, API on port 8000), then:

```bash
cd smartfleet-dashboard/simulator && source .venv/bin/activate
python team_bridge.py --write-back
```

Every 2 s the bridge reads the team API (vehicles, latest telemetry, alerts for `t-acme` and `t-beta`) and sends them to the dashboard. Sign in as **Team operator (t-acme)** to see veh-07, veh-09 and veh-12 and their collision alerts. With `--write-back`, acknowledging, resolving or marking a false alarm on the dashboard also updates the alert on the team's `/alerts` page; a status changed on the team page moves the dashboard alert forward. Without the flag the bridge only reads. It changes no team code.

## What it covers

Fleet dashboard, alerts workspace (evidence, acknowledge, assign, dispatch, resolve), statistics, system health, and model management (register, deploy, roll back). Six roles, two tenants, PostgreSQL row-level security.

## Integration status

- **Data:** the dashboard has its own simulated fleet (tenants t01/t02, vehicles v01-v12, w01-w06). `simulator/team_bridge.py` adds the team's vehicles (t-acme, t-beta) through the team's public API.
- **Alerts:** the team stores alerts in MongoDB (`avdata`), which stays the source for team alerts. The dashboard keeps a copy in PostgreSQL, linked by `evidence.team_alert_id`, so its workflow, history and statistics work unchanged.
- **Sign-in:** the dashboard uses JWT roles (dev tokens locally); the team uses the `X-Tenant-Id` header.
- **CARLA:** not used. `carla_sim.py` is a Python stand-in; its `--carla HOST` option is untested.
- **AWS:** `infra/` holds an AWS CDK stack that has not been deployed. The team currently deploys to a single EC2 instance.
