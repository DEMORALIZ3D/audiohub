from app.models import Track


def test_stream_disables_gzip_and_reports_accurate_mime_types(client, auth_user, db, tmp_path):
    _, headers = auth_user
    m4a_file = tmp_path / "song.m4a"
    payload = b"\x00\x00\x00\x18ftypM4A " + b"\xab" * 4096
    m4a_file.write_bytes(payload)

    track = Track(
        id="test_m4a_track",
        title="Studio Upload",
        artist="Chez",
        album="Uploads",
        duration_seconds=120,
        source_type="upload",
        source_id="test_m4a_track",
        local_path=str(m4a_file),
        is_cached=True,
        is_uploaded=True,
        file_size_bytes=len(payload),
    )
    db.add(track)
    db.commit()

    head_res = client.head(f"/api/v1/stream/{track.id}", headers=headers)
    assert head_res.status_code == 200
    assert head_res.headers.get("content-type") == "audio/mp4"
    assert head_res.headers.get("accept-ranges") == "bytes"

    get_res = client.get(
        f"/api/v1/stream/{track.id}",
        headers={**headers, "Accept-Encoding": "gzip"},
    )
    assert get_res.status_code == 200
    assert "gzip" not in (get_res.headers.get("content-encoding") or "").lower()
    assert get_res.headers.get("content-type") == "audio/mp4"
    assert get_res.content == payload


def test_missing_apk_returns_404_not_html(client, monkeypatch, tmp_path):
    from app import main as app_main
    monkeypatch.setattr(app_main, "find_apk_file", lambda: None)

    res = client.get("/audiohub.apk")
    assert res.status_code == 404
    assert "text/html" not in (res.headers.get("content-type") or "").lower()


def test_stream_quality_low_passes_quality_and_serves_range(client, auth_user, sample_track, sample_audio_file, monkeypatch):
    _, headers = auth_user
    captured_qualities = []

    from app.services.audio_streamer import audio_streamer
    orig_stream_track = audio_streamer.stream_track

    async def spy_stream_track(track, request, db, force_refresh=False, quality="normal"):
        captured_qualities.append(quality)
        return await orig_stream_track(track, request, db, force_refresh=force_refresh, quality=quality)

    monkeypatch.setattr(audio_streamer, "stream_track", spy_stream_track)

    res = client.get(
        f"/api/v1/stream/{sample_track.id}?quality=low",
        headers={**headers, "Range": "bytes=0-127"},
    )
    assert res.status_code == 206
    assert len(res.content) == 128
    assert captured_qualities == ["low"]


def test_apk_info_includes_version_and_sha256(client, monkeypatch, tmp_path):
    import json
    from app import main as app_main

    apk_path = tmp_path / "audiohub.apk"
    apk_bytes = b"PK\x03\x04dummy-apk-payload"
    apk_path.write_bytes(apk_bytes)
    (tmp_path / "apk_meta.json").write_text(
        json.dumps({"version_code": 5, "version_name": "1.3.0"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(app_main, "find_apk_file", lambda: apk_path)

    res = client.get("/api/v1/download/apk/info")
    assert res.status_code == 200
    data = res.json()
    assert data["available"] is True
    assert data["version_code"] == 5
    assert data["version_name"] == "1.3.0"
    assert len(data["sha256"]) == 64
    assert data["sha256_short"] == data["sha256"][:12]
