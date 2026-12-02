"""Team bridge endpoints (protected by X-Sim-Key).

simulator/team_bridge.py reads the team platform's API (vehicles, telemetry, alerts) and calls these
endpoints, so the team's vehicles and alerts appear on the dashboard. The team's code and databases are
not changed. Linked tenants are named "... (team)" and each linked alert keeps the team's alert id in
evidence.team_alert_id.
"""
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import text

from .auth import sim_key
from .db import rows, tx
from .rules import OPEN_STATUSES
from .util import dumps, json_response

router = APIRouter(prefix="/api/v1/sim/team", tags=["team bridge"], dependencies=[Depends(sim_key)])

TEAM_SUFFIX = " (team)"

# team alert_type -> dashboard type
TYPE_MAP = {
    "Collision Detected": "collision",
    "Harsh Braking": "harsh_braking",
    "Emergency Audio Detected": "emergency_siren",
    "Glass Break-in Detected": "glass_break",
    "Vehicle Alarm Triggered": "vehicle_alarm",
    "Vehicle Disconnected": "vehicle_disconnected",
    "Low Tire Pressure": "low_tire_pressure",
    "Low Battery": "low_battery",
    "Low Fuel": "low_fuel",
}

# team status -> dashboard status
STATUS_MAP = {
    "ACTIVE": "open", "OCCURRED": "open", "REPORTED": "open", "OPEN": "open",
    "ACKNOWLEDGED": "acknowledged", "DISPATCHED": "dispatched",
    "RESOLVED": "resolved", "FALSE_ALARM": "false_alarm",
}
RANK = {"open": 0, "acknowledged": 1, "assigned": 1, "dispatched": 2, "resolved": 3, "false_alarm": 3}


def dashboard_severity(team_type: str, team_severity: str) -> str:
    if team_type == "Collision Detected" and team_severity == "high":
        return "critical"
    return team_severity if team_severity in ("high", "medium", "low") else "medium"


class TeamVehicle(BaseModel):
    vehicle_id: str
    name: str | None = None


class TeamTenant(BaseModel):
    tenant_id: str
    vehicles: list[TeamVehicle] = Field(max_length=500)


class RegisterIn(BaseModel):
    tenants: list[TeamTenant] = Field(max_length=50)


@router.post("/register")
def register(body: RegisterIn):
    """Create the team's tenants, vehicles and one fleet operator per tenant (idempotent)."""
    with tx(None, "platform_admin") as c:
        for t in body.tenants:
            c.execute(text("INSERT INTO tenant (tenant_id, name, vehicle_quota) VALUES (:t,:n,50) "
                           "ON CONFLICT (tenant_id) DO NOTHING"),
                      {"t": t.tenant_id, "n": t.tenant_id + TEAM_SUFFIX})
            c.execute(text("INSERT INTO app_user VALUES (:e,:t,'fleet_operator',:n) ON CONFLICT DO NOTHING"),
                      {"e": f"operator@{t.tenant_id}.team", "t": t.tenant_id,
                       "n": f"Team operator ({t.tenant_id})"})
            for v in t.vehicles:
                c.execute(text("INSERT INTO vehicle (vehicle_id, tenant_id, name, run_id) "
                               "VALUES (:v,:t,:n,'team') ON CONFLICT (vehicle_id) DO NOTHING"),
                          {"v": v.vehicle_id, "t": t.tenant_id, "n": v.name or v.vehicle_id})
    return {"tenants": len(body.tenants), "vehicles": sum(len(t.vehicles) for t in body.tenants)}


class TeamAlert(BaseModel):
    team_alert_id: str
    tenant_id: str
    vehicle_id: str
    alert_type: str
    category: str | None = None
    severity: str
    status: str
    created_at: datetime
    description: str | None = None


class AlertsIn(BaseModel):
    alerts: list[TeamAlert] = Field(max_length=500)


@router.post("/alerts")
def sync_alerts(body: AlertsIn):
    """Insert new team alerts; move a dashboard alert forward when the team has moved it further."""
    created = advanced = skipped = 0
    with tx(None, "platform_admin") as c:
        for a in body.alerts:
            team_status = STATUS_MAP.get(a.status.upper(), "open")
            cur = c.execute(text("SELECT alert_id, status FROM alert WHERE evidence->>'team_alert_id' = :id"),
                            {"id": a.team_alert_id}).first()
            if cur is None:
                veh = c.execute(text("SELECT tenant_id, x, y FROM vehicle WHERE vehicle_id=:v"),
                                {"v": a.vehicle_id}).first()
                if veh is None or veh[0] != a.tenant_id:
                    skipped += 1
                    continue
                closed = team_status in ("resolved", "false_alarm")
                c.execute(text("""INSERT INTO alert (tenant_id, vehicle_id, type, severity, status, x, y, evidence,
                                  event_ts, created_at, updated_at, first_delivered_at, ack_at, resolved_at)
                                  VALUES (:t,:v,:ty,:s,:st,:x,:y,CAST(:e AS jsonb),:ts,:ts,now(),
                                          CASE WHEN :closed THEN now() END,
                                          CASE WHEN :ack THEN now() END,
                                          CASE WHEN :closed THEN now() END)"""),
                          {"t": a.tenant_id, "v": a.vehicle_id,
                           "ty": TYPE_MAP.get(a.alert_type, a.alert_type.lower().replace(" ", "_")),
                           "s": dashboard_severity(a.alert_type, a.severity), "st": team_status,
                           "x": veh[1], "y": veh[2], "ts": a.created_at, "closed": closed,
                           "ack": team_status != "open",
                           "e": dumps({"source": "team", "team_alert_id": a.team_alert_id,
                                       "team_type": a.alert_type, "team_category": a.category,
                                       "description": a.description})})
                created += 1
            elif RANK.get(team_status, 0) > RANK.get(cur[1], 0) and cur[1] in OPEN_STATUSES:
                c.execute(text("""UPDATE alert SET status=:st, version=version+1, updated_at=now(),
                                  ack_at=COALESCE(ack_at, now()),
                                  resolved_at=CASE WHEN :st IN ('resolved','false_alarm') THEN now() END
                                  WHERE alert_id=:id"""), {"st": team_status, "id": cur[0]})
                c.execute(text("INSERT INTO alert_action (alert_id, tenant_id, actor, action, from_status, "
                               "to_status, note) VALUES (:id, :t, 'team-platform', 'sync', :f, :to, :n)"),
                          {"id": cur[0], "t": a.tenant_id, "f": cur[1], "to": team_status,
                           "n": "Status changed on the team platform"})
                advanced += 1
    return {"created": created, "advanced": advanced, "skipped": skipped}


@router.get("/alerts")
def linked_alerts(limit: int = 500):
    """Dashboard status of every linked alert, so the bridge can write status changes back."""
    with tx(None, "platform_admin") as c:
        data = rows(c.execute(text("""SELECT evidence->>'team_alert_id' AS team_alert_id, tenant_id, status,
                                      updated_at FROM alert WHERE evidence ? 'team_alert_id'
                                      ORDER BY updated_at DESC LIMIT :l"""), {"l": min(limit, 2000)}))
    return json_response(data)
