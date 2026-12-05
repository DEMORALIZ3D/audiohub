import hashlib
import io
import json
import xml.etree.ElementTree as ET
from unittest.mock import AsyncMock, patch

from PIL import Image

from app.models import ListeningHistory, Playlist, Track


def _subsonic_params(user, extra=None, fmt="json"):
    base = {"u": user.username, "p": "UserPass123", "v": "1.16.1", "c": "PyTest", "f": fmt}
    if extra:
        base.update(extra)
    return base


def test_subsonic_key_management_and_auth_methods(client, auth_user):
    user, headers = auth_user

    # 1. User settings key endpoint
    res = client.get("/api/v1/auth/subsonic-key", headers=headers)
    assert res.status_code == 200
    old_key = res.json()["subsonic_api_key"]
    assert len(old_key) == 32

    # 2. Auth via apiKey
    r_api = client.get("/rest/tokenInfo", params={"apiKey": old_key, "f": "json"})
    assert r_api.status_code == 200
    assert r_api.json()["subsonic-response"]["tokenInfo"]["username"] == user.username

    # 3. Auth via MD5 token + salt + formPost
    salt = "testsalt99"
    token = hashlib.md5((old_key + salt).encode("utf-8")).hexdigest()
    r_post = client.post(
        "/rest/getUser.view",
        data={"u": user.username, "t": token, "s": salt, "f": "json"},
    )
    assert r_post.status_code == 200
    body = r_post.json()["subsonic-response"]
    assert body["status"] == "ok"
    assert body["user"]["username"] == user.username
    assert body["user"]["streamRole"] is True

    # 4. Regenerate invalidates old MD5 key
    regen = client.post("/api/v1/auth/subsonic-key/regenerate", headers=headers)
    assert regen.status_code == 200
    new_key = regen.json()["subsonic_api_key"]
    assert new_key != old_key

    r_old = client.get("/rest/tokenInfo", params={"apiKey": old_key, "f": "json"})
    assert r_old.json()["subsonic-response"]["status"] == "failed"
    assert r_old.json()["subsonic-response"]["error"]["code"] == 40


def test_xml_and_jsonp_and_extensions(client, auth_user):
    user, _ = auth_user

    # Default XML without f param
    res_xml = client.get("/rest/getOpenSubsonicExtensions", params={"apiKey": user.subsonic_api_key})
    assert res_xml.status_code == 200
    assert "application/xml" in res_xml.headers["content-type"]
    root = ET.fromstring(res_xml.text)
    assert root.attrib["status"] == "ok"
    assert root.attrib["openSubsonic"] == "true"
    ext_names = [el.attrib["name"] for el in root.findall("{http://subsonic.org/restapi}openSubsonicExtensions")]
    assert "apiKeyAuthentication" in ext_names
    assert "songLyrics" in ext_names

    # JSONP
    res_jsonp = client.get(
        "/rest/getMusicFolders",
        params={"apiKey": user.subsonic_api_key, "f": "jsonp", "callback": "cbFunc"},
    )
    assert res_jsonp.status_code == 200
    assert res_jsonp.text.startswith("cbFunc(")
    assert '"Library"' in res_jsonp.text


