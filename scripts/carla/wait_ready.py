import time

import carla

deadline = time.monotonic() + 120
while time.monotonic() < deadline:
    try:
        client = carla.Client("127.0.0.1", 2000)
        client.set_timeout(3)
        version = client.get_server_version()
        world = client.get_world()
        frame = world.wait_for_tick(3).frame
        print(f"CARLA {version} ready, frame {frame}.")
        break
    except RuntimeError:
        time.sleep(1)
else:
    raise SystemExit("No response from CARLA on port 2000 within two minutes.")
