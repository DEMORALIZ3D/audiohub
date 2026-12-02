from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ...database import get_db
from ...models import User
from ...services.telemetry_service import telemetry_service
from .admin import require_admin

router = APIRouter()


class ClientEventItem(BaseModel):
    ts: Optional[float] = None
    user_id: Optional[str] = None
    username: Optional[str] = None
    device_name: Optional[str] = None
    network_type: Optional[str] = None
    track_id: Optional[str] = None
    is_uploaded: Optional[bool] = False
    event_type: str
    level: str = "info"
    duration_ms: Optional[float] = 0.0
    details: Optional[str] = ""


class ClientEventsBatch(BaseModel):
    events: List[ClientEventItem]


@router.post("/telemetry/client-events")
async def ingest_client_events(payload: ClientEventsBatch):
    items: List[Dict[str, Any]] = [e.model_dump() for e in payload.events]
    inserted = telemetry_service.record_playback_events_sync(items)
    return {"status": "ok", "accepted": inserted}


@router.get("/admin/telemetry/summary")
def get_telemetry_summary(
    window: str = Query("24h", pattern="^(24h|7d)$"),
    db: Session = Depends(get_db),
    admin: User = Depends(require_admin),
):
    hours = 168 if window == "7d" else 24
    users = db.query(User.id, User.display_name, User.username).all()
    user_map = {u.id: (u.display_name or u.username or u.id) for u in users}
    return telemetry_service.get_summary(window_hours=hours, user_names=user_map)


@router.get("/admin/telemetry/events")
def get_telemetry_events(
    category: Optional[str] = None,
    level: Optional[str] = None,
    user_id: Optional[str] = None,
    limit: int = Query(100, ge=1, le=300),
    admin: User = Depends(require_admin),
):
    return {
        "events": telemetry_service.get_events(
            category=category or None,
            level=level or None,
            user_id=user_id or None,
            limit=limit,
        )
    }


@router.delete("/admin/telemetry/clear")
def clear_telemetry(admin: User = Depends(require_admin)):
    telemetry_service.clear_all()
    return {"status": "cleared"}
