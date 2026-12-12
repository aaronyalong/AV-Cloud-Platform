"""Small CARLA-to-platform demo agent. Requires a reserved registered vehicle."""

import argparse
import json
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from queue import SimpleQueue
from threading import Event, Thread
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

import carla


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--api", required=True)
    p.add_argument("--vehicle", required=True, help="Registered ID reserved for CARLA")
    p.add_argument("--tenant", default="t-acme")
    p.add_argument("--seconds", type=float, default=0, help="0 runs until Ctrl+C")
    p.add_argument("--token-file", type=Path, help="Optional demo bearer token")
    args = p.parse_args()
    if (args.tenant, args.vehicle) != ("t-acme", "carla-01"):
        p.error("These scenes require t-acme / carla-01")
    base = args.api.rstrip("/")
    headers = {"Content-Type": "application/json", "X-Tenant-Id": args.tenant}
    if args.token_file:
        headers["Authorization"] = "Bearer " + args.token_file.read_text().strip()

    def request(method, path, body=None):
        payload = None if body is None else json.dumps(body).encode()
        req = Request(base + path, data=payload, headers=headers, method=method)
        with urlopen(req, timeout=5) as response:
            return json.load(response)

    vehicles = request("GET", "/api/v1/vehicles")["vehicles"]
    if args.vehicle not in {v["vehicle_id"] for v in vehicles}:
        raise SystemExit(
            "Vehicle not registered in this tenant. Ask the EC2 operator to provision it."
        )

    client = carla.Client("127.0.0.1", 2000)
    client.set_timeout(30)
    if client.get_server_version() != client.get_client_version():
        raise SystemExit("CARLA client/server version mismatch")
    world = client.get_world()
    run_id = "carla-" + uuid4().hex[:12]
    pending = deque()
    collisions = SimpleQueue()
    actor = sensor = None
    spectator = world.get_spectator()
    old_view = spectator.get_transform()
    camera_stop = Event()
    camera_thread = None

    from scenes import Scenes

    scenes = Scenes(world, args.api, run_id, collisions, headers)

    def follow_camera():
        # Keep rendering responsive independently of cloud HTTP requests.
        while not camera_stop.is_set():
            try:
                world.wait_for_tick(2.0)
                if camera_stop.is_set():
                    break
                transform = actor.get_transform()
                if scenes.side:
                    spectator.set_transform(
                        carla.Transform(
                            transform.location
                            + transform.get_right_vector() * 6
                            + carla.Location(z=2.3),
                            carla.Rotation(pitch=-13, yaw=transform.rotation.yaw - 90),
                        )
                    )
                    continue
                spectator.set_transform(
                    carla.Transform(
                        transform.location
                        - transform.get_forward_vector() * 7
                        + carla.Location(z=4),
                        carla.Rotation(pitch=-18, yaw=transform.rotation.yaw),
                    )
                )
            except RuntimeError as exc:
                if not camera_stop.is_set():
                    print(f"Camera follow stopped: {exc}", flush=True)
                break

    def enqueue(channel, data):
        if len(pending) >= 2000:
            raise RuntimeError(
                "Network backlog limit reached; stopping demo instead of silently dropping data"
            )
        pending.append(
            {
                "schema": "sv.v1",
                "msg_id": str(uuid4()),
                "tenant_id": args.tenant,
                "vehicle_id": args.vehicle,
                "run_id": run_id,
                "ts": datetime.now(UTC).isoformat(),
                "channel": channel,
                "data": data,
            }
        )

    def flush():
        while pending:
            result = request("POST", "/internal/v1/ingest", pending[0])
            if result.get("outcome") not in {
                "telemetry",
                "heartbeat",
                "event",
                "cmd-ack",
                "disconnect",
                "duplicate",
            }:
                raise RuntimeError("Unexpected ingestion result: " + str(result))
            pending.popleft()

    if any(
        v.attributes.get("role_name") == "cmpe281-carla"
        for v in world.get_actors().filter("vehicle.*")
    ):
        raise SystemExit(
            "A demo vehicle already exists. Stop the previous agent first."
        )
    try:
        bp = world.get_blueprint_library().find("vehicle.tesla.model3")
        bp.set_attribute("role_name", "cmpe281-carla")
        for spawn in world.get_map().get_spawn_points():
            actor = world.try_spawn_actor(bp, spawn)
            if actor:
                break
        if not actor:
            raise RuntimeError("No free spawn point")
        sensor = world.spawn_actor(
            world.get_blueprint_library().find("sensor.other.collision"),
            carla.Transform(),
            attach_to=actor,
        )
        sensor.listen(scenes.contact)
        actor.set_autopilot(True)
        scenes.start(actor)
        camera_thread = Thread(
            target=follow_camera, name="carla-follow-camera", daemon=True
        )
        camera_thread.start()
        start = time.monotonic()
        heartbeat_at = poll_at = log_at = -100.0
        handled = set()
        print(
            json.dumps(
                {"run_id": run_id, "vehicle": args.vehicle, "map": world.get_map().name}
            ),
            flush=True,
        )
        while not args.seconds or time.monotonic() - start < args.seconds:
            tick = time.monotonic()
            transform = actor.get_transform()
            velocity = actor.get_velocity()
            control = actor.get_control()
            speed = 3.6 * (velocity.x**2 + velocity.y**2 + velocity.z**2) ** 0.5
            enqueue(
                "telemetry",
                {
                    "speed_kmh": speed,
                    "x": transform.location.x,
                    "y": transform.location.y,
                    "heading_deg": transform.rotation.yaw % 360,
                    "throttle": control.throttle,
                    "brake": control.brake,
                    "steer": control.steer,
                },
            )
            if tick - heartbeat_at >= 10:
                enqueue(
                    "heartbeat",
                    {"agent_version": "carla-demo-1", "buffer_depth": len(pending)},
                )
                heartbeat_at = tick
            while not collisions.empty():
                enqueue("event", collisions.get())
            try:
                flush()
                if tick - poll_at >= 1:
                    poll_at = tick
                    path = "/internal/v1/vehicles/" + args.vehicle + "/commands"
                    for command in request("GET", path + "?status=SENT&limit=100")[
                        "commands"
                    ]:
                        cid = command["command_id"]
                        if cid not in handled:
                            if command["command"] == "PULL_OVER":
                                # Demo behavior is braking to a stop, not a lane-change planner.
                                actor.set_autopilot(False)
                                actor.apply_control(carla.VehicleControl(brake=1.0))
                            elif command["command"] == "SLOW_DOWN":
                                client.get_trafficmanager().vehicle_percentage_speed_difference(
                                    actor, 75
                                )
                            else:
                                continue
                            handled.add(cid)
                        request("POST", path + "/" + cid + "/ack", {"status": "ACKED"})
                        print(
                            "Applied and acknowledged " + command["command"], flush=True
                        )
                if tick - log_at >= 5:
                    print(
                        f"{args.vehicle}: {speed:.1f} km/h; cloud accepted telemetry; pending={len(pending)}",
                        flush=True,
                    )
                    log_at = tick
            except HTTPError as exc:
                if 400 <= exc.code < 500:
                    raise RuntimeError(
                        f"API rejected request: {exc.code} {exc.read().decode()}"
                    ) from exc
                print(
                    f"API unavailable ({exc.code}); retaining messages for retry",
                    flush=True,
                )
            except (URLError, TimeoutError) as exc:
                print(
                    f"Network issue; retaining {len(pending)} messages: {exc}",
                    flush=True,
                )
            time.sleep(max(0, 0.5 - (time.monotonic() - tick)))
    except KeyboardInterrupt:
        print("Stopping demo", flush=True)
    finally:
        scenes.close()
        camera_stop.set()
        if camera_thread:
            camera_thread.join()
        if sensor:
            sensor.stop()
            sensor.destroy()
        if actor:
            actor.destroy()
        spectator.set_transform(old_view)
        if actor:
            enqueue("disconnect", {})
            try:
                flush()
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"Final messages could not be delivered: {exc}", flush=True)
        if pending:
            recovery = Path(__file__).with_name("unsent-" + run_id + ".json")
            recovery.write_text(json.dumps(list(pending), indent=2))
            print("Undelivered messages saved to " + str(recovery), flush=True)


if __name__ == "__main__":
    main()
