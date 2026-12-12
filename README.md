# AV Cloud Platform

A multi-tenant cloud platform for simulated autonomous vehicles. Vehicles send telemetry, heartbeats, events, and sound clips. The platform stores them, tracks whether each vehicle is connected, and raises an alert when a vehicle reports a hazard or the audio model hears one. Fleet staff review the alert's text and sound on a web dashboard, send the vehicle a command, and resolve it. Each fleet (tenant) sees only its own data.

CMPE 281 (Cloud Technologies) team project, San José State University, Fall 2026.

| | |
|---|---|
| Pradeep Vuyyuru | Cloud and IoT device management |
| Jose Quinteros | Edge and system dashboard |
| Aaron Yalong | Back end and data management |
| Ralph Enzo Djantio Tchaya | AI and alert tracking |

![The fleet dashboard with one open alert raised by a scenario](report/screenshots/dashboard.png)

## What is in this repository

| Item | Where |
|---|---|
| Final report, IEEE format | [report/AV_Cloud_Platform_IEEE_Report.pdf](report/AV_Cloud_Platform_IEEE_Report.pdf) |
| Diagrams from the report, as PlantUML sources and images | [report/diagrams/](report/diagrams/) |
| Slides from the 12/02 team presentation | [report/Team_Presentation_2026-12-02.pptx](report/Team_Presentation_2026-12-02.pptx) |
| Programs | `api/`, `avdata/`, `workers/`, `scripts/` |
| How to run the demo, step by step | [DEMO_RUNBOOK.md](DEMO_RUNBOOK.md), and [scripts/carla/README.md](scripts/carla/README.md) for CARLA |
| Demo videos | Submitted with the project package; too large to keep here |

### Where each part of the report is in the code

| Report section | Code |
|---|---|
| III. Infrastructure and components | `compose.yaml`, `scripts/demo.sh`, `api/app/main.py`, `workers/src/workers/pipeline.py` |
| IV. Simulator and connectivity | `workers/src/workers/simulator.py`, `avdata/src/avdata/connectivity.py` |
| V. SQL database design | `avdata/migrations/versions/`, `avdata/src/avdata/postgres.py`, `db/init/01-roles.sh` |
| V. NoSQL database design | `avdata/src/avdata/mongo.py`, `avdata/src/avdata/models.py` |
| VI. Data and IoT data management | `avdata/src/avdata/ingest.py`, `messages.py`, `media.py`; `api/app/routes/vehicles.py`, `commands.py`, `media.py`, `ingest.py` |
| VI. IoT device manager | `devices.py` in `api/app/routes/`, `avdata/src/avdata/`, and `workers/src/workers/` |
| VI. Alert tracking and audio AI | `avdata/src/avdata/alerts.py`; `workers/src/workers/audio.py`, `detection.py`, `notify.py`; `api/app/routes/alerts.py`, `models.py` |
| VI. Dashboard, statistics, and roles | `api/app/routes/dashboard.py`, `statistics.py`, `system.py`; `api/app/auth.py` |
| VI. Scalability and load balancing | `workers/src/workers/queue.py`, `sqs.py`; the AWS design in `smartfleet-dashboard/infra/` is a blueprint and is not deployed |
| VII. GUI | `api/app/static/` |
| VIII. Edge station | `scripts/carla/`, `workers/src/workers/agent.py` |
| IX. Application examples | [DEMO_RUNBOOK.md](DEMO_RUNBOOK.md); the scenarios in `workers/src/workers/agent.py` and `scripts/carla/scenes.py` |
| X. Performance evaluation | `scripts/measure.py`, `scripts/train_audio_model.py`, and the tests under `*/tests/` |

`smartfleet-dashboard/` is the original standalone dashboard component, kept for reference. Nothing in the running application uses it.

## Run it

