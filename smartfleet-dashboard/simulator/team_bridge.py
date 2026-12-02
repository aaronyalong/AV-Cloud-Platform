"""Team bridge: show the team platform's vehicles and alerts on the SmartFleet dashboard.

    python team_bridge.py                 # read only: team -> dashboard
    python team_bridge.py --write-back    # also send dashboard acknowledge/resolve/false alarm to the team

Every 2 s it reads the team API (default http://localhost:8000, `make demo`) for each tenant:
  GET /api/v1/vehicles, GET /api/v1/telemetry (latest sample), GET /api/v1/alerts
and sends them to the dashboard API (default http://localhost:8100):
  POST /api/v1/sim/team/register, POST /api/v1/sim/telemetry, POST /api/v1/sim/team/alerts
It changes no team code. With --write-back it calls the team's own PATCH /api/v1/alerts/{id}.
"""
import argparse
import os
import time
from datetime import datetime, timedelta, timezone

import requests

TEAM = os.getenv("TEAM_API", "http://localhost:8000")
DASH = os.getenv("SIM_API", "http://localhost:8100")
KEY = os.getenv("SIM_API_KEY", "sim-local-key")
X_OFFSET, SCALE = 50.0, 1.6   # team cars circle (0, 0) at 40-85 m; this centres and spreads them on the map
# dashboard status -> team status, for --write-back
TO_TEAM = {"acknowledged": "ACKNOWLEDGED", "assigned": "ACKNOWLEDGED", "dispatched": "DISPATCHED",
           "resolved": "RESOLVED", "false_alarm": "FALSE_ALARM"}
TEAM_RANK = {"ACTIVE": 0, "OCCURRED": 0, "REPORTED": 0, "OPEN": 0, "ACKNOWLEDGED": 1, "DISPATCHED": 2,
             "RESOLVED": 3, "FALSE_ALARM": 3}

s = requests.Session()


def team_get(tenant: str, path: str, **params):
    r = s.get(f"{TEAM}{path}", headers={"X-Tenant-Id": tenant}, params=params, timeout=5)
    r.raise_for_status()
    return r.json()


def dash_post(path: str, body: dict):
    r = s.post(f"{DASH}{path}", headers={"X-Sim-Key": KEY}, json=body, timeout=5)
    r.raise_for_status()
    return r.json()


def cycle(tenants: list[str], write_back: bool, registered: set) -> str:
    vehicles, samples, alerts = {}, [], []
    for t in tenants:
        vehicles[t] = team_get(t, "/api/v1/vehicles")["vehicles"]
    new = {(t, v["vehicle_id"]) for t, vs in vehicles.items() for v in vs} - registered
    if new:
        dash_post("/api/v1/sim/team/register", {"tenants": [
            {"tenant_id": t, "vehicles": [{"vehicle_id": v["vehicle_id"], "name": v.get("name")} for v in vs]}
            for t, vs in vehicles.items()]})
        registered |= new

    now = datetime.now(timezone.utc)
    for t, vs in vehicles.items():
        for v in vs:
            pts = team_get(t, "/api/v1/telemetry", vehicle_id=v["vehicle_id"],
                           **{"from": (now - timedelta(seconds=10)).isoformat(), "to": now.isoformat()},
                           fields="speed_kmh,x,y,heading_deg", max_points=5000)["points"]
            if pts:
                p = pts[-1]
                samples.append({"vehicle_id": v["vehicle_id"], "ts": p["ts"], "x": p["x"] * SCALE + X_OFFSET,
                                "y": p["y"] * SCALE, "speed_kmh": p["speed_kmh"], "heading": p.get("heading_deg") or 0})
        for a in team_get(t, "/api/v1/alerts", limit=200)["alerts"]:
            alerts.append({"team_alert_id": a["alert_id"], "tenant_id": t, "vehicle_id": a["vehicle_id"],
                           "alert_type": a["alert_type"], "category": a.get("category"),
                           "severity": a["severity"], "status": a["status"], "created_at": a["created_at"],
                           "description": a.get("description")})
    if samples:
        dash_post("/api/v1/sim/telemetry", {"samples": samples})
    res = dash_post("/api/v1/sim/team/alerts", {"alerts": alerts}) if alerts else {"created": 0, "advanced": 0}

    sent = 0
    if write_back:
        team_status = {a["team_alert_id"]: a["status"] for a in alerts}
        r = s.get(f"{DASH}/api/v1/sim/team/alerts", headers={"X-Sim-Key": KEY}, timeout=5)
        r.raise_for_status()
        for d in r.json():
            want = TO_TEAM.get(d["status"])
            have = team_status.get(d["team_alert_id"])
            if want and have and TEAM_RANK.get(want, 0) > TEAM_RANK.get(have, 0):
                s.patch(f"{TEAM}/api/v1/alerts/{d['team_alert_id']}", headers={"X-Tenant-Id": d["tenant_id"]},
                        json={"status": want}, timeout=5).raise_for_status()
                sent += 1
    n = sum(len(vs) for vs in vehicles.values())
    return (f"{n} vehicles, {len(samples)} positions, {len(alerts)} team alerts "
            f"(+{res['created']} new, {res['advanced']} updated)" + (f", {sent} sent back" if write_back else ""))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenants", default="t-acme,t-beta", help="team tenant ids (comma separated)")
    ap.add_argument("--write-back", action="store_true", help="send dashboard status changes to the team API")
    ap.add_argument("--interval", type=float, default=2.0)
    ap.add_argument("--once", action="store_true", help="run one cycle and exit")
    a = ap.parse_args()
    tenants = [t.strip() for t in a.tenants.split(",") if t.strip()]
    print(f"Team bridge: {TEAM} -> {DASH}, tenants {tenants}, write-back {'on' if a.write_back else 'off'}")
    registered: set = set()
    while True:
        try:
            print(time.strftime("%H:%M:%S"), cycle(tenants, a.write_back, registered), flush=True)
        except requests.RequestException as e:
            print(time.strftime("%H:%M:%S"), "waiting:", e.__class__.__name__, str(e)[:120], flush=True)
        if a.once:
            break
        time.sleep(a.interval)


if __name__ == "__main__":
    main()
