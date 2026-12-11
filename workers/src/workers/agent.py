"""Stand-in vehicle agent: plays a named scenario for one registered vehicle.

It talks to the platform only over HTTP, exactly as the CARLA bridge does:
it signs in as the edge agent, sends heartbeats and telemetry, uploads the
sound clip its microphone recorded, reports events, and obeys the commands
staff send back. Use it to rehearse a scenario without CARLA:

    uv run python -m workers.agent --list
    uv run python -m workers.agent --scenario emergency-vehicle

VehicleClient is the part a real bridge can reuse. This file needs only the
Python standard library, so it can be copied next to CARLA as it is. The
vehicle's motion and its sound clips are scripted here; in CARLA they come
from the simulation.
"""

import argparse
import json
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

SCHEMA_VERSION = "sv.v1"
AGENT_EMAIL = "edge-agent@example.com"
CLIPS_DIR = Path(__file__).parent / "audio_clips"

TICK_S = 0.5  # telemetry at 2 Hz
HEARTBEAT_EVERY_TICKS = 20  # every 10 s
COMMAND_POLL_EVERY_TICKS = 2  # every second
# How the vehicle obeys a command: the top speed it then keeps to.
COMMAND_SPEED_LIMIT_KMH = {"PULL_OVER": 0.0, "SLOW_DOWN": 15.0}
MAX_ACCEL_KMH_S = 8.0
MAX_DECEL_KMH_S = 12.0
HARD_BRAKE_KMH_S = 30.0
# The route: once round a city block, in metres, counter-clockwise.
BLOCK_CORNERS = ((-80.0, -45.0), (80.0, -45.0), (80.0, 45.0), (-80.0, 45.0))

# (method, path, params=, json_body=, body=, headers=) -> (status, parsed JSON)
Transport = Callable[..., tuple[int, Any]]


class AgentError(RuntimeError):
    """The platform refused a request, or could not be reached."""


