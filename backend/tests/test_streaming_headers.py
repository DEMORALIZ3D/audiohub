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
