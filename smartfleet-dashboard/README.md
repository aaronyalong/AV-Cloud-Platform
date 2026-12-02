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

## What it covers

Fleet dashboard, alerts workspace (evidence, acknowledge, assign, dispatch, resolve), statistics, system health, and model management (register, deploy, roll back). Six roles, two tenants, PostgreSQL row-level security.

## Integration status

- **Data:** the dashboard uses its own simulated fleet (tenants t01/t02, vehicles v01-v12, w01-w06), not the team's vehicles (t-acme, t-beta). There is no adapter yet.
- **Alerts:** the team stores alerts in MongoDB (`avdata`); the dashboard stores its own in PostgreSQL.
- **Sign-in:** the dashboard uses JWT roles (dev tokens locally); the team uses the `X-Tenant-Id` header.
- **CARLA:** not used. `carla_sim.py` is a Python stand-in; its `--carla HOST` option is untested.
- **AWS:** `infra/` holds an AWS CDK stack that has not been deployed. The team currently deploys to a single EC2 instance.