You need [Docker](https://docs.docker.com/engine/install/) with Compose and [uv](https://docs.astral.sh/uv/getting-started/installation/). uv installs the right Python version (3.13) by itself.

```bash
make demo
```

This starts the databases, applies migrations and indexes, seeds the demo tenants, then runs the API, the fleet simulator, and the workers. Open **http://localhost:8000**. Ctrl-C stops everything; the vehicles send a disconnect and show **Offline**.

| Command | What it does |
|---|---|
| `make demo` | Everything, on port 8000 |
| `make demo ARGS="--calm"` | The same, but the simulated vehicles only drive, so the only alerts are the ones a scenario raises |
| `make reset` | Clears alerts, events, telemetry, and commands for a clean start. Safe while the demo runs. |
| `make test` | 256 tests, against separate `av_test` databases |

### Things to try

Every page has the same header: the tenant picker, a light that shows whether the page's data is current, who is signed in, and one row of tabs. The pages are laid out to work in half a screen, beside the simulator.

| Show | How |
|---|---|
| Fleet overview | **Dashboard**: status tiles, the open alerts, and the fleet map. Select a vehicle on the map for its details, or an alert to open it. |
| Live status and telemetry | **Vehicles**: select a vehicle. The page refreshes every 2 seconds. |
| A scripted scenario | In a second terminal, `uv run python -m workers.agent --scenario emergency-vehicle`. The vehicle `carla-01` comes online, and 8 seconds later its alert appears with the scenario's name, a description, and the sound clip. See [Scenarios](#scenarios). |
| Alert to resolution | **Alerts**: select an alert, play its **Captured evidence**, choose **Send pull-over** (the command goes from **Sent** to **Acknowledged**), then **Resolve**. |
| Alert history | **Alerts**: set **View** to **All alerts and history** and select a closed alert to see its status changes and notes. |
| Deploy a model | **Models**: play `child-left-behind` with version 1.0 deployed and no alert appears. Choose **Deploy 2.0** and play it again: a Passenger Sound alert appears. **Roll back to 1.0** undoes it. See [Model deployment](#model-deployment). |
| Sensors | **Devices**: select a vehicle and a sensor, change a setting, and run diagnostics. |
| Manual alert | **Simulator**: pick a vehicle and an alert type, and choose **Generate Alert**. |
| Reports | **Statistics** for alert trends, a weekday and hour heatmap, response times, and a CSV export. **Health** for database checks and API response times. |
| Roles | **Sign in** as one of the demo users. See [Sign-in and roles](#sign-in-and-roles). |
| Tenant isolation | Switch the tenant picker to Beta Mobility: only its two vehicles and its alerts are visible. |
| Lost connection | `make demo ARGS="--stop veh-09"`. veh-09 goes silent after 20 s, then shows **Stale**, then **Offline**, and a disconnect alert is raised. |
| Duplicates stored once | `make demo ARGS="--replay-duplicates 20"`. The worker's log shows `'duplicate': 20`. |

## How it works

```
CARLA bridge ────┐
Stand-in agent ──┴─► HTTP ingest ──┐
Fleet simulator ──► queue ─────────┴─► ingestion ──► PostgreSQL  vehicles, devices, sensors, commands
                                           │    └──► MongoDB     telemetry, events, alerts, model registry
sound clips ──► media store ──► audio detector ──► alerts ──► notifier
                                           ▲
browser pages ◄──► FastAPI ◄───────────────┘
                      └──► commands ──► vehicles
```

1. **Vehicles.** Eight simulated vehicles send telemetry twice a second and a heartbeat every 10 seconds. Four of them also report a scripted collision every 45 seconds and upload a sound clip every 40 seconds; the other four only drive, so the fleet map has traffic. A ninth vehicle, `carla-01`, is driven from outside: by the CARLA bridge or by the stand-in agent.
2. **Ingestion.** Each message is checked and stored exactly once, using its message id. Telemetry and events go to MongoDB; heartbeats update PostgreSQL.
3. **Alerts.** An event that names a hazard, such as a collision, raises an alert at once. A sound clip is classified by the deployed audio model, which raises an alert if it hears a hazard (see [Audio detection](#audio-detection)). A vehicle has at most one open alert of each type.
4. **API.** Every query is limited to the caller's tenant, by PostgreSQL row-level security and a tenant-scoped MongoDB wrapper.
5. **Commands.** Staff send a pull-over or slow-down from the alert. The vehicle acknowledges it and holds the lower speed for 25 seconds.

**Connectivity** comes from heartbeats only: Online up to 30 s since the last one, Stale from 30 to 90 s, Offline after 90 s or after a disconnect, Never connected before the first heartbeat, Suspended if the tenant is suspended.

Everything runs on one machine. The AWS services in the team's design are replaced by local stand-ins, three of which can be switched to the real service (see [AWS services](#aws-services)):

| In the design | In this repository |
|---|---|
| CARLA and the edge agent | A CARLA bridge for Windows (`scripts/carla/`), a stand-in agent that plays the same scenarios, and the Python fleet simulator |
| AWS IoT Core | An HTTP ingest endpoint |
| Amazon SQS | An in-process queue, or SQS when `QUEUE_URL` is set |
| Amazon SNS | A log line, or SNS when `ALERT_TOPIC_ARN` is set |
| Amazon S3 presigned URLs | Signed links to files in `media/`, or S3 when `MEDIA_BUCKET` is set |
| DocumentDB | MongoDB 7, using only features DocumentDB supports |
| Cognito sign-in | A sign-in page with demo users and signed tokens |
| ECS Fargate behind a load balancer | One process of each kind, on a laptop or one EC2 instance |

## Scenarios

A scenario is something that happens to `carla-01`, which the platform must turn into an alert with a name, a text description, and a sound clip.

### With CARLA

[scripts/carla/README.md](scripts/carla/README.md) sets up CARLA 0.9.16 on Windows and runs three scenarios: an approaching ambulance, a break-in while parked, and a collision. The siren and the break-in are recognised by the audio model. The collision comes from CARLA's contact sensor, with a sound attached to illustrate it. Run only one publisher for `carla-01` at a time. These three are the scenarios shown in the demo video.

### Without CARLA

A stand-in agent plays eight named scenarios through the same calls the bridge makes: the three above and five more that have no CARLA scene. It is for trying the platform on a machine without CARLA, and is not in the demo video. With `make demo` running:

```bash
uv run python -m workers.agent --list
uv run python -m workers.agent --scenario emergency-vehicle
uv run python -m workers.agent --scenario collision --url http://<address>:8000
```

| Scenario | What the vehicle sends | Alert |
|---|---|---|
| `emergency-vehicle` | A clip of a siren | Emergency Audio Detected (high) |
| `collision` | A `collision` event with a sound as evidence, then stops | Collision Detected (high) |
| `break-in` | A clip of breaking glass, while parked | Glass Break-in Detected (high) |
| `horn` | A clip of a car horn | Vehicle Alarm Triggered (medium) |
| `harsh-braking` | A `harsh_braking` event, braking from 45 to 8 km/h | Harsh Braking (medium) |
| `child-left-behind` | A clip of a baby crying, while parked | Passenger Sound Detected (high), once model 2.0 is deployed |
| `pet-left-behind` | A clip of a dog barking, while parked | Animal Sound Detected (medium), once model 2.0 is deployed |
| `normal` | A clip of ordinary road noise | None |

The scenario happens 8 seconds in (`--lead`), and the vehicle keeps driving and answering commands for 2 minutes (`--duration`). Send it a pull-over from the alert and it stops and acknowledges. The motion and the clips are scripted, and the clips are dataset recordings: this checks the platform, it does not simulate driving.

The agent is one file, `workers/src/workers/agent.py`, and needs only the Python standard library. Its `VehicleClient` class holds every call a bridge makes.

### A clean start

```bash
make demo ARGS="--calm"       # the simulated vehicles only drive
make reset                    # in a second terminal, before each run-through
make reset ARGS="--dry-run"   # only count what would be cleared
```

A vehicle keeps one open alert of each type, so an alert left open from an earlier run stops the same scenario raising a new one. `make reset` clears every demo tenant's alerts, events, telemetry, and commands, puts the alert rules back to their defaults, and deploys audio model 1.0 again if another version was in use. A vehicle that is not connected goes back to **Never connected**, so it raises no disconnect alert. Tenants, vehicles, sensors, the deployment history, and uploaded media are kept.

`--calm` stops the simulated vehicles reporting collisions and uploading sound clips. Without it they raise an alert of their own every 40 seconds or so.

## Connect a vehicle agent

`carla-01` in tenant `t-acme` is registered for an outside agent. The simulator does not drive it, so everything shown for it comes from what the agent sends. Until it sends a heartbeat it shows as **Never connected**. To register more vehicles, add them to `EXTERNAL_FLEET` in `workers/src/workers/seed.py` and restart the demo.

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

`ts` is the time of the reading in UTC, and `msg_id` must be new for every message: a repeated id is stored once. `x` and `y` are in metres, so CARLA's own coordinates can be sent as they are.

There are two ways for an event to become an alert:

- **The vehicle says what happened.** An event of one of these types raises its alert at once: `collision`, `harsh_braking`, `glass_break`, `vehicle_alarm`, `emergency_audio`, `passenger_sound`, `animal_sound`.
- **The vehicle uploads a sound and the audio model decides.** Upload a WAV clip, then send an event of type `audio_clip` with `"evidence": {"audio": "<key>"}`. The deployed model analyses it within about a second and raises an alert if it hears a hazard sound it was taught.

Optional event fields, all shown on the alert:

| Field | Shown as |
|---|---|
| `scenario` | The scenario's name, in the alert list, the dashboard, and the alert's details (80 characters at most) |
| `description` | The alert's text. Without it the text is "Reported by the vehicle at N km/h." An audio alert writes its own text from what the model heard. |
| `evidence` | `{"audio": "<key>"}` and `{"frame": "<key>"}` give the alert a sound player and a picture |
| `speed_kmh`, `confidence`, `model_version` | Used in the text and the details |

The message's `run_id` is shown on the alert as its simulation run.

## Audio detection

A vehicle uploads a 5-second sound clip and doesn't say what is in it. The audio detector, a worker that runs with the pipeline, classifies the clip with the deployed model and raises an alert for a hazard sound, with the model's confidence and the clip attached as playable evidence.

| The model hears | Alert raised | Severity | Taught to |
|---|---|---|---|
| A siren | Emergency Audio Detected | High | 1.0 and 2.0 |
| Breaking glass | Glass Break-in Detected | High | 1.0 and 2.0 |
| A car horn | Vehicle Alarm Triggered | Medium | 1.0 and 2.0 |
| A baby crying | Passenger Sound Detected | High | 2.0 |
| A dog barking | Animal Sound Detected | Medium | 2.0 |
| Background (engine, rain, wind and similar) | None | – | 1.0 and 2.0 |

- **Model:** `audio-hazard`, a logistic regression over 120 features per clip (the level, variation, and rate of change of 40 mel frequency bands). It runs with `numpy` only. The code is in `workers/src/workers/audio.py` and the worker in `workers/src/workers/detection.py`.
- **Versions:** each trained version is one file in `workers/src/workers/audio_models/`, holding its weights and how it was measured.

  | Version | Hazard sounds | Clips | Accuracy on held-out clips | Across five train/test splits |
  |---|---|---|---|---|
  | 1.0 | 3 | 440 | 96.6% of 88 | 92.5% |
  | 2.0 | 5 | 520 | 92.3% of 104 | 89.8% |

  Version 2.0 hears two more sounds and is a little less accurate overall. Its weakest result is a dog barking: it catches 62.5% of the held-out clips, and is right every time it names one.
- **Data:** [ESC-50](https://github.com/karolpiczak/ESC-50): 40 clips of each hazard sound and 320 background clips.
- **Retrain:** `uv run python scripts/train_audio_model.py --version 2.0`. It downloads the clips once into `data/` (about 220 MB, not committed) and saves the model file. It does not deploy it.
- **Limits:** a small dataset and 5-second clips. A clip below 60% confidence raises no alert.

The 13 demo clips in `workers/src/workers/audio_clips/` come from the held-out part of ESC-50 (K. J. Piczak, *ESC: Dataset for Environmental Sound Classification*, ACM Multimedia 2015), which is licensed CC BY-NC. Each is a clip that every version taught its sound names correctly. The four clips of a baby and a dog were also chosen so that version 1.0 raises no alert for them. Version 1.0 was never taught those sounds, and it would raise a false alert for 7 of the 16 held-out clips of them.

## Model deployment

The **Models** page (`/models`) shows the versions of the audio model, how each was measured, which one is deployed, and what the model has been hearing.

![The Model Deployment page](report/screenshots/models.png)

- **Registry:** when the pipeline starts, the detection worker registers every version it has a file for, with its sounds and measurements. On a fresh installation it deploys 1.0.
- **Deploy and roll back:** deploying a version adds a record to the deployment history, with who did it and why. The newest record is the version in use. Rolling back is deploying the earlier version, so the history is never rewritten.
- **Taking effect:** the detection worker reads the deployed version before each poll, once a second, so a change applies from the next clip. Each detection and each alert records the version that made it.
- **Scope:** one deployment serves every tenant. The versions and the history are shared; the detections and clips on the page are the selected tenant's own.
- **Who:** AI engineers and platform admins deploy. Tenant admins and fleet operators can open the page.

To see a deployment change an outcome, play the `child-left-behind` scenario with 1.0 deployed, deploy 2.0, and play it again. The page then lists the same clip twice: once heard by 1.0 with no alert, once named by 2.0 with an alert.

## Sign-in and roles

Choose **Sign in** in the header (or open `/login`) and pick a demo user. There are no passwords. The page then acts as that user: the API takes the tenant and role from a signed token, the tabs show only the pages that role may open, and the tenant picker is fixed to the user's tenant.

| User | Role | Can do |
|---|---|---|
| Priya Patel | Platform admin | View everything, open any tenant, see system health, deploy models. Cannot act on alerts. |
| Tom Nguyen | Tenant admin | Everything within one tenant, including system health. Can view models. |
| Jordan Rivera | Fleet operator | Respond to alerts, command vehicles, manage sensors, create test alerts, export statistics, view models |
| Mei Chen | Support staff | Respond to alerts and view statistics |
| Ana Lopez | AI engineer | View, create test alerts, export statistics, deploy models |
| Owen Brooks | Vehicle owner | View only, and only the vehicles they own. He owns `veh-07`. |
| Sam Ortiz | Fleet operator, Beta Mobility | The same as Jordan Rivera, in the other tenant |

Signed out, every page works with the tenant picker. To make sign-in mandatory, set `AUTH_REQUIRED=true` in `.env`; a signed-out visit then goes to the sign-in page. The rules are in one table in `api/app/auth.py`. A vehicle agent signs in as `edge-agent@example.com`. That account may only send vehicle data, upload clips, and read and answer its vehicle's commands.

## API

All routes need a sign-in token or an `X-Tenant-Id` header. Full details are at `/docs` while the API is running.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/dashboard/summary` | Status tiles and the newest open alerts |
| GET | `/api/v1/dashboard/map` | Each vehicle's last position, connectivity, and worst open alert |
| GET | `/api/v1/vehicles` | Vehicles with connectivity status and open alert count |
| GET | `/api/v1/telemetry` | A vehicle's telemetry |
| GET | `/api/v1/events` | A vehicle's events |
| GET, POST | `/api/v1/alerts` | List or create alerts |
| GET, PATCH | `/api/v1/alerts/{alert_id}` | Read history or change status; optional `version` prevents lost updates, and `note` records context |
| GET, PUT | `/api/v1/alerts/preferences` | The tenant's alert rules |
| GET, POST | `/internal/v1/vehicles/{vehicle_id}/commands` | List or send pull-over and slow-down commands. Sending returns 409 if the vehicle is offline. |
| POST | `/internal/v1/vehicles/{vehicle_id}/commands/{command_id}/ack` | A vehicle agent's answer to a command |
| POST | `/internal/v1/ingest` | One message from a vehicle agent |
| PUT | `/api/v1/media/upload` | Store a sound clip or camera frame from a vehicle agent |
| GET | `/api/v1/media/download-url` | A 5-minute signed link to a media file |
| GET | `/api/v1/models` | Each model's versions with their measurements, the deployed version, and the deployment history |
| POST | `/api/v1/models/{model}/deployments` | Deploy a version, or roll back to one: `{version, note?}`. 409 if it is already deployed. |
| GET | `/api/v1/models/detections` | What the audio model heard in the tenant's clips, with totals for each version |
| GET, POST | `/api/v1/vehicles/{vehicle_id}/devices` | List or register sensors |
| PUT | `/api/v1/vehicles/{vehicle_id}/config` | Change a sensor's settings |
| GET | `/api/v1/vehicles/{vehicle_id}/connectivity` | Sensor connectivity |
| GET, POST | `/api/v1/vehicles/{vehicle_id}/commands` | List or send sensor maintenance commands |
| GET | `/api/v1/stats/alerts` | Alert totals, timeline, heatmap, false-alarm rate, and response times (`from`, `to`, `bucket`, `group_by`) |
| GET | `/api/v1/stats/alerts.csv` | The same alerts as a CSV download |
| GET | `/api/v1/system/health` | Database checks, tenant inventory, and recent API response times |

The device routes also need `X-User-Role: staff` or `owner`. `owner` is read-only.

## AWS services

Three AWS services can replace their local stand-ins. Each is switched on by one setting in `.env` and off by leaving it out, so the platform runs the same way with none, some, or all of them.

| Service | Setting | What it does |
|---|---|---|
| Amazon S3 | `MEDIA_BUCKET` | Stores sound clips and camera frames. The API hands out presigned links that expire after 5 minutes. |
| Amazon SQS | `QUEUE_URL` | Carries vehicle messages from the vehicles to the ingest worker, in batches of 10. |
| Amazon SNS | `ALERT_TOPIC_ARN` | Emails or texts the topic's subscribers once for each new high-severity alert. Without it, the notification is written to the log. |

Also set `AWS_REGION`, and optionally `DASHBOARD_URL` so a notification links to its alert. Credentials come from the EC2 instance's IAM role, never from `.env`. The pipeline logs which services it is using when it starts.

The role needs `s3:GetObject` and `s3:PutObject` on the bucket; `sqs:SendMessage`, `sqs:ReceiveMessage`, `sqs:DeleteMessage`, and `sqs:GetQueueAttributes` on the queue; and `sns:Publish` on the topic.

SQS delivers a message at least once and in no fixed order. That changes nothing here, because ingestion stores each message id once and orders data by its timestamp.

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

## Measurements

`scripts/measure.py` measures the running platform. It acts as `carla-01` through the same HTTP calls a bridge makes, and reads the results back through the API the pages use.

```bash
make demo ARGS="--calm"            # in one terminal
make reset                         # in another
uv run python scripts/measure.py   # about 3 minutes; add --url http://<address>:8000 for another machine
```

Results on 2026-12-10, with everything on one laptop (AMD Ryzen 7 PRO 8840U, 16 threads, 29 GiB of memory), so they include no network delay:

| Measurement | Result |
|---|---|
| Event that names what happened (a collision), from sending it to reading its alert from the API | Median 12 ms, 95th percentile 13 ms, 30 trials |
| Sound clip the audio model classifies, from sending it to reading its alert from the API | Median 619 ms, 95th percentile 964 ms, 30 trials |
| 300 telemetry samples and 300 events, each sent 3 times over 8 connections at once | 300 samples and 300 events stored; the other 1,200 sends were answered `duplicate` |
| Ingestion over HTTP during that test | 487 messages a second |
| Shown **Stale** after the last heartbeat | 30.2 s (the rule is 30 s) |
| Shown **Offline** after the last heartbeat | 90.1 s (the rule is 90 s) |
| Disconnect alert after the vehicle showed Offline | 2.1 s (checked every 10 s) |

The audio alert takes longer because the detection worker looks for new clips once a second; the fastest trial, which arrived just before a look, took 126 ms in all. The dashboard then shows a new alert at its next refresh, up to 2 seconds later, which these figures leave out.

## Development

```
api/        FastAPI service: routes, sign-in and roles, and the web pages (api/app/static/)
avdata/     Shared data access: PostgreSQL migrations and row-level security, MongoDB collections, ingestion
workers/    Fleet simulator, audio detector, alert notifier, sensor agent, stand-in vehicle agent, seed and reset
scripts/    demo.sh (make demo), measure.py, train_audio_model.py, and the CARLA bridge (scripts/carla/)
report/     Final report, diagrams, slides, and screenshots
db/         Creates the PostgreSQL roles when the database container first starts
```

```bash
cp .env.example .env                                  # local-only passwords and URLs
docker compose up -d --wait                           # PostgreSQL 16 and MongoDB 7
uv sync --all-packages                                # Python dependencies
uv run --env-file .env alembic upgrade head           # tables and security policies
uv run --env-file .env python -m avdata.mongo         # MongoDB indexes
make test                                             # all tests should pass
uv run ruff check .                                   # lint
uv run --env-file .env uvicorn app.main:app --reload  # API on http://localhost:8000
```

Things to know:

- **Tenant isolation:** the API connects to PostgreSQL as `av_app`, which sees only the rows of the tenant set on the current transaction. Set the tenant with `avdata.postgres.tenant_transaction`. Never connect the app as the `postgres` superuser, because superusers skip row-level security.
- **Schema changes are migrations.** Add a file under `avdata/migrations/versions/`. Every table with a `tenant_id` column needs row-level security; a test fails if it's missing.
- **Tests use separate databases** named `av_test`, rebuilt on every run, so they never touch your demo data.
- **Resetting:** `make reset` clears the demo's history. `docker compose down -v` deletes all local data; you need it after changing passwords in `.env`.
- **Port conflicts:** if 5432 or 27017 is taken, change `POSTGRES_PORT` or `MONGO_PORT` in `.env`, and update the matching URLs in the same file.

## Known limits

- **Sign-in is a demonstration.** The demo users have no passwords, and signed-out callers can name any tenant in a header unless `AUTH_REQUIRED` is set. The Alerts and Vehicles pages hide the buttons a role can't use; other pages still show theirs, and the API refuses them.
- **The sounds are recordings.** The audio model is real, but the clips vehicles upload are dataset recordings, not sound captured in CARLA. The CARLA bridge plays a prerecorded clip and uploads the same file. The model is small and knows five hazard sounds at most.
- **Most of the fleet is simulated in Python.** Only `carla-01` is driven by CARLA, and its three CARLA scenarios run on Windows.
- **Some AWS services are stand-ins.** S3, SQS, and SNS can be switched on. IoT Core, Cognito, DocumentDB, and the load-balanced deployment in the design are replaced by the local stand-ins above.
- **Model versions ship with the code.** Adding one means a new release. There is no upload of a model file, no gradual rollout, and one deployment serves every tenant.
- **Measurements are local.** The figures above come from one laptop. Health figures cover recent requests in one API process and start again when it restarts.