def test_uploads_visibility_and_virtual_album(client, auth_user, create_user, db):
    user1, _ = auth_user
    user2 = create_user(username="chez", password="ChezPassword1")

    t_pub = Track(
        id="upl_pub_1",
        title="Shared Track",
        artist="Family Band",
        album="",
        duration_seconds=180,
        source_type="local",
        is_uploaded=True,
        uploader_id=user2.id,
        is_private=False,
    )
    t_priv = Track(
        id="upl_priv_1",
        title="Chez Private Demo",
        artist="Chez",
        album="",
        duration_seconds=210,
        source_type="local",
        is_uploaded=True,
        uploader_id=user2.id,
        is_private=True,
    )
    db.add_all([t_pub, t_priv])
    db.commit()

    # user2 sees both uploads in Uploaded Music virtual album
    res_u2 = client.get(
        "/rest/getAlbum.view",
        params={"apiKey": user2.subsonic_api_key, "id": "upl_library", "f": "json"},
    )
    ids_u2 = [s["id"] for s in res_u2.json()["subsonic-response"]["album"]["song"]]
    assert "upl_pub_1" in ids_u2
    assert "upl_priv_1" in ids_u2

    # user1 sees only public upload, never user2's private upload
    res_u1 = client.get(
        "/rest/getAlbum.view",
        params={"apiKey": user1.subsonic_api_key, "id": "upl_library", "f": "json"},
    )
    ids_u1 = [s["id"] for s in res_u1.json()["subsonic-response"]["album"]["song"]]
    assert "upl_pub_1" in ids_u1
    assert "upl_priv_1" not in ids_u1

    # user1 cannot stream user2's private upload
    res_stream_priv = client.get(
        "/rest/stream",
        params={"apiKey": user1.subsonic_api_key, "id": "upl_priv_1", "f": "json"},
    )
    assert res_stream_priv.json()["subsonic-response"]["status"] == "failed"
    assert res_stream_priv.json()["subsonic-response"]["error"]["code"] == 70


def test_search3_bulk_upsert_and_playlists_and_star(client, auth_user, db):
    user, _ = auth_user
    mock_search_payload = {
        "tracks": [
            {
                "id": "yt_abc12345678",
                "title": "Left Outside Alone",
                "artist": "Anastacia",
                "album": "Anastacia",
                "duration_seconds": 257,
                "cover_url": "https://i.ytimg.com/vi/abc12345678/hqdefault.jpg",
                "source_type": "youtube",
                "source_id": "abc12345678",
            }
        ],
        "artists": [{"id": "dz_artist_100", "name": "Anastacia", "fan_count": 500000}],
        "albums": [{"id": "dz_album_200", "title": "Anastacia", "artist": "Anastacia", "track_count": 12}],
        "playlists": [],
    }

    with patch("app.api.subsonic.rest.metadata_service.search", new=AsyncMock(return_value=mock_search_payload)):
        res = client.get(
            "/rest/search3.view",
            params={"apiKey": user.subsonic_api_key, "query": "Anastacia", "f": "json"},
        )
    assert res.status_code == 200
    sr = res.json()["subsonic-response"]["searchResult3"]
    assert sr["song"][0]["id"] == "yt_abc12345678"
    assert sr["artist"][0]["name"] == "Anastacia"
    assert sr["album"][0]["id"] == "dz_album_200"

    # Bulk upserted track is now in DB
    assert db.query(Track).filter(Track.id == "yt_abc12345678").first() is not None

    # Create playlist, update it, fetch it, delete it
    c_res = client.post(
        "/rest/createPlaylist.view",
        data={"apiKey": user.subsonic_api_key, "name": "Road Mix", "songId": "yt_abc12345678", "f": "json"},
    )
    pl = c_res.json()["subsonic-response"]["playlist"]
    assert pl["name"] == "Road Mix"
    assert pl["songCount"] == 1
    pl_id = pl["id"]

    u_res = client.get(
        "/rest/updatePlaylist",
        params={"apiKey": user.subsonic_api_key, "playlistId": pl_id, "name": "Road Mix 2", "f": "json"},
    )
    assert u_res.json()["subsonic-response"]["status"] == "ok"

    # Star song & artist
    s_res = client.get(
        "/rest/star.view",
        params={"apiKey": user.subsonic_api_key, "id": "yt_abc12345678", "artistId": "art_local_1", "f": "json"},
    )
    assert s_res.json()["subsonic-response"]["status"] == "ok"

    starred_res = client.get("/rest/getStarred2.view", params={"apiKey": user.subsonic_api_key, "f": "json"})
    st = starred_res.json()["subsonic-response"]["starred2"]
    assert any(s["id"] == "yt_abc12345678" for s in st["song"])
    assert any(a["id"] == "art_local_1" for a in st["artist"])

    d_res = client.get("/rest/deletePlaylist", params={"apiKey": user.subsonic_api_key, "id": pl_id, "f": "json"})
    assert d_res.json()["subsonic-response"]["status"] == "ok"
    assert db.query(Playlist).filter(Playlist.id == pl_id).first() is None


