"""Measure the running platform, for the report's evaluation section.

    make demo ARGS="--calm"        # in one terminal
    make reset                     # in another, so no old alert is in the way
    uv run python scripts/measure.py
    uv run python scripts/measure.py --url http://<address>:8000 --trials 50

It acts as the vehicle carla-01 through the same HTTP calls a CARLA bridge
makes, and reads the results back through the API staff pages use. Three
things are measured:

1. Scenario to alert: the time from a vehicle sending an event until the
   alert can be read from the API. Once for an event that names what happened
   (a collision), and once for a sound clip the audio model has to classify.
2. Exactly-once storage: every message is sent several times, from several
   connections at once, and the stored telemetry samples and events are
   counted.
3. Connectivity: how long after its last heartbeat a vehicle is shown Stale,
   then Offline, and how soon its disconnect alert follows.

The numbers describe the machine it runs against. Run `make reset` afterwards
to clear what it stored.
"""

import argparse
import random
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

from workers.agent import AgentError, HttpTransport, VehicleClient

CLIPS_DIR = Path(__file__).parent.parent / "workers/src/workers/audio_clips"
# A sound clip per trial, in turn. Each raises a different type of alert.
CLIPS = ("siren-1", "car_horn-1", "glass_breaking-1")
STAFF_EMAIL = "operator@example.com"
SAMPLE = {
    "speed_kmh": 30.0,
    "x": 10.0,
    "y": 20.0,
    "heading_deg": 90.0,
    "throttle": 0.2,
    "brake": 0.0,
    "steer": 0.0,
}
POLL_S = 0.02
ALERT_TIMEOUT_S = 15.0


class Staff:
    """A signed-in member of staff, reading and resolving through the API."""

    def __init__(self, transport: HttpTransport, email: str) -> None:
        self.transport = transport
        _, reply = transport("POST", "/api/v1/auth/login", json_body={"email": email})
        self.headers = {"Authorization": f"Bearer {reply['token']}"}

    def get(self, path: str, **params: str) -> tuple[int, dict]:
        return self.transport("GET", path, params=params, headers=self.headers)

    def resolve(self, alert_id: str) -> None:
        self.transport(
            "PATCH",
            f"/api/v1/alerts/{alert_id}",
            json_body={"status": "RESOLVED", "note": "measurement"},
            headers=self.headers,
        )

    def open_alerts(self, vehicle_id: str) -> list[dict]:
        _, reply = self.get("/api/v1/alerts", vehicle_id=vehicle_id, active_only="true")
        return reply["alerts"]

    def status(self, vehicle_id: str) -> str:
        _, reply = self.get("/api/v1/vehicles")
        return next(
            v["status"] for v in reply["vehicles"] if v["vehicle_id"] == vehicle_id
        )


def summarise(label: str, seconds: list[float]) -> str:
    ms = sorted(1000 * s for s in seconds)
    p95 = ms[min(len(ms) - 1, round(0.95 * (len(ms) - 1)))]
    return (
        f"{label}: n={len(ms)}, median {statistics.median(ms):.0f} ms,"
        f" 95th percentile {p95:.0f} ms, min {ms[0]:.0f} ms, max {ms[-1]:.0f} ms"
    )


def time_to_alert(vehicle: VehicleClient, staff: Staff, message: dict) -> float:
    """Send the event and wait for the alert that carries its id."""
    path = f"/api/v1/alerts/{message['msg_id']}"
    started = time.perf_counter()
    vehicle.post(message)
    while True:
        status, _ = staff.get(path)
        elapsed = time.perf_counter() - started
        if status == 200:
            staff.resolve(message["msg_id"])
            return elapsed
        if elapsed > ALERT_TIMEOUT_S:
            raise SystemExit(
                f"No alert within {ALERT_TIMEOUT_S:.0f} s. Is the detection"
                " worker running, and is audio model 1.0 or later deployed?"
            )
        time.sleep(POLL_S)


def measure_alert_latency(vehicle: VehicleClient, staff: Staff, trials: int) -> None:
    print(f"\n1. Scenario to alert ({trials} trials each)")
    vehicle.heartbeat()
    reported = [
        time_to_alert(
            vehicle,
            staff,
            vehicle.message("event", {"type": "collision", "severity": "high"}),
        )
        for _ in range(trials)
    ]
    print(summarise("   Event that names what happened", reported))

    heard = []
    for trial in range(trials):
        vehicle.heartbeat()  # this part outlasts the 30 s a heartbeat covers
        name = CLIPS[trial % len(CLIPS)]
        key = vehicle.upload(
            f"{name}-{trial}.wav", (CLIPS_DIR / f"{name}.wav").read_bytes()
        )
        event = {"type": "audio_clip", "evidence": {"audio": key}}
        # The detector looks for new clips once a second. Start at a random
        # point in that second, or every trial would wait the same time.
        time.sleep(random.random())
        heard.append(time_to_alert(vehicle, staff, vehicle.message("event", event)))
    print(summarise("   Sound clip the audio model classifies", heard))


