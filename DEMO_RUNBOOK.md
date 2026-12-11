# Demo runbook

How to run the final demo: a scenario happens in CARLA, an alert appears on the dashboard with a text description and a sound clip, and a staff member reviews and resolves it. Every command here was run against the local demo on 2026-12-10. The CARLA bridge itself is not in this repository, so the CARLA steps describe what it must send, not how it is started.

The professor asked for "scenario-based alerts" with "both text/audio illustrations". We read that as: each scenario is named on its alert, the alert explains in words what happened, and the alert plays the recorded sound. Every scenario below does all three except harsh braking, which has no sound.

## Screen layout

CARLA in one half of the screen, the browser in the other. The pages are built for a half-width window: lists sit above their details, and the Dashboard shows open alerts above the map.

## Before the audience arrives

1. **Start the platform in calm mode.** On the EC2 instance, inside `tmux`:
   ```bash
   cd AV-Cloud-Platform
   git pull --ff-only origin main
   API_HOST=0.0.0.0 make demo ARGS="--calm"
   ```
   `--calm` makes the seven simulated vehicles only drive. Without it they raise alerts of their own every 40 seconds or so and bury yours.
2. **Clear old data.** In a second terminal on the same machine:
   ```bash
   cd AV-Cloud-Platform
   make reset
   ```
   Run this before every run-through. An alert left open from a rehearsal blocks a new alert of the same type for that vehicle, and the scenario then appears to do nothing.
3. **Check CARLA can reach the platform.** From the machine the bridge runs on:
   ```bash
   curl http://<EC2 address>:8000/health/ready
   ```
   No answer means the instance's security group does not allow that machine on port 8000.
4. **Open the browser** at `http://<EC2 address>:8000`, half the screen wide. Choose **Sign in** and sign in as **Jordan Rivera** (fleet operator). That role can act on alerts and send commands.
5. **Check the starting state** on the Dashboard: no open alerts, `carla-01` not on the map, and **Vehicles** shows it as **Never connected**.

## The main flow

Use this for the first scenario, and repeat steps 2 to 6 for each one after it.

| Step | Do | Say |
|---|---|---|
| 1 | Start the bridge. On **Vehicles**, `carla-01` turns **Online**; select it to show speed and the telemetry chart moving. | The vehicle in CARLA is sending telemetry twice a second and a heartbeat every 10 seconds. The platform decides it is online from the heartbeats alone. |
| 2 | Go to **Dashboard**. Trigger the scenario in CARLA. | Watch the open alerts. |
| 3 | The alert appears at the top of **Open alerts**, with the scenario's name under it. A red banner and a notification appear for a high-severity alert. | The vehicle uploaded what its microphone recorded. The audio model classified the clip, and the platform raised this alert a second or two later. |
| 4 | Select the alert. It opens in **Alert Management**. Read out the **Description**, point at **Scenario**, **Confidence** and **Simulation run**, then press play under **Captured evidence**. | This is the text and this is the sound the alert is based on. |
| 5 | Choose **Acknowledge**. Then choose **Send slow-down** or **Send pull-over**. In CARLA the vehicle slows or stops; on the page the command goes from **Sent** to **Acknowledged**. | The operator's command goes down to the vehicle, and the vehicle confirms it. |
| 6 | Type an **Action note**, then choose **Resolve**. The alert leaves the list. Switch **View** to **All alerts and history** to show it with its history. | Every status change is recorded with its time. |

## Scenarios

The stand-in agent plays the same scenarios without CARLA, through the same calls the bridge makes. Use it to rehearse, or as the fallback if CARLA fails on the day. Run it on any machine that has this repository and can reach the platform:

```bash
uv run python -m workers.agent --scenario emergency-vehicle --url http://<EC2 address>:8000 --duration 600
```

`--duration 600` keeps the vehicle connected for 10 minutes. When the agent exits, the vehicle disconnects, and a **Vehicle Disconnected** alert follows within about 10 seconds. That is correct behaviour and can be shown on purpose.

