# Integrated platform handoff

The repository-root application is the team's shared demo and development target. Run `make demo`, then open http://localhost:8000/dashboard. All four components use one FastAPI server, one PostgreSQL database, and one MongoDB database. No bridge, second dashboard service, or copied alert store is required.

## Branch reconciliation

The IoT and alert branches were already merged. This integration merges the three remaining commits from `vla_dashboard_andres`, preserves its original implementation in `smartfleet-dashboard/`, and adapts reporting and health to the shared platform. The original React app remains historical reference code; starting its Compose project is optional and is not part of the integrated runtime.

| Dashboard capability | Shared application | Status |
|---|---|---|
| Fleet map, connectivity, open alerts, severity notifications | `/dashboard` | Integrated with canonical vehicles and alerts |
| Alert trends and weekday/hour heatmap | `/statistics` | UTC reports over actual shared alerts |
| Acknowledgment, resolution, false alarms, incident notes | `/alerts` | Shared status changes with atomic history and first response timestamps |
| Review closed alerts | `/alerts`, select All alerts and history | Current list is limited to the newest 200; CSV exports the full selected range |
| CSV export | Statistics: Export CSV | Streaming response; no list cap or separate export service |
| Database health and fleet inventory | `/system-health` | Actual probes and tenant-scoped inventory |
| API p95 and errors | `/system-health` | Recent requests to this process; resets on restart |
| Model registry/deployment | Reference component only | Not wired to any inference worker in the shared app |
| Sign-in, owner scope, user administration | Future work | Shared app still uses demo headers |
| Browser latency, model quality, rollups, preferences | Future work | No fabricated measurements or backfilled statistics |

The component design's 120-second stale cutoff conflicts with the data component's 90-second cutoff. The shared app consistently uses ONLINE through 30 seconds, STALE through 90 seconds, then OFFLINE. Sensor health degrades after 30 seconds and goes offline after 90 seconds. CARLA is not connected; vehicle motion, collisions, diagnostics, networks, and firmware operations are simulated.

## Run and verify

Prerequisites: Docker with Compose, `uv`, and an available port 8000.

```bash
git pull --ff-only origin main
make demo
```

`make demo` creates a local `.env` if needed, starts the databases, applies migrations and indexes, seeds demo records, and starts the API and workers. Existing data is retained. Six vehicles belong to `t-acme`, and two belong to `t-beta`; four vehicles generate scripted collisions and four provide background traffic.

In a second terminal:

```bash
make test
uv run ruff check .
```

Tests rebuild only the PostgreSQL/MongoDB databases named `av_test`. Run one test suite at a time against a given database pair. The original standalone component has its own optional demo script; it is outside the root test suite.

Validation for this integration: **169 automated tests passed**, Python lint passed, and JavaScript syntax checks passed for all seven shared pages and navigation. Browser checks verified tenant switching, sensor configuration synchronization, completed diagnostics, pull-over acknowledgment, alert history/resolution, and the resulting statistics.

Integration validation includes tenant isolation, collision ingestion, command acknowledgment, sensor configuration synchronization, alert history and versions, reporting, UTC time boundaries, complete exports beyond the alert-list cap, formula-safe CSV text, and health failures. JavaScript syntax and browser checks cover the shared pages.

Manual demo sequence:

1. Open Dashboard and select a tenant. Select a moving vehicle and open its details.
2. Open IoT Device Manager; change microphone gain and wait for reported configuration to match desired configuration. Run diagnostics and watch the command history complete.
3. Open Alert Management after a scripted collision (or create one in Alert Simulator). Send pull-over and wait for Acked.
4. Add an incident note, acknowledge the alert, and resolve it. It leaves the open feed.
5. Select All alerts and history to review the closed alert. Open Statistics, refresh, and export CSV; the same alert appears in the report.
6. Switch to the other tenant. Navigation preserves the selection; vehicle inventory, reports, and health inventory reflect that tenant.

