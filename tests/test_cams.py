import io
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
from PIL import Image

from conftest import ocean_source, spot_source
from surfslop import cams, config, fusion, net, server, spots


def _jpeg_bytes(w: int = 320, h: int = 200) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (30, 90, 140)).save(buf, "JPEG")
    return buf.getvalue()


def test_camera_registry_and_csp_invariants():
    origins = set(cams.FRAME_ORIGINS)
    for spot_id, entries in cams.SPOT_CAMS.items():
        assert spot_id in spots.BY_ID, f"unknown spot {spot_id}"
        assert entries
        for cam_id, _ in entries:
            assert cam_id in cams.CAMERAS, f"unknown cam {cam_id}"
    for cam in cams.CAMERAS.values():
        assert "surfline" not in cam.label.lower() and "surfline" not in cam.page.lower()
        assert "surf-forecast" not in cam.label.lower()
        if cam.embed:
            parsed = urlsplit(cam.embed)
            origin = f"{parsed.scheme}://{parsed.netloc}"
            assert origin in origins, f"{origin} missing from FRAME_ORIGINS"
    assert cams.for_spot("steamer-lane")[0]["id"] == "usgs-cowells"
    assert cams.for_spot("ocean-beach")[0]["id"] == "ocean-beach"
    assert cams.for_spot("half-moon-bay")[0]["id"] == "surfers-beach"
    assert cams.for_spot("waddell-creek") == []


def test_snapshot_validates_and_resizes_via_pillow(monkeypatch):
    big = _jpeg_bytes(1920, 1080)
    monkeypatch.setattr(net, "get", lambda url, ttl=0: (big, 1798647000.0))
    body, fetched = cams.snapshot("usgs-cowells")
    assert fetched == 1798647000.0
    img = Image.open(io.BytesIO(body))
    assert img.format == "JPEG" and img.size == (cams.MAX_WIDTH, 720)

    # Non-image payload is rejected cleanly.
    monkeypatch.setattr(net, "get", lambda url, ttl=0: (b"<html>not an image</html>", 1.0))
    with pytest.raises(net.FetchError):
        cams.snapshot("usgs-cowells")

    # Camera without a static snapshot raises FetchError.
    with pytest.raises(net.FetchError):
        cams.snapshot("surfers-beach")


def test_ocean_beach_stream_resolves_dynamic_video_id_and_falls_back(monkeypatch):
    payload = json.dumps({"status": "live", "videoId": "xBuCfLV9_Tk", "embed": True}).encode()
    monkeypatch.setattr(net, "get", lambda url, ttl=0: (payload, 1.0))
    info = cams.stream_info("ocean-beach")
    assert info["embed_url"] == "https://www.youtube-nocookie.com/embed/xBuCfLV9_Tk?autoplay=1&mute=1&playsinline=1&rel=0"

    # Offline / invalid videoId falls back to oceanbeachsurfcam.com/embed.
    bad = json.dumps({"status": "offline", "videoId": "../evil", "embed": True}).encode()
    monkeypatch.setattr(net, "get", lambda url, ttl=0: (bad, 1.0))
    assert cams.stream_info("ocean-beach")["embed_url"] == "https://oceanbeachsurfcam.com/embed"