def test_lyrics_scrobble_playqueue_stream_and_cover_art(client, auth_user, sample_track, sample_audio_file, db, tmp_path):
    user, _ = auth_user

    # 1. Structured lyrics
    with patch(
        "app.api.subsonic.rest.lyrics_service.get_lyrics",
        new=AsyncMock(return_value={"synced_lyrics": "[00:01.50]First line\n[00:05.00]Second line", "plain_lyrics": None}),
    ):
        lyr_res = client.get(
            "/rest/getLyricsBySongId",
            params={"apiKey": user.subsonic_api_key, "id": sample_track.id, "f": "json"},
        )
    assert lyr_res.status_code == 200
    sl = lyr_res.json()["subsonic-response"]["lyricsList"]["structuredLyrics"][0]
    assert sl["synced"] is True
    assert sl["line"][0] == {"start": 1500, "value": "First line"}
    assert sl["line"][1] == {"start": 5000, "value": "Second line"}

    # 2. Scrobble & play queue
    sc_res = client.get(
        "/rest/scrobble.view",
        params={"apiKey": user.subsonic_api_key, "id": sample_track.id, "submission": "true", "f": "json"},
    )
    assert sc_res.json()["subsonic-response"]["status"] == "ok"
    assert db.query(ListeningHistory).filter(ListeningHistory.user_id == user.id, ListeningHistory.track_id == sample_track.id).count() >= 1

    pq_save = client.post(
        "/rest/savePlayQueue",
        data={"apiKey": user.subsonic_api_key, "id": sample_track.id, "current": sample_track.id, "position": "12345", "f": "json"},
    )
    assert pq_save.json()["subsonic-response"]["status"] == "ok"

    pq_get = client.get("/rest/getPlayQueue", params={"apiKey": user.subsonic_api_key, "f": "json"})
    pq = pq_get.json()["subsonic-response"]["playQueue"]
    assert pq["current"] == sample_track.id
    assert pq["position"] == 12345
    assert pq["entry"][0]["id"] == sample_track.id

    # 3. Stream HTTP 206 & download
    r_range = client.get(
        "/rest/stream.view",
        params={"apiKey": user.subsonic_api_key, "id": sample_track.id},
        headers={"Range": "bytes=0-63"},
    )
    assert r_range.status_code == 206
    assert len(r_range.content) == 64

    r_dl = client.get(
        "/rest/download",
        params={"apiKey": user.subsonic_api_key, "id": sample_track.id},
    )
    assert r_dl.status_code == 200
    assert "attachment;" in r_dl.headers.get("content-disposition", "")

    # 4. Cover art proxy cache + resize + placeholder fallback
    img = Image.new("RGB", (300, 300), color=(200, 50, 50))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    sample_track.cover_url = "https://example.com/test_cover.png"
    db.commit()

    class _MockResp:
        status_code = 200
        headers = {"content-type": "image/png"}
        content = png_bytes

    class _MockClient:
        async def get(self, *args, **kwargs):
            return _MockResp()

    with patch("app.api.subsonic.rest.settings.CACHE_DIR", tmp_path), patch(
        "app.api.subsonic.rest.get_http_client", return_value=_MockClient()
    ):
        cov_res = client.get("/rest/getCoverArt", params={"id": sample_track.id, "size": "128"})
        assert cov_res.status_code == 200
        assert cov_res.headers["content-type"] == "image/jpeg"
        loaded = Image.open(io.BytesIO(cov_res.content))
        assert loaded.size == (128, 128)

        # Fallback placeholder on missing ID
        fb_res = client.get("/rest/getCoverArt", params={"id": "nonexistent_cover_999"})
        assert fb_res.status_code == 200
        assert fb_res.headers["content-type"] == "image/png"
