import pytest
from app.services.telemetry_service import telemetry_service


@pytest.fixture(autouse=True)
def isolated_telemetry_db(tmp_path):
    orig_path = telemetry_service.db_path
    telemetry_service.set_db_path(tmp_path / "test_telemetry.db")
    yield
    telemetry_service.set_db_path(orig_path)


def test_telemetry_middleware_and_client_events(client, admin_user, create_user):
    _, admin_headers = admin_user
    chez = create_user(username="chez", display_name="Chez", role="user")

    # Trigger API requests recorded by TelemetryMiddleware
    res_home = client.get("/api/v1/settings/storage", headers=admin_headers)
    assert res_home.status_code == 200

    # Ingest client playback events (Chez stall + cache_hit)
    ingest_res = client.post(
        "/api/v1/telemetry/client-events",
        json={
            "events": [
                {
                    "user_id": chez.id,
                    "username": "Chez",
                    "network_type": "3g",
                    "track_id": "upl_abc123",
                    "is_uploaded": True,
                    "event_type": "stall",
                    "level": "warn",
                    "duration_ms": 4200,
                    "details": "Silent stall detected at 01:12",
                },
                {
                    "user_id": chez.id,
                    "username": "Chez",
                    "network_type": "4g",
                    "track_id": "upl_abc123",
                    "is_uploaded": True,
                    "event_type": "cache_hit",
                    "level": "info",
                    "duration_ms": 0,
                    "details": "Instant cache playback",
                },
            ]
        },
    )
    assert ingest_res.status_code == 200
    assert ingest_res.json()["accepted"] == 2

    summary_res = client.get("/api/v1/admin/telemetry/summary?window=24h", headers=admin_headers)
    assert summary_res.status_code == 200
    data = summary_res.json()
    assert data["system"]["total_requests"] >= 1
    assert data["playback"]["stall"] == 1
    assert data["playback"]["cache_hit"] == 1
    assert data["playback"]["uploaded_issues"] == 1
    assert any(u["username"] == "Chez" and u["stalls"] == 1 for u in data["per_user"])

    events_res = client.get("/api/v1/admin/telemetry/events?limit=20", headers=admin_headers)
    assert events_res.status_code == 200
    assert len(events_res.json()["events"]) >= 2

    clr_res = client.delete("/api/v1/admin/telemetry/clear", headers=admin_headers)
    assert clr_res.status_code == 200
    summary_after = client.get("/api/v1/admin/telemetry/summary?window=24h", headers=admin_headers).json()
    assert summary_after["playback"]["total"] == 0