def test_webcoos_hls_and_stills_require_token_and_resolve_cleanly(monkeypatch):
    no_tok = config.Config()
    assert not cams.for_spot("steamer-lane", no_tok)[0]["has_stream"]
    assert not cams.for_spot("steamer-lane", no_tok)[1]["has_stream"]
    assert not cams.for_spot("capitola", no_tok)[0]["has_snapshot"]
    assert cams.stream_info("sc-wharf", no_tok)["kind"] is None

    seen_auth = []

    def fake_webcoos_get(path, token):
        seen_auth.append((path, token))
        if path.startswith("assets/"):
            return {
                "feeds": [{"products": [{"services": [{"data": {"properties": {"connections": [
                    {"protocol": "dash", "url": "https://stage-ams.srv.axds.co/stream/manifest.mpd"},
                    {"protocol": "hls", "url": "https://stage-ams.srv.axds.co/stream/adaptive/cencoos/santacruzwharf/hls.m3u8"},
                ]}}}]}]}]
            }
        return {
            "results": [
                {"data": {"extents": {"temporal": {"min": "2026-12-30T16:00:00+00:00"}},
                          "properties": {"url": "https://s3.us-west-2.amazonaws.com/webcoos/older.jpg"}}},
                {"data": {"extents": {"temporal": {"min": "2026-12-30T17:25:00+00:00"}},
                          "properties": {"url": "https://s3.us-west-2.amazonaws.com/webcoos/newest.jpg"}}},
            ]
        }

    monkeypatch.setattr(cams, "_webcoos_get", fake_webcoos_get)
    fetched_urls = []
    jpeg = _jpeg_bytes(640, 360)
    monkeypatch.setattr(net, "get", lambda url, ttl=0: fetched_urls.append(url) or (jpeg, 1798648000.0))

    with_tok = config.Config(webcoos_token="secret-test-token")
    # Cowells stays an honest USGS snapshot; Santa Cruz Wharf tab carries the matching WebCOOS still + HLS stream.
    lane_cams = cams.for_spot("steamer-lane", with_tok)
    assert lane_cams[0]["id"] == "usgs-cowells" and not lane_cams[0]["has_stream"]
    assert lane_cams[1]["id"] == "sc-wharf" and lane_cams[1]["has_stream"] is True
    assert cams.for_spot("capitola", with_tok)[0]["has_snapshot"] is True
    info = cams.stream_info("sc-wharf", with_tok)
    assert info["kind"] == "hls" and info["hls_url"].endswith("/santacruzwharf/hls.m3u8")
    # Cached on second call (only one asset lookup).
    assert cams.stream_info("sc-wharf", with_tok)["hls_url"] == info["hls_url"]
    assert sum(1 for p, _ in seen_auth if p.startswith("assets/")) == 1

    body, ts = cams.snapshot("sc-wharf", with_tok)
    assert ts == 1798648000.0 and body[:2] == b"\xff\xd8"
    assert fetched_urls == ["https://s3.us-west-2.amazonaws.com/webcoos/newest.jpg"]

    monkeypatch.setenv("SURFSLOP_WEBCOOS_TOKEN", "env-token")
    assert config.load().webcoos_token == "env-token"


def test_server_cam_endpoints_and_csp(monkeypatch):
    def forecast(spot, cfg=None, refresh=False, public=False):
        data = fusion.fuse(spot, [spot_source("surfforecast", 3, 5), ocean_source("nws", 6, 14, 300)], tides=[], stored={})
        data.update(tide_station="Santa Cruz", buoys=[], off=["surfline"], now=data["hours"][12], public=public)
        return data

    monkeypatch.setattr(fusion, "forecast", forecast)
    jpeg = _jpeg_bytes(400, 225)
    monkeypatch.setattr(net, "get", lambda url, ttl=0: (
        (json.dumps({"status": "live", "videoId": "xBuCfLV9_Tk", "embed": True}).encode(), 1.0)
        if url.endswith("/api/event") else (jpeg, 1798647000.0)
    ))

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/v1/forecast/steamer-lane?hours=0", timeout=10) as r:
            csp = r.headers["Content-Security-Policy"]
            assert "default-src 'self'" in csp and "frame-src " in csp and "https://www.youtube-nocookie.com" in csp
            assert "media-src 'self' blob: https://*.srv.axds.co" in csp and "https://*.srv.axds.co" in csp
            data = json.loads(r.read())
            assert data["cams"][0]["id"] == "usgs-cowells" and data["cams"][0]["snapshot_url"] == "/v1/cam/usgs-cowells.jpg"

        with urllib.request.urlopen(base + "/static/hls.light.min.js", timeout=10) as r:
            assert r.status == 200 and len(r.read()) > 10000

        cfg = config.load()
        cfg.webcoos_token = "never-leak-this-token"
        config.save(cfg)
        with urllib.request.urlopen(base + "/v1/status", timeout=10) as r:
            assert b"never-leak-this-token" not in r.read()

        with urllib.request.urlopen(base + "/v1/cam/usgs-cowells.jpg", timeout=10) as r:
            assert r.status == 200 and r.headers["Content-Type"] == "image/jpeg"
            assert r.headers["X-Cam-Fetched"] == "1798647000"
            assert r.read()[:2] == b"\xff\xd8"

        with urllib.request.urlopen(base + "/v1/cam/ocean-beach/stream", timeout=10) as r:
            info = json.loads(r.read())
            assert "youtube-nocookie.com/embed/xBuCfLV9_Tk" in info["embed_url"]

        for bad_path in ("/v1/cam/nope.jpg", "/v1/cam/nope/stream"):
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(base + bad_path, timeout=10)
            assert err.value.code == 404 and json.loads(err.value.read())["error"]["code"] == "unknown_cam"
    finally:
        httpd.shutdown()
