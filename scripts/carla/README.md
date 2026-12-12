# CARLA on Windows

Use CARLA 0.9.16 with Town10HD_Opt, Windows audio, PowerShell and uv. The backend runs separately. Follow the [root README](../../README.md) to start it in calm mode with PostgreSQL, MongoDB and the audio worker. Verify http://127.0.0.1:8000/health/ready before connecting. Do not run the stand-in agent at the same time.

## Setup

From the repository root, in PowerShell, replace the example directory with the folder containing CarlaUE4.exe. The simulator is a separate download. Keep its Python 3.12 environment separate from the backend's Python 3.13 environment.

~~~powershell
Set-Location scripts/carla
uv venv --python 3.12 .venv
uv pip install --python .venv/Scripts/python.exe carla==0.9.16 numpy
.\Start-CARLA.ps1 -CarlaRoot 'C:\CARLA_0.9.16\WindowsNoEditor'
.\Connect-Local.ps1
~~~

Leave this window running. Start-CARLA reuses an existing simulator and waits for frames on port 2000. The agent uses local demo authentication and the reserved Acme vehicle carla-01. Ctrl+C stops the bridge and disconnects the vehicle.

For a different backend, run the agent directly with your API base URL and optional bearer token file kept outside the repository. The trigger commands still run on the Windows simulator machine. Resolve-Local only targets localhost.

~~~powershell
.\.venv\Scripts\python.exe local_agent.py --api $env:AV_API --vehicle carla-01 --token-file $env:AV_TOKEN_FILE
~~~

## Five-minute walkthrough

Open the dashboard next to CARLA. Sign in as Jordan Rivera. In a second PowerShell window use the same scripts/carla directory. Allow about 15 seconds per scene. Wait for scene completion before the next command.

| Time | Control | What to demonstrate |
| --- | --- | --- |
| 0:00 | Dashboard, then Vehicles | Select carla-01. Show heartbeats, live speed and the chart. |
| 0:30 | .\Local-Siren.ps1 | The car is staged on a straight road. An ambulance approaches in the other lane. Open Emergency Audio Detected and play the evidence. |
| 1:10 | .\Local-BreakIn.ps1 | The camera turns to the passenger side. A scripted pedestrian approaches the stationary car. Glass audio cues the security alert. |
| 1:50 | .\Local-Collision.ps1 | A stopped car appears ahead. Contact triggers the collision sensor and an illustrative glass sound. Show the alert and send pull-over to demonstrate acknowledgement. |
| 2:35 | Alerts | Add a note, acknowledge, resolve and open All alerts and history. |
| 3:00 | Devices | Select veh-07-microphone on veh-07. Change gain, save, compare desired and reported settings and run diagnostics. Restore the original gain. |
| 3:40 | Models | Sign in as Ana Lopez. Compare versions, deploy 2.0, inspect history and restore 1.0. Deployment affects all tenants on that backend. |
| 4:35 | Statistics | Show the timeline, heatmap, response measurements and CSV export. |

The bridge plays prerecorded dataset clips through Windows and uploads the same files as evidence. No live microphone is involved. The glass sound illustrates a break-in without simulating window damage. The collision script brakes independently of the later command. Pull-over applies brakes without planning a lane change.

## Repeat and recover

Use .\Resume-Local.ps1 to return to autopilot after a scene. Resolve previous matching alerts before repeating, either in Alerts or with .\Resolve-Local.ps1 on the local demo. The latter resolves open alerts for all three named carla-01 scenarios and preserves their history.

If a trigger gets no reply, check the first terminal and loopback UDP port 19816. If an actor cannot spawn, choose a clear road or start again with the siren staging step. If duplicate cars or a simulator timeout persist, stop the bridge, close duplicate simulator windows and start one instance. Check Windows system audio capture when recording.
