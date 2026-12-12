import sys
import time

import carla

c = carla.Client("127.0.0.1", 2000)
c.set_timeout(5)
w = c.get_world()
m = w.get_map()
(v,) = [
    a
    for a in w.get_actors().filter("vehicle.*")
    if a.attributes.get("role_name") == "cmpe281-carla"
]
if sys.argv[1] == "release":
    v.set_simulate_physics(True)
    v.apply_control(carla.VehicleControl(brake=1, hand_brake=True))
    v.set_autopilot(False)
    sys.exit()
if "Town10HD" not in m.name:
    raise SystemExit("Use Town10HD for this staged scene")
p = m.get_spawn_points()[22]
lane = m.get_waypoint(p.location)
p = lane.transform
p.location.z += 0.16
for x in range(4, 27):
    q = p.location + p.get_forward_vector() * x - p.get_right_vector() * 3.4
    l = m.get_waypoint(q)
    if (
        l.is_junction
        or l.lane_id * lane.lane_id >= 0
        or l.transform.location.distance(q) > 0.65
    ):
        raise SystemExit("Ambulance lane check failed")
    if any(
        a.id != v.id and a.get_location().distance(q) < 4
        for a in w.get_actors().filter("vehicle.*")
    ):
        raise SystemExit("Ambulance lane occupied")
v.set_autopilot(False)
v.apply_control(carla.VehicleControl(brake=1, hand_brake=True))
v.set_target_velocity(carla.Vector3D())
v.set_target_angular_velocity(carla.Vector3D())
v.set_simulate_physics(False)
v.set_transform(p)
time.sleep(0.4)
print("Staged", v.get_transform())
