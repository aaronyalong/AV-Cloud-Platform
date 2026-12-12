# Team handoff

Where the shared application stands on 2026-12-10, and what each of us still has to do before the final package is due on 2026-12-16. To run the demo itself, follow [DEMO_RUNBOOK.md](DEMO_RUNBOOK.md). For how anything works, see [README.md](README.md).

The application at the repository root is the one we demo. `make demo` starts all of it: one FastAPI server, one PostgreSQL database, one MongoDB database, and the workers. `smartfleet-dashboard/` is the original dashboard component, kept for reference; nothing in the demo runs from it.

## What changed since the 12/02 presentation

The feedback asked for scenario-based alerts with CARLA, text and audio on each alert, and questioned model deployment. All four are now in the application.

| Feedback | What was built |
|---|---|
| Scenario-based alerts | An event can name its scenario, and the name is shown on the alert in the dashboard, the alert list, and the alert's details. A stand-in agent (`workers/src/workers/agent.py`) plays eight named scenarios for `carla-01` through the same calls the CARLA bridge makes. |
| Text and audio on each alert | Every alert has a description in words. An alert raised from a sound clip has a player for that clip under **Captured evidence**. |
| Two audio AI models | The audio model has two trained versions. 1.0 hears sirens, car horns, and breaking glass. 2.0 also hears a baby crying and a dog barking. |
| Model deployment | The **Models** page lists the versions with their measured accuracy, deploys or rolls back with one click, keeps a history, and lists what the model heard. The detector switches version within a second. |
| Also | Sign-in with seven demo users and roles enforced by the API. One shared header and stylesheet on every page, laid out for a half-width window beside CARLA. `make reset` for a clean start, and `make demo ARGS="--calm"` for a fleet that raises no alerts of its own. |

In the slides and the report, say "two versions of one audio model", not "two audio models".

## What each of us still has to do

**CARLA bridge (whoever runs CARLA).** The [Windows CARLA bridge](scripts/carla/README.md) runs the three recorded scenarios. The stand-in offers eight scenarios separately. The following contract also applies to other bridge implementations:

- Use the demo tenant header locally or supply an edge-agent bearer token when authentication is required.
- Send a heartbeat every 10 seconds and telemetry twice a second for `carla-01`.
- For a scenario, upload the recorded sound as a WAV file, then send an `audio_clip` event that names the file and the scenario. For a collision or harsh braking, send that event type with the scenario's name.
- Ask for commands every second, act on each one, and acknowledge it.

The stand-in agent does exactly this and needs only the Python standard library, so it can be read as a working example or copied next to CARLA.

**EC2.** Update the instance and start it in calm mode:

```bash
cd AV-Cloud-Platform
git pull --ff-only origin main
API_HOST=0.0.0.0 make demo ARGS="--calm"
```

Keep the existing `.env` and database volumes. The security group must allow the machine the bridge runs on to reach port 8000; check with `curl http://<address>:8000/health/ready` from that machine. This has not been tried from the HPC cluster yet.

**Demo and video.** Follow [DEMO_RUNBOOK.md](DEMO_RUNBOOK.md): preparation, the main flow step by step, the scenarios, the model deployment segment, and what to do when something goes wrong. If CARLA fails on the day, the stand-in agent plays the same scenarios.

**Report and slides.** The pages have new screenshots to take. The page headings are unchanged (Alert Management, IoT Device Manager, Model Deployment); only the tabs use shorter names.

## Run and check

Docker with Compose, `uv`, and a free port 8000 are needed.

```bash
make demo      # everything, on http://localhost:8000
make reset     # in a second terminal: clear alerts and history
make test      # 256 tests, against separate av_test databases
uv run ruff check .
```

`make demo` creates `.env` if it is missing, starts the databases, applies migrations and indexes, seeds the demo records, and starts the API and workers. Existing data is kept until `make reset`. Six simulated vehicles belong to `t-acme` and two to `t-beta`; `carla-01` in `t-acme` is the one an outside agent reports for.

## API contracts

A signed-in caller sends `Authorization: Bearer <token>`, and the API takes the tenant and role from the token. Signed out, the tenant comes from the `X-Tenant-Id` header, unless `AUTH_REQUIRED=true` is set. The device routes also read `X-User-Role: staff` or `owner`. The pages and the `/health` probes need neither.

| Interface | Contract |
|---|---|
| `POST /internal/v1/ingest` | One message envelope per call. `202` with the outcome; `422` if it is malformed or the vehicle is not registered. A repeated `msg_id` is stored once. |
| `PUT /api/v1/media/upload?key=…` | Stores evidence under `tenant/run/vehicle/type/file`, 10 MiB at most |
| `GET /internal/v1/vehicles/{id}/commands?status=SENT`, `POST …/commands/{command_id}/ack` | How a vehicle receives and answers commands |
| `GET /api/v1/dashboard/summary` | Vehicle and alert tiles plus the newest 20 open alerts |
| `GET /api/v1/dashboard/map` | Vehicle positions from telemetry, connection status, worst open severity |
| `GET /api/v1/alerts`, `PATCH /api/v1/alerts/{id}` | Alerts carry `scenario`, `run_id`, `evidence`, `confidence`, `model_version`, `version`, and `history`. A `PATCH` with a stale `version` returns 409. |
| `GET /api/v1/models`, `POST /api/v1/models/{model}/deployments`, `GET /api/v1/models/detections` | Versions and deployment history; deploy or roll back (201, 404 for an unknown version, 409 if already deployed); what the model heard |
| `GET /api/v1/stats/alerts`, `/api/v1/stats/alerts.csv` | `from` inclusive, `to` exclusive; `bucket=auto,minute,hour,day`; `group_by=type,severity` |
| `GET /api/v1/system/health` | 200 when both databases answer, 503 when one does not |

## Known limits

- The audio clips are dataset recordings (ESC-50), not sound captured in CARLA.
- Version 2.0 is less accurate overall than 1.0 (92.3% against 96.6% on held-out clips), because it tells more sounds apart. The Models page shows both.
- A vehicle keeps one open alert of each type. A second scenario of the same type raises nothing until the first alert is resolved, or `make reset` is run.
- The demo users have no passwords, so the EC2 security group is the only access control.
- IoT Core, Cognito, and DocumentDB are replaced by local stand-ins. S3, SQS, and SNS can be switched on in `.env`.

The README's "Not built yet" section has the full list.