def measure_exactly_once(
    vehicle: VehicleClient, staff: Staff, messages: int, copies: int, connections: int
) -> None:
    print(
        f"\n2. Exactly-once storage ({messages} telemetry samples and {messages}"
        f" events, each sent {copies} times over {connections} connections)"
    )
    now = datetime.now(UTC)
    unique = []
    for n in range(messages):
        # Half a second apart, as a vehicle sends them, ending now.
        ts = now - timedelta(seconds=0.5 * (messages - n))
        unique.append(vehicle.message("telemetry", SAMPLE, ts))
        unique.append(vehicle.message("event", {"type": "probe"}, ts))
    sends = unique * copies
    random.shuffle(sends)

    started = time.perf_counter()
    with ThreadPoolExecutor(connections) as pool:
        outcomes = list(pool.map(vehicle.post, sends))
    elapsed = time.perf_counter() - started
    counts = {outcome: outcomes.count(outcome) for outcome in sorted(set(outcomes))}

    window = (now - timedelta(minutes=30)).isoformat()
    _, telemetry = staff.get(
        "/api/v1/telemetry",
        vehicle_id=vehicle.vehicle_id,
        run_id=vehicle.run_id,
        **{"from": window},
    )
    _, events = staff.get(
        "/api/v1/events",
        vehicle_id=vehicle.vehicle_id,
        run_id=vehicle.run_id,
        limit="500",
    )
    probes = [e for e in events["events"] if e.get("type") == "probe"]
    print(f"   Sent {len(sends)} messages in {elapsed:.1f} s; replies: {counts}")
    print(
        f"   Stored: {telemetry['total_samples']} telemetry samples and"
        f" {len(probes)} events; expected {messages} and {messages}"
    )
    print(f"   Throughput: {len(sends) / elapsed:.0f} messages a second")
    if telemetry["total_samples"] != messages or len(probes) != messages:
        raise SystemExit("   FAILED: a message was stored twice or lost")


def measure_connectivity(vehicle: VehicleClient, staff: Staff) -> None:
    print("\n3. Connectivity after the last heartbeat (takes about 100 s)")
    vehicle.heartbeat()
    last = time.perf_counter()
    seen = "ONLINE"
    while seen != "OFFLINE":
        time.sleep(0.25)
        status = staff.status(vehicle.vehicle_id)
        if status != seen:
            waited = time.perf_counter() - last
            print(f"   {seen} to {status} after {waited:.1f} s")
            seen = status
    offline = time.perf_counter()
    while not any(
        alert["alert_type"] == "Vehicle Disconnected"
        for alert in staff.open_alerts(vehicle.vehicle_id)
    ):
        time.sleep(0.25)
    print(
        f"   Disconnect alert {time.perf_counter() - offline:.1f} s after it showed OFFLINE"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--tenant", default="t-acme")
    parser.add_argument("--vehicle", default="carla-01")
    parser.add_argument("--trials", type=int, default=30, help="alerts to time")
    parser.add_argument("--messages", type=int, default=300, help="of each kind")
    parser.add_argument("--copies", type=int, default=3, help="sends of each message")
    parser.add_argument("--connections", type=int, default=8)
    parser.add_argument("--skip-connectivity", action="store_true")
    args = parser.parse_args()

    transport = HttpTransport(args.url)
    run_id = f"measure-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    vehicle = VehicleClient(transport, args.tenant, args.vehicle, run_id)
    try:
        vehicle.sign_in()
        staff = Staff(transport, STAFF_EMAIL)
        blocking = staff.open_alerts(args.vehicle)
        if blocking:
            types = ", ".join(sorted({a["alert_type"] for a in blocking}))
            raise SystemExit(
                f"{args.vehicle} has open alerts ({types}), and a vehicle keeps"
                " one open alert of each type. Run `make reset` first."
            )
        print(f"Measuring {args.url} as {args.tenant}/{args.vehicle}, run {run_id}")
        measure_alert_latency(vehicle, staff, args.trials)
        measure_exactly_once(
            vehicle, staff, args.messages, args.copies, args.connections
        )
        if not args.skip_connectivity:
            measure_connectivity(vehicle, staff)
    except AgentError as error:
        raise SystemExit(f"error: {error}") from None
    print("\nDone. Run `make reset` to clear what this stored.")


if __name__ == "__main__":
    main()
