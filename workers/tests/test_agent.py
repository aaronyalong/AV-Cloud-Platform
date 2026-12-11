"""The stand-in vehicle agent: its motion, its scenarios, and its HTTP calls."""

import ast
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from avdata.alerts import resolve_alert_type
from avdata.ingest import ALERT_FOR_EVENT
from avdata.messages import TelemetryData
from workers import agent
from workers.agent import (
    BLOCK_CORNERS,
    CLIPS_DIR,
    SCENARIOS,
    AgentError,
    Drive,
    HttpTransport,
    VehicleClient,
)
from workers.audio import available_versions, load_model
from workers.detection import ALERT_FOR_SOUND, MIN_CONFIDENCE


def test_agent_needs_only_the_standard_library():
    """The file is meant to be copied next to CARLA without this repository."""
    tree = ast.parse(Path(agent.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module.split(".")[0])
    assert imported <= sys.stdlib_module_names


def test_every_scenario_expects_the_alert_the_platform_would_raise():
    def alert_from(version: str, clip: bytes) -> str | None:
        label, confidence = load_model(version).classify(clip)
        heard = ALERT_FOR_SOUND.get(label)
        return heard[0] if heard and confidence >= MIN_CONFIDENCE else None

    for scenario in SCENARIOS.values():
        if scenario.event is not None:
            assert ALERT_FOR_EVENT[scenario.event] == scenario.expect, scenario.name
        elif scenario.clip is not None:
            clip = (CLIPS_DIR / f"{scenario.clip}.wav").read_bytes()
            for version in available_versions():
                taught = scenario.needs_model is None or version >= scenario.needs_model
                expected = scenario.expect if taught else None
                assert alert_from(version, clip) == expected, (scenario.name, version)
        if scenario.expect is not None:
            resolve_alert_type(scenario.expect)  # a type the alert pages know


def test_drive_stays_on_the_block_and_sends_valid_telemetry():
    drive = Drive(cruise_kmh=36.0)  # 5 m per tick
    xs = [x for x, _ in BLOCK_CORNERS]
    ys = [y for _, y in BLOCK_CORNERS]
    headings = set()
    for _ in range(200):  # two laps
        sample = drive.advance()
        TelemetryData.model_validate(sample)
        on_edge = sample["x"] in (min(xs), max(xs)) or sample["y"] in (min(ys), max(ys))
        assert on_edge, sample
        headings.add(sample["heading_deg"])
    assert headings == {0.0, 90.0, 180.0, 270.0}


def test_drive_obeys_limits_and_brakes_no_faster_than_it_can():
    drive = Drive(cruise_kmh=40.0)
    drive.limit(15.0)
    speeds = [drive.advance()["speed_kmh"] for _ in range(8)]
    assert speeds[:2] == [34.0, 28.0]  # 12 km/h a second
    assert speeds[-1] == 15.0
    drive.limit(40.0)  # a later, higher limit doesn't lift a lower one
    assert drive.advance()["speed_kmh"] == 15.0

    drive.limit(0.0)
    for _ in range(4):
        stopped = drive.advance()
    assert (stopped["speed_kmh"], stopped["throttle"]) == (0.0, 0.0)
    assert drive.advance()["x"] == stopped["x"]


def test_hard_braking_shows_in_telemetry_then_the_vehicle_speeds_up_again():
    drive = Drive(cruise_kmh=45.0)
    drive.brake_hard(8.0)
    samples = [drive.advance() for _ in range(3)]
    assert [s["speed_kmh"] for s in samples] == [30.0, 15.0, 8.0]
    assert all(s["brake"] == 1.0 for s in samples)
    after = drive.advance()
    assert (after["speed_kmh"], after["brake"]) == (12.0, 0.0)


class Platform(BaseHTTPRequestHandler):
    """Answers as the API would: 202 for a message, 403 for anything else."""

    seen: ClassVar[list[dict]] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Platform.seen.append(
            {
                "path": self.path,
                "tenant": self.headers.get("X-Tenant-Id"),
                "body": json.loads(body),
            }
        )
        self._reply(202, {"outcome": "heartbeat"})

    def do_GET(self):
        self._reply(403, {"detail": "not allowed"})

    def _reply(self, status: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args) -> None:
        pass


def test_http_transport_sends_messages_and_reports_refusals():
    server = HTTPServer(("127.0.0.1", 0), Platform)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        client = VehicleClient(HttpTransport(url), "t-acme", "carla-01", "run-1")
        assert client.heartbeat() == "heartbeat"
        (request,) = Platform.seen
        assert (request["path"], request["tenant"]) == ("/internal/v1/ingest", "t-acme")
        message = request["body"]
        assert message["schema"] == "sv.v1"
        assert (message["vehicle_id"], message["run_id"], message["channel"]) == (
            "carla-01",
            "run-1",
            "heartbeat",
        )
        with pytest.raises(AgentError, match=r"refused \(403\): not allowed"):
            client.pending_commands()
    finally:
        server.shutdown()
        server.server_close()

    with pytest.raises(AgentError, match="cannot reach"):
        VehicleClient(HttpTransport(url, timeout_s=2), "t-acme", "v", "r").heartbeat()
    with pytest.raises(AgentError, match="http://"):
        HttpTransport("file:///etc/passwd")