| Order | Scenario | `--scenario` | Alert | Text and sound |
|---|---|---|---|---|
| 1 | An ambulance comes up behind the vehicle | `emergency-vehicle` | Emergency Audio Detected, high | Both. The clip is a siren. |
| 2 | The vehicle hits a stopped car | `collision` | Collision Detected, high | Both. The clip is the impact. |
| 3 | A window is broken while the vehicle is parked | `break-in` | Glass Break-in Detected, high | Both. The clip is breaking glass. |
| 4 | A car beside the vehicle sounds its horn | `horn` | Vehicle Alarm Triggered, medium | Both. The clip is a horn. |
| 5 | A pedestrian steps out and the vehicle brakes hard | `harsh-braking` | Harsh Braking, medium | Text only. |
| 6 | Ordinary driving | `normal` | None | Shows the model staying quiet on road noise. |
| 7 | A child is left in a parked vehicle | `child-left-behind` | Passenger Sound Detected, high | Both, once model 2.0 is deployed. See below. |
| 8 | A pet is left in a parked vehicle | `pet-left-behind` | Animal Sound Detected, medium | Both, once model 2.0 is deployed. |

Scenarios 1 to 3 are enough if time is short. Resolve each alert before playing the same scenario again.

## Model deployment

This answers the "Model deployment??" note in the feedback. Sign out, then sign in as **Ana Lopez** (AI engineer), the role that may deploy.

| Step | Do | Say |
|---|---|---|
| 1 | Open **Models**. Version 1.0 is marked **Deployed**. Show **Accuracy by sound**: 1.0 was "Not taught" baby crying or dog barking. | There are two trained versions of the audio model. The first hears sirens, horns and breaking glass. |
| 2 | Play the `child-left-behind` scenario. No alert appears. Under **What the model heard**, the clip is listed with **No alert**; choose **Play** to hear the baby. | Version 1.0 was never taught this sound, so it raises nothing. |
| 3 | Type a **Reason**, then choose **Deploy 2.0**. | Deploying takes effect within a second, for every tenant, with no restart. |
| 4 | Play `child-left-behind` again. A **Passenger Sound Detected** alert appears. Open it and play the clip. | The same clip now raises an alert, and the alert records which model version raised it. |
| 5 | Back on **Models**, choose **Roll back to 1.0**. Show **Deployment history**. | A rollback is one click, and every change is recorded with who made it and why. |

Say "two versions of one audio model", not "two audio models". Version 2.0 is slightly less accurate overall (92.3% against 96.6% on held-out clips) because it tells more sounds apart; the page shows both figures.

## Other things worth a minute each

- **Roles.** Sign in as **Mei Chen** (support staff): the Models, Health and Simulator tabs are gone, and so are the vehicle command buttons. The API refuses the same actions.
- **Tenant isolation.** Sign in as **Sam Ortiz**: only Beta Mobility's two vehicles and its alerts are visible, and the tenant picker is fixed.
- **Lost connection.** Stop the bridge. `carla-01` goes **Stale** after 30 seconds and **Offline** after 90 seconds or on a clean disconnect, and a **Vehicle Disconnected** alert is raised.
- **Statistics** and **Health** for the reporting pages.
- **Tests.** `make test` in a terminal: 256 tests, about 20 seconds.

## If something goes wrong

| What you see | Cause | Fix |
|---|---|---|
| A scenario raises no alert | The vehicle already has an open alert of that type, or the alert type was switched off under **Alert rules** | `make reset`, or resolve the earlier alert |
| `child-left-behind` or `pet-left-behind` raises no alert | Version 1.0 is deployed | Deploy 2.0 on **Models** |
| `carla-01` stays **Never connected** | No heartbeat is arriving | Check the bridge's address and the `curl` in step 3 of the preparation |
| The bridge gets `422` | A malformed message, or a vehicle that is not registered | Compare the message with the README's "Connect CARLA" section |
| A command stays **Sent**, then shows **Expired** | The bridge is not asking for commands | It must poll every second and acknowledge each one |
| Alerts from other vehicles keep appearing | The platform was started without `--calm` | Restart it with `--calm`, then `make reset` |
| An alert has no status or command buttons | Signed in as a role that can only view, such as the platform admin or the AI engineer | Sign in as Jordan Rivera |
| CARLA or the cluster fails on the day | | Play the same scenarios with the stand-in agent, as above |

`make reset` is safe while the platform is running. It keeps tenants, vehicles, sensors, the model's deployment history, and uploaded clips. It deploys model 1.0 again if 2.0 was left in use.
