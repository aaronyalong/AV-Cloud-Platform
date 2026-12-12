import socket
import threading
import time
import winsound
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import carla

CLIPS = Path(__file__).resolve().parents[2] / "workers/src/workers/audio_clips"
DATA = {
    "collision": ("Collision with a stopped car", "glass_breaking-1"),
    "siren": ("Emergency vehicle approaching", "siren-1"),
    "break-in": ("Parked vehicle break-in", "glass_breaking-2"),
}


class Scenes:
    def __init__(self, w, base, run, q, headers):
        self.headers = headers
        self.w, self.base, self.run, self.q = w, base, run, q
        self.side = False
        self.stop = threading.Event()
        self.hit = threading.Event()
        self.target = None
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 19816))
        self.sock.settimeout(0.3)
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def start(self, v):
        self.v = v
        self.thread.start()
        print("Local scenes ready")

    def close(self):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(12)
        self.sock.close()

    def contact(self, event):
        if event.other_actor.id == self.target and not self.hit.is_set():
            self.hit.set()
            self.emit("collision")

    def emit(self, name):
        title, clip = DATA[name]
        winsound.PlaySound(
            str(CLIPS / (clip + ".wav")),
            winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
        )
        data = {
            "type": "audio_clip",
            "scenario": title,
            "evidence": {"audio": self.key},
        }
        if name == "collision":
            data.update(
                type="collision",
                severity="high",
                description="CARLA detected contact with the stopped car. Prerecorded glass sound illustrates the impact.",
            )
        self.q.put(data)
        print("Playback started and event queued:", title, self.key)

    def loop(self):
        while not self.stop.is_set():
            try:
                raw, addr = self.sock.recvfrom(64)
            except TimeoutError:
                continue
            name = raw.decode("ascii", "ignore")
            if name not in DATA:
                continue
            self.sock.sendto(
                b"Starting local scene. Watch CARLA and check the agent log.", addr
            )
            try:
                self.play(name)
            except (OSError, RuntimeError, ValueError) as e:
                print("Scene error:", e)

    def play(self, name):
        clip = CLIPS / (DATA[name][1] + ".wav")
        self.key = f"t-acme/{self.run}/carla-01/audio/{name}-{time.time_ns()}.wav"
        req = Request(
            self.base + "/api/v1/media/upload?" + urlencode({"key": self.key}),
            data=clip.read_bytes(),
            headers={**self.headers, "Content-Type": "audio/wav"},
            method="PUT",
        )
        with urlopen(req, timeout=6) as r:
            r.read()
        v = self.v
        v.set_autopilot(False)
        v.apply_control(carla.VehicleControl(brake=1))
        other = None
        try:
            if self.stop.wait(2):
                return
            t = v.get_transform()
            f, r = t.get_forward_vector(), t.get_right_vector()
            lib = self.w.get_blueprint_library()

            def pose(x, y, z, yaw=0):
                return carla.Transform(
                    t.location + f * x + r * y + carla.Location(z=z),
                    carla.Rotation(yaw=t.rotation.yaw + yaw),
                )

            if name == "collision":
                other = self.w.spawn_actor(
                    lib.find("vehicle.tesla.model3"), pose(8, 0, 0.2)
                )
                other.set_simulate_physics(False)
                self.hit.clear()
                self.target = other.id
                v.apply_control(carla.VehicleControl(throttle=0.65))
                v.set_target_velocity(f * 6)
                if not self.hit.wait(4):
                    raise RuntimeError("No physical contact detected")
                self.stop.wait(3)
            else:
                walk = name == "break-in"
                self.side = walk
                bp = lib.find(
                    "walker.pedestrian.0001" if walk else "vehicle.ford.ambulance"
                )

                def path(a):
                    return (
                        pose(0.65, 4.5 - 3 * a, 1, -90)
                        if walk
                        else pose(23 - 19 * a, -3.4, 0.15, 180)
                    )

                other = self.w.spawn_actor(bp, path(0))
                other.set_simulate_physics(False)
                if not walk:
                    other.set_light_state(
                        carla.VehicleLightState(
                            carla.VehicleLightState.Special1
                            | carla.VehicleLightState.Special2
                        )
                    )
                    self.emit(name)
                start = time.monotonic()
                while not self.stop.is_set():
                    a = min(1, (time.monotonic() - start) / (3 if walk else 4))
                    other.set_transform(path(a))
                    if a >= 1:
                        break
                    self.stop.wait(0.016)
                if self.stop.is_set():
                    return
                if walk:
                    self.emit(name)
                self.stop.wait(5 if walk else 2)
        finally:
            self.target = None
            self.side = False
            v.apply_control(carla.VehicleControl(brake=1))
            if other:
                other.destroy()
            print("Scene finished. Car held at stop.")