class HttpTransport:
    """Sends each request to the platform's API with urllib."""

    def __init__(self, base_url: str, timeout_s: float = 10.0) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise AgentError("the platform URL must start with http:// or https://")
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s

    def __call__(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict | None = None,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        url = self.base_url + path + (f"?{urlencode(params)}" if params else "")
        sent_headers = dict(headers or {})
        if json_body is not None:
            body = json.dumps(json_body).encode()
            sent_headers["Content-Type"] = "application/json"
        elif body is not None:
            sent_headers["Content-Type"] = "application/octet-stream"
        request = Request(url, data=body, method=method, headers=sent_headers)
        try:
            with urlopen(request, timeout=self.timeout_s) as response:
                return response.status, _parse_json(response.read())
        except HTTPError as error:
            return error.code, _parse_json(error.read())
        except (URLError, OSError) as error:
            raise AgentError(f"cannot reach {self.base_url}: {error}") from None


def _parse_json(raw: bytes) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return None


class VehicleClient:
    """Everything one vehicle says to the platform, and hears back from it.

    Signed in, the platform takes the tenant from the token. Without signing
    in, the X-Tenant-Id header names it, which the platform accepts unless
    AUTH_REQUIRED is set.
    """

    def __init__(
        self, transport: Transport, tenant_id: str, vehicle_id: str, run_id: str
    ) -> None:
        self.transport = transport
        self.tenant_id = tenant_id
        self.vehicle_id = vehicle_id
        self.run_id = run_id
        self.token: str | None = None

    def sign_in(self, email: str = AGENT_EMAIL) -> None:
        reply = self._call(
            "POST", "/api/v1/auth/login", json_body={"email": email}, signed=False
        )
        self.token = reply["token"]

    def message(
        self, channel: str, data: dict | None = None, ts: datetime | None = None
    ) -> dict:
        """A new message from this vehicle, with an id of its own."""
        return {
            "schema": SCHEMA_VERSION,
            "msg_id": uuid.uuid4().hex,
            "tenant_id": self.tenant_id,
            "vehicle_id": self.vehicle_id,
            "run_id": self.run_id,
            "ts": (ts or datetime.now(UTC)).isoformat(),
            "channel": channel,
            "data": data or {},
        }

    def post(self, message: dict) -> str:
        """Deliver a message. Returns what the platform did with it, such as
        "telemetry", or "duplicate" for a message id it has stored before."""
        reply = self._call("POST", "/internal/v1/ingest", json_body=message)
        return reply["outcome"]

    def send(self, channel: str, data: dict | None = None) -> str:
        """Build one message and deliver it."""
        return self.post(self.message(channel, data))

    def heartbeat(self) -> str:
        return self.send("heartbeat")

    def telemetry(self, sample: dict) -> str:
        return self.send("telemetry", sample)

    def event(self, event_type: str, severity: str = "low", **fields: Any) -> str:
        return self.send("event", {"type": event_type, "severity": severity, **fields})

    def disconnect(self) -> str:
        return self.send("disconnect")

    def upload(self, filename: str, data: bytes, media_type: str = "audio") -> str:
        """Store a sound clip or camera frame. Returns its key, which an event
        then names as evidence."""
        folder = f"{self.tenant_id}/{self.run_id}/{self.vehicle_id}"
        key = f"{folder}/{media_type}/{filename}"
        self._call("PUT", "/api/v1/media/upload", params={"key": key}, body=data)
        return key

    def pending_commands(self) -> list[dict]:
        """Commands staff have sent that this vehicle has not answered yet."""
        reply = self._call(
            "GET",
            f"/internal/v1/vehicles/{self.vehicle_id}/commands",
            params={"status": "SENT", "limit": "20"},
        )
        return reply["commands"]

    def ack(self, command_id: str, status: str = "ACKED") -> dict:
        return self._call(
            "POST",
            f"/internal/v1/vehicles/{self.vehicle_id}/commands/{command_id}/ack",
            json_body={"status": status},
        )

    def _call(self, method: str, path: str, signed: bool = True, **kwargs: Any) -> Any:
        headers: dict[str, str] = {}
        if signed:
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            else:
                headers["X-Tenant-Id"] = self.tenant_id
        status, reply = self.transport(method, path, headers=headers, **kwargs)
        if not 200 <= status < 300:
            detail = reply.get("detail") if isinstance(reply, dict) else reply
            raise AgentError(f"{method} {path} was refused ({status}): {detail}")
        return reply


@dataclass(frozen=True)
class Scenario:
    """A scripted situation, and the alert the platform should raise for it.

    The vehicle drives at cruise_kmh, then the scenario happens. With an
    event, the vehicle reports it itself and attaches the clip as evidence.
    With only a clip, the vehicle uploads what its microphone recorded and
    says nothing about its contents: the platform's audio model decides.
    """

    name: str
    title: str  # shown on the alert as its scenario
    story: str
    cruise_kmh: float
    clip: str | None = None
    event: str | None = None
    severity: str = "low"
    description: str | None = None  # the alert's text; {speed} is filled in
    speed_after_kmh: float | None = None  # the speed the vehicle drops to
    expect: str | None = None  # the alert type to look for, or None for no alert
    # The oldest audio model version that was taught this sound. With an
    # older version deployed, the scenario raises no alert.
    needs_model: str | None = None


SCENARIOS: dict[str, Scenario] = {
    scenario.name: scenario
    for scenario in (
        Scenario(
            name="collision",
            title="Collision at an intersection",
            story="The vehicle hits a stopped car and reports the collision, "
            "with the sound of the impact as evidence.",
            cruise_kmh=38.0,
            clip="glass_breaking-1",
            event="collision",
            severity="high",
            description="The vehicle struck a stopped car at {speed:.0f} km/h "
            "and came to a halt.",
            speed_after_kmh=0.0,
            expect="Collision Detected",
        ),
        Scenario(
            name="emergency-vehicle",
            title="Emergency vehicle approaching",
            story="An ambulance comes up behind the vehicle. Its microphone "
            "records the siren.",
            cruise_kmh=32.0,
            clip="siren-1",
            expect="Emergency Audio Detected",
        ),
        Scenario(
            name="break-in",
            title="Break-in while parked",
            story="The vehicle is parked. Its microphone records a window "
            "being broken.",
            cruise_kmh=0.0,
            clip="glass_breaking-2",
            expect="Glass Break-in Detected",
        ),
        Scenario(
            name="horn",
            title="Horn from nearby traffic",
            story="A car beside the vehicle sounds its horn at length.",
            cruise_kmh=30.0,
            clip="car_horn-1",
            expect="Vehicle Alarm Triggered",
        ),
        Scenario(
            name="harsh-braking",
            title="Pedestrian steps out",
            story="A pedestrian steps into the road and the vehicle brakes hard.",
            cruise_kmh=45.0,
            event="harsh_braking",
            severity="medium",
            description="The vehicle braked hard from {speed:.0f} km/h for a "
            "pedestrian.",
            speed_after_kmh=8.0,
            expect="Harsh Braking",
        ),
        Scenario(
            name="child-left-behind",
            title="Child left in a parked vehicle",
            story="The vehicle is parked and locked. Its microphone records a "
            "baby crying.",
            cruise_kmh=0.0,
            clip="crying_baby-1",
            expect="Passenger Sound Detected",
            needs_model="2.0",
        ),
        Scenario(
            name="pet-left-behind",
            title="Pet left in a parked vehicle",
            story="The vehicle is parked and locked. Its microphone records a "
            "dog barking.",
            cruise_kmh=0.0,
            clip="dog-1",
            expect="Animal Sound Detected",
            needs_model="2.0",
        ),
        Scenario(
            name="normal",
            title="Normal driving",
            story="Nothing happens. The microphone records ordinary road "
            "noise, which must raise no alert.",
            cruise_kmh=35.0,
            clip="background-1",
        ),
    )
}


class Drive:
    """The vehicle's motion round the block. Speed moves toward a target, no
    faster than the vehicle can accelerate or brake."""

    def __init__(self, cruise_kmh: float) -> None:
        self.cruise_kmh = cruise_kmh
        self.limit_kmh: float | None = None
        self.speed_kmh = cruise_kmh
        self.distance_m = 0.0
        self._lengths = [
            math.dist(corner, BLOCK_CORNERS[(i + 1) % len(BLOCK_CORNERS)])
            for i, corner in enumerate(BLOCK_CORNERS)
        ]
        self._side = 0
        self._hard_brake_to: float | None = None

    def limit(self, top_kmh: float) -> None:
        """Keep to this top speed from now on. A lower limit is never raised."""
        self.limit_kmh = (
            top_kmh if self.limit_kmh is None else min(self.limit_kmh, top_kmh)
        )

    def halt(self) -> None:
        """Stop at once, as in a collision."""
        self.limit(0.0)
        self.speed_kmh = 0.0

    def brake_hard(self, to_kmh: float) -> None:
        """Brake as hard as the vehicle can down to this speed, then carry on."""
        self._hard_brake_to = to_kmh

    def advance(self, dt: float = TICK_S) -> dict:
        """Move on by dt seconds and return the telemetry sample."""
        target = self.cruise_kmh
        if self.limit_kmh is not None:
            target = min(target, self.limit_kmh)
        previous = self.speed_kmh
        braking_hard = (
            self._hard_brake_to is not None and previous > self._hard_brake_to
        )
        if braking_hard:
            change = max(-HARD_BRAKE_KMH_S * dt, self._hard_brake_to - previous)
        else:
            self._hard_brake_to = None
            change = max(
                -MAX_DECEL_KMH_S * dt, min(MAX_ACCEL_KMH_S * dt, target - previous)
            )
        self.speed_kmh = previous + change
        self.distance_m += self.speed_kmh / 3.6 * dt

        along = self.distance_m % sum(self._lengths)
        side = 0
        while along >= self._lengths[side]:
            along -= self._lengths[side]
            side += 1
        turning = side != self._side
        self._side = side
        (x0, y0), (x1, y1) = (
            BLOCK_CORNERS[side],
            BLOCK_CORNERS[(side + 1) % len(BLOCK_CORNERS)],
        )
        fraction = along / self._lengths[side]
        accel = change / dt
        if braking_hard:
            brake = 1.0
        else:
            brake = min(1.0, max(0.0, -accel / MAX_DECEL_KMH_S))
        if self.speed_kmh <= 0 or accel < 0:
            throttle = 0.0
        else:
            throttle = min(1.0, 0.3 + 0.7 * accel / MAX_ACCEL_KMH_S)
        return {
            "speed_kmh": round(self.speed_kmh, 2),
            "x": round(x0 + (x1 - x0) * fraction, 2),
            "y": round(y0 + (y1 - y0) * fraction, 2),
            "heading_deg": round(math.degrees(math.atan2(y1 - y0, x1 - x0)) % 360, 1),
            "throttle": round(throttle, 2),
            "brake": round(brake, 2),
            "steer": 0.4 if turning else 0.0,
        }


def say(line: str = "") -> None:
    """Print at once, so the lines appear in order when output goes to a file."""
    print(line, flush=True)


class ScenarioRun:
    """One vehicle playing one scenario, advanced a half-second tick at a time."""

    def __init__(
        self,
        client: VehicleClient,
        scenario: Scenario,
        lead_s: float = 8.0,
        log: Callable[[str], None] = say,
    ) -> None:
        self.client = client
        self.scenario = scenario
        self.lead_ticks = round(lead_s / TICK_S)
        self.log = log
        self.drive = Drive(scenario.cruise_kmh)
        self.tick = 0
        self.next_heartbeat_tick = 0
        self.triggered = False
        self.commands_obeyed: list[str] = []

    def step(self) -> None:
        """One tick: a heartbeat when due, the scenario when its moment comes,
        any waiting commands, then a telemetry sample."""
        if self.tick >= self.next_heartbeat_tick:
            self.client.heartbeat()
            self.next_heartbeat_tick = self.tick + HEARTBEAT_EVERY_TICKS
        if not self.triggered and self.tick >= self.lead_ticks:
            self.trigger()
        if self.tick % COMMAND_POLL_EVERY_TICKS == 0:
            self.answer_commands()
        self.client.telemetry(self.drive.advance())
        self.tick += 1

    def trigger(self) -> None:
        """The scenario happens: upload the clip and report what the vehicle knows."""
        scenario = self.scenario
        speed = self.drive.speed_kmh
        evidence = None
        if scenario.clip is not None:
            clip = (CLIPS_DIR / f"{scenario.clip}.wav").read_bytes()
            key = self.client.upload(f"{scenario.name}-{scenario.clip}.wav", clip)
            evidence = {"audio": key}
            self.log(f"Uploaded the microphone clip ({len(clip) // 1024} KiB).")

        if scenario.event is not None:
            fields: dict[str, Any] = {
                "scenario": scenario.title,
                "speed_kmh": round(speed, 1),
            }
            if scenario.description:
                fields["description"] = scenario.description.format(speed=speed)
            if evidence:
                fields["evidence"] = evidence
            self.client.event(scenario.event, scenario.severity, **fields)
            self.log(f"Reported a {scenario.event} event.")
        elif evidence:
            self.client.event("audio_clip", scenario=scenario.title, evidence=evidence)
            self.log("Reported the clip for the audio model to analyse.")

        # Only now, so a request that failed above is tried again next tick.
        self.triggered = True
        if scenario.speed_after_kmh == 0.0:
            self.drive.halt()
        elif scenario.speed_after_kmh is not None:
            self.drive.brake_hard(scenario.speed_after_kmh)

    def answer_commands(self) -> None:
        """Obey and acknowledge each command staff have sent."""
        for command in self.client.pending_commands():
            name = command["command"]
            limit_kmh = COMMAND_SPEED_LIMIT_KMH.get(name)
            if limit_kmh is None:
                self.client.ack(str(command["command_id"]), "REJECTED")
                self.log(f"Received {name}, which this vehicle cannot do.")
                continue
            self.client.ack(str(command["command_id"]))
            self.drive.limit(limit_kmh)
            self.commands_obeyed.append(name)
            self.log(f"Received {name} and acknowledged it.")

    def finish(self) -> None:
        self.client.disconnect()


def new_run_id(scenario: Scenario) -> str:
    return f"standin-{scenario.name}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--scenario", choices=sorted(SCENARIOS))
    parser.add_argument("--list", action="store_true", help="describe the scenarios")
    parser.add_argument("--url", default="http://localhost:8000", help="the platform")
    parser.add_argument("--tenant", default="t-acme")
    parser.add_argument("--vehicle", default="carla-01")
    parser.add_argument("--run-id", help="default: named after the scenario and time")
    parser.add_argument(
        "--lead",
        type=float,
        default=8.0,
        metavar="SECONDS",
        help="how long the vehicle drives before the scenario happens",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=120.0,
        metavar="SECONDS",
        help="how long to run in all; 0 runs until Ctrl-C",
    )
    parser.add_argument(
        "--no-sign-in",
        action="store_true",
        help="name the tenant in a header instead of signing in as the edge agent",
    )
    args = parser.parse_args()
    if not args.list and not args.scenario:
        parser.error("choose a --scenario, or --list to see them")
    return args


