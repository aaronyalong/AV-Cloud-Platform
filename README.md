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
3. **Alerts:** a collision event raises an alert, and so does a hazard sound that the audio model hears in a clip a vehicle uploads (see [Audio detection](#audio-detection)). A vehicle has at most one open alert of each type.
4. **API:** every query is limited to the caller's tenant, by PostgreSQL row-level security and a tenant-scoped MongoDB wrapper.
5. **Commands:** staff send a command from the alert. The vehicle acknowledges it about 2 s later and holds the lower speed for 25 s.

**Connectivity:** Online ≤30 s since the last heartbeat, Stale 30–90 s, Offline >90 s or after a disconnect, Never connected before the first heartbeat, Suspended if the tenant is suspended.

Everything runs on one machine. The AWS services in the team's design are replaced by local stand-ins:

| In the design | In this repo |
|---|---|
| CARLA and the edge agent | Vehicle simulator |
| AWS IoT Core and SQS | In-process queue, or Amazon SQS when `QUEUE_URL` is set |
| DocumentDB | MongoDB 7 |
| S3 presigned URLs | Signed links to files in `media/`, or Amazon S3 when `MEDIA_BUCKET` is set |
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
| A scripted scenario | `uv run python -m workers.agent --scenario emergency-vehicle` in a second terminal. `carla-01` comes online, and 8 seconds later its alert appears with the scenario's name, a description, and the sound clip. See [Rehearse without CARLA](#rehearse-without-carla). |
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

## Connect CARLA or another vehicle agent

The vehicle `carla-01` in tenant `t-acme` is registered for an outside agent, such as a CARLA bridge. The simulator does not drive it, so everything shown for it comes from what the agent sends. Until it sends a heartbeat it shows as **Never connected**.

### What the agent does

1. **Sign in.** `POST /api/v1/auth/login` with `{"email": "edge-agent@example.com"}`. Send the returned token on every call as `Authorization: Bearer <token>`. It lasts 8 hours. While `AUTH_REQUIRED` is unset, the header `X-Tenant-Id: t-acme` works in its place.
2. **Send messages.** Post one message at a time to `POST /internal/v1/ingest`:
   ```bash
   curl -X POST http://<address>:8000/internal/v1/ingest \
     -H 'Authorization: Bearer <token>' -H 'Content-Type: application/json' \
     -d '{"schema":"sv.v1","msg_id":"<a new id for every message>","tenant_id":"t-acme",
          "vehicle_id":"carla-01","run_id":"carla-run-1","ts":"2026-12-02T21:30:00Z",
          "channel":"heartbeat","data":{}}'
   ```
   A reply of `202` with `"outcome"` naming the channel means it was stored. `422` means the message was malformed or the vehicle is not registered.
3. **Upload evidence.** `PUT /api/v1/media/upload?key=t-acme/<run_id>/carla-01/audio/<file>.wav` with the file as the request body (10 MiB at most). Name that key in an event's `evidence`.
4. **Obey commands.** Every second, `GET /internal/v1/vehicles/carla-01/commands?status=SENT`. Act on each one (`PULL_OVER` or `SLOW_DOWN`), then `POST /internal/v1/vehicles/carla-01/commands/<command_id>/ack` with `{"status": "ACKED"}` or `"REJECTED"`. A command not answered within 60 seconds shows as **Expired**.

| Channel | When to send | `data` |
|---|---|---|
| `heartbeat` | Every 10 s. The vehicle shows **Online** for 30 s after each one. | `{}` |
| `telemetry` | Twice a second | `speed_kmh`, `x`, `y`, `heading_deg`, `throttle` (0 to 1), `brake` (0 to 1), `steer` (-1 to 1). All seven are required. |
| `event` | When something happens | `type` and `severity` (`low`, `medium`, or `high`), plus the optional fields below |
| `disconnect` | On a clean shutdown | `{}` |

`ts` is the time of the reading in UTC, and `msg_id` must be new for every message: a repeated id is stored once. `x` and `y` are in metres, so CARLA's own coordinates can be sent as they are. To register more vehicles, add them to `EXTERNAL_FLEET` in `workers/src/workers/seed.py` and restart the demo.

### Events and the alerts they raise

There are two ways for a scenario to become an alert.

- **The vehicle says what happened.** An event of one of these types raises its alert at once: `collision`, `harsh_braking`, `glass_break`, `vehicle_alarm`, `emergency_audio`, `passenger_sound`, `animal_sound`.
- **The vehicle uploads a sound and the audio model decides.** Upload a WAV clip, then send an event of type `audio_clip` with `"evidence": {"audio": "<key>"}`. The model analyses it within a second or two and raises an alert if it hears a siren, a car horn, or breaking glass (see [Audio detection](#audio-detection)).

Optional event fields, all shown on the alert:

| Field | Shown as |
|---|---|
| `scenario` | The scenario's name, in the alert list, the dashboard feed, and the alert's details (80 characters at most) |
| `description` | The alert's text. Without it the text is "Reported by the vehicle at N km/h." An audio alert writes its own text from what the model heard. |
| `evidence` | `{"audio": "<key>"}` and `{"frame": "<key>"}` give the alert a sound player and a picture |
| `speed_kmh`, `confidence`, `model_version` | Used in the text and the details |

The message's `run_id` is shown on the alert as its simulation run. A vehicle keeps one open alert of each type, so resolve an alert before playing the same scenario again.

### Rehearse without CARLA

A stand-in agent plays named scenarios for `carla-01` through exactly the calls above. With `make demo` running:

```bash
uv run python -m workers.agent --list
uv run python -m workers.agent --scenario emergency-vehicle
uv run python -m workers.agent --scenario collision --url http://<address>:8000
```

| Scenario | What the vehicle sends | Alert |
|---|---|---|
| `collision` | A `collision` event with the sound of the impact as evidence, then stops | Collision Detected (high) |
| `emergency-vehicle` | A clip of a siren | Emergency Audio Detected (high) |
| `break-in` | A clip of breaking glass, while parked | Glass Break-in Detected (high) |
| `horn` | A clip of a car horn | Vehicle Alarm Triggered (medium) |
| `harsh-braking` | A `harsh_braking` event, braking from 45 to 8 km/h | Harsh Braking (medium) |
| `normal` | A clip of ordinary road noise | None |

The scenario happens 8 seconds in (`--lead`), and the vehicle keeps driving and answering commands for 2 minutes (`--duration`). Send it a pull-over from the alert and it stops and acknowledges. The motion and the clips are scripted, and the clips are dataset recordings: this checks the platform, it does not simulate driving.

The agent is one file, `workers/src/workers/agent.py`, and needs only the Python standard library. Its `VehicleClient` class holds every call a real bridge makes, so it can be copied next to CARLA together with the clips in `workers/src/workers/audio_clips/`.

## AWS services

Three AWS services can replace their local stand-ins. Each is switched on by one setting in `.env` and off by leaving it out, so the platform runs the same way with none, some, or all of them.

| Service | Setting | What it does |
|---|---|---|
| Amazon S3 | `MEDIA_BUCKET` | Stores sound clips and camera frames. The API hands out presigned links that expire after 5 minutes. |
| Amazon SQS | `QUEUE_URL` | Carries vehicle messages from the vehicles to the ingest worker, in batches of 10. |
| Amazon SNS | `ALERT_TOPIC_ARN` | Emails or texts the topic's subscribers once for each new high-severity alert. Without it, the notification is written to the log. |

Also set `AWS_REGION`, and optionally `DASHBOARD_URL` so a notification links to its alert. Credentials come from the EC2 instance's IAM role, never from `.env`. The pipeline logs which services it is using when it starts.

The role needs `s3:GetObject` and `s3:PutObject` on the bucket; `sqs:SendMessage`, `sqs:ReceiveMessage`, `sqs:DeleteMessage`, and `sqs:GetQueueAttributes` on the queue; and `sns:Publish` on the topic.

SQS delivers a message at least once and in no fixed order. That changes nothing here, because the ingest worker stores each message id once and orders data by its timestamp.

## Audio detection

Each demo vehicle uploads a 5-second sound clip every 40 seconds. The vehicle doesn't say what is in the clip. The audio detector, a worker that runs with the pipeline, classifies it and raises an alert for a hazard sound, with the model's confidence and the clip attached as playable evidence.

| The model hears | Alert raised | Severity |
|---|---|---|
| A siren | Emergency Audio Detected | High |
| Breaking glass | Glass Break-in Detected | High |
| A car horn | Vehicle Alarm Triggered | Medium |
| Background (engine, rain, wind and similar) | None | – |

- **Model:** logistic regression over 120 features per clip (the level, variation, and rate of change of 40 mel frequency bands). It runs with `numpy` only. The code is in `workers/src/workers/audio.py` and the worker in `workers/src/workers/detection.py`.
- **Data:** 440 clips from [ESC-50](https://github.com/karolpiczak/ESC-50): 40 each of sirens, car horns and breaking glass, and 320 background clips.
- **Accuracy:** 96.6% on the 88 clips held out from training, and 92.5% averaged over five train/test splits. The figures are stored with the model in `audio_model.json`.
- **Retrain:** `uv run python scripts/train_audio_model.py`. It downloads the clips once into `data/` (about 190 MB, not committed).
- **Limits:** a small dataset, three hazard sounds, and 5-second clips. A clip below 60% confidence raises no alert.

The nine demo clips in `workers/src/workers/audio_clips/` come from the held-out part of ESC-50 (K. J. Piczak, *ESC: Dataset for Environmental Sound Classification*, ACM Multimedia 2015), which is licensed CC BY-NC.

## Sign-in and roles

Open **Sign in** in the navigation (or `/login`) and pick a demo user. The page then acts as that user: the API takes the tenant and role from a signed token, the navigation shows only the pages that role may open, and the tenant picker is fixed to the user's tenant. The roles and their permissions follow the system dashboard design on the `vla_dashboard_andres` branch.

| Role | Can do |
|---|---|
| Platform admin | View everything, open any tenant, see system health. Cannot act on alerts. |
| Tenant admin | Everything within one tenant, including system health |
| Fleet operator | Respond to alerts, command vehicles, manage sensors, create test alerts, export statistics |
| Support staff | Respond to alerts and view statistics |
| AI engineer | View, create test alerts, export statistics |
| Vehicle owner | View only, and only the vehicles they own. The demo owner owns `veh-07`. |

Signed out, every page works as before with the tenant picker. To make sign-in mandatory, set `AUTH_REQUIRED=true` in `.env`; a signed-out visit then goes to the sign-in page. The rules are in one table in `api/app/auth.py`. An external vehicle agent signs in as `edge-agent@example.com` through `POST /api/v1/auth/login`. That account may only send vehicle data, upload clips, and read and answer its vehicle's commands.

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
| POST | `/internal/v1/vehicles/{vehicle_id}/commands/{command_id}/ack` | A vehicle agent's answer to a command |
| POST | `/internal/v1/ingest` | One message from a vehicle agent |
| PUT | `/api/v1/media/upload` | Store a sound clip or camera frame from a vehicle agent |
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

- **Real sign-in:** the demo users have no passwords, and signed-out callers can still name any tenant in a header unless `AUTH_REQUIRED` is set. Pages don't yet hide the buttons a role can't use (the API refuses them).
- **CARLA:** the eight fleet vehicles are simulated in Python. `carla-01` is registered for a CARLA bridge (see [Connect CARLA or another vehicle agent](#connect-carla-or-another-vehicle-agent)), but the bridge itself is not in this repo. The stand-in agent here scripts the vehicle's motion and plays dataset recordings.
- **Audio from the simulation:** the audio model is real, but the clips vehicles upload are dataset recordings, not sound captured in CARLA. The model is small and knows three hazard sounds.
- **Managed AWS services:** S3, SQS, and SNS can be switched on (see [AWS services](#aws-services)). IoT Core, Cognito, and DocumentDB are still replaced by the local stand-ins above.
- **More of the dashboard design:** model registry/deployment, authenticated roles, preferences, asynchronous exports, and rollup caching remain future integration work. Statistics and service health now use the shared platform directly.
- **Measurement scope:** first API delivery is recorded when an alert enters the dashboard feed; it is not browser display latency. Health metrics cover recent requests in one API process and reset on restart.
