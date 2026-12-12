$python=Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
& $python -c "import carla; c=carla.Client('127.0.0.1',2000); c.set_timeout(5); v,=[a for a in c.get_world().get_actors().filter('vehicle.*') if a.attributes.get('role_name')=='cmpe281-carla']; v.set_autopilot(True)"
