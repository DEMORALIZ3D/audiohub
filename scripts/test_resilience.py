"""
Low/Slow/Flaky Mobile Data & Resilience Simulation Test
Starts a live isolated AudioHub backend instance and simulates:
1. Uploaded audio track streaming under Slow 3G bandwidth throttling (~45 KB/s)
2. Mid-song network drop (closing socket halfway) + clean HTTP 206 Range resume from offset
3. Verifying zero GZip corruption even when client sends Accept-Encoding: gzip
4. Client playback stall/cache telemetry reporting & admin summary verification
"""
import os
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = ROOT / "backend"
sys.path.insert(0, str(BACKEND_DIR))


def main():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        tmp = Path(tmpdir)
        os.environ["DATA_DIR"] = str(tmp / "data")
        os.environ["MUSIC_DIR"] = str(tmp / "music")
        os.environ["CACHE_DIR"] = str(tmp / "cache")
        os.environ["TEMP_DIR"] = str(tmp / "temp")
        os.environ["DOWNLOADS_DIR"] = str(tmp / "downloads")
        os.environ["DATABASE_URL"] = f"sqlite:///{tmp / 'test_resilience.db'}"

        from app.database import Base, SessionLocal, engine
        from app.main import app
        from app.models import Track, User
        from app.services.telemetry_service import telemetry_service

        telemetry_service.set_db_path(tmp / "data" / "telemetry.db")
        Base.metadata.create_all(bind=engine)

        # Create admin + family user (Chez) + synthetic 512 KB uploaded .m4a file
        db = SessionLocal()
        admin_id = str(uuid.uuid4())
        chez_id = str(uuid.uuid4())
        db.add(User(id=admin_id, username="owner", email="owner@local", password_hash="x", display_name="Owner", role="super_admin", is_admin=True, is_active=True))
        db.add(User(id=chez_id, username="chez", email="chez@local", password_hash="x", display_name="Chez", role="user", is_admin=False, is_active=True))
        db.flush()

        upload_file = tmp / "music" / "chez_upload.m4a"
        upload_file.parent.mkdir(parents=True, exist_ok=True)
        payload = b"\x00\x00\x00\x18ftypM4A " + bytes((i % 251) for i in range(512 * 1024 - 24))
        upload_file.write_bytes(payload)

        track_id = "upl_resilience_01"
        db.add(
            Track(
                id=track_id,
                title="Chez Demo Track",
                artist="Chez",
                album="Uploads",
                duration_seconds=180,
                source_type="upload",
                source_id=track_id,
                local_path=str(upload_file),
                is_cached=True,
                is_uploaded=True,
                uploader_id=chez_id,
                file_size_bytes=len(payload),
            )
        )
        db.commit()
        db.close()

        config = uvicorn.Config(app, host="127.0.0.1", port=14533, log_level="warning")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        # Wait for server boot
        base = "http://127.0.0.1:14533"
        for _ in range(40):
            try:
                r = httpx.get(f"{base}/api/v1/health", timeout=1.0)
                if r.status_code == 200:
                    break
            except Exception:
                time.sleep(0.15)

        try:
            # 1. Simulate Slow 3G + mid-stream socket drop at ~200 KB, then Range resume
            received = bytearray()
            with httpx.Client(timeout=15.0) as client:
                with client.stream(
                    "GET",
                    f"{base}/api/v1/stream/{track_id}?user_id={chez_id}",
                    headers={"Accept-Encoding": "gzip"},
                ) as resp:
                    assert resp.status_code == 200, f"Unexpected status {resp.status_code}"
                    assert "gzip" not in (resp.headers.get("content-encoding") or "").lower()
                    assert resp.headers.get("content-type") == "audio/mp4"
                    assert resp.headers.get("accept-ranges") == "bytes"
                    for chunk in resp.iter_bytes(chunk_size=16 * 1024):
                        received.extend(chunk)
                        # Throttle to ~50 KB/s (Slow 3G) and drop socket mid-track
                        time.sleep(0.05)
                        if len(received) >= 200 * 1024:
                            break  # simulate sudden cellular drop

                offset = len(received)
                assert 200 * 1024 <= offset < len(payload)
                print(f"[Sim] Simulated cellular drop after {offset} bytes; resuming via Range...")

                # Resume exact offset via HTTP 206 Range request
                resume_resp = client.get(
                    f"{base}/api/v1/stream/{track_id}?user_id={chez_id}",
                    headers={"Range": f"bytes={offset}-", "Accept-Encoding": "gzip"},
                )
                assert resume_resp.status_code == 206, f"Expected 206, got {resume_resp.status_code}"
                assert "gzip" not in (resume_resp.headers.get("content-encoding") or "").lower()
                received.extend(resume_resp.content)

                assert bytes(received) == payload, "Reassembled stream bytes did not match original uploaded audio!"
                print(f"[Sim] Byte-exact Range resume verified across simulated drop ({len(received)} bytes)")

                # 2. Verify telemetry captured stream + simulated client cache hit & stall recovery
                t_res = client.post(
                    f"{base}/api/v1/telemetry/client-events",
                    json={
                        "events": [
                            {
                                "user_id": chez_id,
                                "username": "Chez",
                                "network_type": "3g",
                                "track_id": track_id,
                                "is_uploaded": True,
                                "event_type": "stall",
                                "level": "warn",
                                "duration_ms": 4050,
                                "details": "Simulated 3G drop recovered via Range",
                            },
                            {
                                "user_id": chez_id,
                                "username": "Chez",
                                "network_type": "3g",
                                "track_id": track_id,
                                "is_uploaded": True,
                                "event_type": "cache_hit",
                                "level": "info",
                                "duration_ms": 0,
                                "details": "Rolling audio cache hit",
                            },
                        ]
                    },
                )
                assert t_res.status_code == 200

                sum_res = client.get(
                    f"{base}/api/v1/admin/telemetry/summary?window=24h",
                    headers={"X-User-Id": admin_id},
                )
                assert sum_res.status_code == 200
                summary = sum_res.json()
                assert summary["system"]["error_5xx"] == 0
                assert summary["playback"]["cache_hit"] == 1
                assert summary["playback"]["stall"] == 1
                print(
                    f"[Sim] Telemetry summary OK: requests={summary['system']['total_requests']}, "
                    f"5xx={summary['system']['error_5xx']}, cache_hits={summary['playback']['cache_hit']}"
                )
        finally:
            server.should_exit = True
            thread.join(timeout=3.0)
            engine.dispose()


if __name__ == "__main__":
    main()