## Shared API contracts

Every `/api/v1` request uses `X-Tenant-Id`. Device routes additionally require `X-User-Role: staff` or `owner`. These are local demo identities, not authentication; owner mode is read-only tenant inventory and does not enforce individual vehicle ownership. The internal vehicle-command route also uses the tenant header. Public pages and `/health` probes do not require those headers.

| Interface | Contract |
|---|---|
| `GET /api/v1/dashboard/summary` | Vehicle and alert tiles plus the newest 20 open alerts; KPI totals are not capped by feed size |
| `GET /api/v1/dashboard/map` | Shared telemetry positions, gateway status, worst open severity |
| `GET /api/v1/stats/alerts` | `from` inclusive, `to` exclusive; maximum 400 days; `bucket=auto,minute,hour,day`; `group_by=type,severity`; maximum 1500 buckets |
| `GET /api/v1/stats/alerts.csv` | Same date range, complete tenant-scoped download; user text is escaped for spreadsheet formulas |
| `PATCH /api/v1/alerts/{id}` | `{status, version?, note?}`. A supplied stale version returns 409; omit it for backward-compatible clients |
| Alert read responses | Additive `version`, `history`, `ack_at`, `resolved_at`, `first_delivered_at`; older records remain readable |
| `GET /api/v1/system/health` | 200 for reachable stores, 503 for a dependency failure; no credentials or connection details in errors |

Status update history is stored atomically in the MongoDB alert document. Repeating the same current status is a no-op. Existing status-change semantics remain compatible; strict action-state guards, assignees, verified actor attribution, and notification delivery are still future work. Old alerts may have no history or timing measurements. First API delivery means the alert entered the dashboard-feed response, not that the browser painted it. False-alarm rate uses closed alerts and is not model precision/recall.

## Update the existing EC2 deployment

The teammate running EC2 should stop the current `make demo` process with Ctrl-C in its tmux session, then:

```bash
cd AV-Cloud-Platform
git status --short
git pull --ff-only origin main
API_HOST=0.0.0.0 make demo
```

Keep the existing `.env` and database volumes. If the working tree has local changes, preserve them and reconcile before pulling. This update does not require deleting databases or running the standalone dashboard stack. Confirm `/health/ready`, `/dashboard`, `/statistics`, `/system-health`, `/devices`, and the alert-command flow after restart. Keep the existing restricted security-group access while identity uses demo headers.

The code update does not itself update the teammate's running process. Its EC2 address and runtime version have not been independently verified in this chat.

## Next team work

- **Simulation/edge:** connect CARLA using the existing `Envelope` contract in `avdata.messages` (tenant, registered vehicle, run, message ID, aware UTC timestamp, channel, data). The current queue is process-local; an external CARLA agent still needs an authenticated ingress transport. It cannot publish through a public telemetry-write endpoint because none exists yet.
- **Audio:** select a dataset/model, produce real detections, and map them into the shared alert vocabulary. Emergency Audio is currently a manual alert type, not an inference result.
- **Cloud:** verify the deployed revision and complete the actual transport, durable retries, device identity, media storage, and authentication integrations. Existing AWS CDK files are reference code and are not deployed by the root app.
- **Dashboard/alerts:** add authenticated role/owner scope, guarded action workflow and assignment, then model management and measured browser latency. Extend the shared modules rather than introduce a second source of truth.
- **Reliability:** vehicle command expiry and durable failed-message retry remain open. Sensor maintenance commands already expire through the simulated agent.

Component modules remain independently editable: `api/app/routes/devices.py`, `workers/devices.py`, and `avdata/devices.py` for sensors; `avdata/mongo.py` and alert routes for alerts; dashboard/statistics/system routes and static pages for reporting; `workers/ingest.py` and the data library for the ingestion path. PostgreSQL changes go through Alembic; additive alert metadata needs no SQL migration or destructive data reset.