def describe_scenarios() -> str:
    lines = []
    for scenario in SCENARIOS.values():
        outcome = (
            f"raises {scenario.expect!r}" if scenario.expect else "raises no alert"
        )
        if scenario.needs_model:
            outcome += f" once audio model {scenario.needs_model} is deployed"
        lines.append(f"{scenario.name}: {scenario.title}; {outcome}")
        lines.append(f"    {scenario.story}")
    return "\n".join(lines)


def main() -> None:
    args = parse_args()
    if args.list:
        print(describe_scenarios())
        return
    scenario = SCENARIOS[args.scenario]
    client = VehicleClient(
        HttpTransport(args.url),
        args.tenant,
        args.vehicle,
        args.run_id or new_run_id(scenario),
    )
    if not args.no_sign_in:
        client.sign_in()
    run = ScenarioRun(client, scenario, lead_s=args.lead)
    say(f"{args.vehicle} · {scenario.title} · run {client.run_id}")
    say(scenario.story)
    if scenario.expect:
        say(f"Expect this alert in about {args.lead:.0f} s: {scenario.expect}.")
        if scenario.needs_model:
            say(
                f"Audio model {scenario.needs_model} or later must be deployed: "
                "earlier versions were not taught this sound."
            )
        say(
            "A vehicle keeps one open alert of each type: resolve an earlier one, or `make reset`."
        )
    else:
        say("Expect no alert.")

    ticks = round(args.duration / TICK_S) if args.duration > 0 else None
    next_tick = time.monotonic()
    last_warning = None
    try:
        while ticks is None or run.tick < ticks:
            try:
                run.step()
                last_warning = None
            except AgentError as error:
                # Carry on: the platform may only be restarting. Say it once.
                if str(error) != last_warning:
                    last_warning = str(error)
                    say(f"warning: {error}")
                run.tick += 1
            next_tick += TICK_S
            time.sleep(max(0.0, next_tick - time.monotonic()))
    except KeyboardInterrupt:
        say()
    finally:
        try:
            run.finish()
            say(f"{args.vehicle} disconnected.")
        except AgentError as error:
            say(f"warning: {error}")


if __name__ == "__main__":
    try:
        main()
    except AgentError as error:
        raise SystemExit(f"error: {error}") from None
