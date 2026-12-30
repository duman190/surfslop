"""Free, public coastal webcams: live JPEG snapshots and integrated live streams.

Every camera here is a free public feed (USGS public-domain CoastCams, NOAA/IOOS WebCOOS,
San Mateo County Harbor District, and public community YouTube streams — never Surfline's
paywalled cams). Snapshots are fetched server-side, validated through Pillow (JPEG/PNG only),
and cached briefly on disk so the web page never loads third-party images on page load. Live
streams (YouTube embeds or native WebCOOS HLS video) are only mounted when a user clicks Play.
"""

from __future__ import annotations

import io
import json
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from PIL import Image

from . import config, net
from .spots import Spot

SNAPSHOT_TTL = 180       # seconds to cache a fetched JPEG snapshot
EVENT_TTL = 60           # seconds to cache dynamic YouTube live-stream lookup
WEBCOOS_HLS_TTL = 6 * 3600
WEBCOOS_STILL_TTL = 120
MAX_WIDTH = 1280
_YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_WEBCOOS_API = "https://app.webcoos.org/webcoos/api/v1"

# Exact origins permitted in Content-Security-Policy for integrated live streams.
FRAME_ORIGINS = (
    "https://www.youtube-nocookie.com",
    "https://oceanbeachsurfcam.com",
)
HLS_ORIGINS = (
    "https://*.srv.axds.co",
)

_webcoos_cache: dict[str, tuple[float, str]] = {}
_webcoos_lock = threading.Lock()


@dataclass(frozen=True)
class Camera:
    id: str
    label: str
    credit: str
    page: str
    snapshot: str | None = None
    embed: str | None = None
    stream_label: str = ""
    stream_page: str | None = None      # external live video page when no embedded/HLS stream is available
    dynamic: str | None = None          # optional stream resolver ("ocean-beach")
    webcoos_hls: str | None = None      # WebCOOS asset slug for live HLS stream (requires webcoos_token)
    webcoos_still: str | None = None    # WebCOOS asset slug for 1-minute still JPEG (requires webcoos_token)


CAMERAS = {c.id: c for c in (
    Camera(
        id="usgs-cowells",
        label="Cowells & Point Santa Cruz",
        credit="USGS CoastCam",
        page="https://www.usgs.gov/centers/pacific-coastal-and-marine-science-center/science/santa-cruz-cowells-beach",
        snapshot="https://cmgp-coastcam.s3-us-west-2.amazonaws.com/cameras/dreaminn/latest/c2_snap.jpg",
    ),
    Camera(
        id="sc-wharf",
        label="Santa Cruz Wharf",
        credit="WebCOOS · CeNCOOS",
        page="https://webcoos.org/cameras/santacruzwharf",
        snapshot="https://cmgp-coastcam.s3-us-west-2.amazonaws.com/cameras/dreaminn/latest/c1_snap.jpg",
        stream_label="Santa Cruz Wharf live (WebCOOS)",
        stream_page="https://webcoos.org/cameras/santacruzwharf",
        webcoos_hls="santacruzwharf",
        webcoos_still="santacruzwharf",
    ),
    Camera(
        id="capitola-wharf",
        label="Capitola Wharf",
        credit="WebCOOS · CeNCOOS",
        page="https://webcoos.org/cameras/capitola_wharf",
        stream_label="Capitola Wharf live (WebCOOS)",
        stream_page="https://webcoos.org/cameras/capitola_wharf",
        webcoos_hls="capitola_wharf",
        webcoos_still="capitola_wharf",
    ),
    Camera(
        id="surfers-beach",
        label="Surfer's Beach · Half Moon Bay",
        credit="San Mateo Harbor District",
        page="https://www.smharbor.com/live-camera-feed-surfers-beach",
        stream_label="Surfer's Beach live (smharbor.com)",
        stream_page="https://www.smharbor.com/live-camera-feed-surfers-beach",
    ),
    Camera(
        id="linda-mar",
        label="Linda Mar · Pacifica State Beach",
        credit="Linda Mar Beach Cam",
        page="https://www.youtube.com/@LindaMarBeachCam/live",
        snapshot="https://i.ytimg.com/vi/TDcKozRHlKs/maxresdefault_live.jpg",
        embed="https://www.youtube-nocookie.com/embed/TDcKozRHlKs?autoplay=1&mute=1&playsinline=1&rel=0",
        stream_label="Linda Mar 24/7 live (YouTube)",
    ),
    Camera(
        id="pacifica-pier",
        label="Pacifica Pier & Sharp Park",
        credit="Chamberlin Nature",
        page="https://livecam.pacificaview.net/",
        snapshot="https://i.ytimg.com/vi/sTn-Fc9cfBo/maxresdefault_live.jpg",
        embed="https://www.youtube-nocookie.com/embed/sTn-Fc9cfBo?autoplay=1&mute=1&playsinline=1&rel=0",
        stream_label="Pacifica Pier 4K live (YouTube)",
    ),
    Camera(
        id="ocean-beach",
        label="Kelly's Cove · North Ocean Beach",
        credit="Ocean Beach Surf Cam",
        page="https://oceanbeachsurfcam.com/live",
        snapshot="https://oceanbeachsurfcam.com/snapshot.jpg",
        embed="https://oceanbeachsurfcam.com/embed",
        stream_label="Kelly's Cove 4K live (YouTube)",
        dynamic="ocean-beach",
    ),
)}

# Spot id -> ordered list of (camera_id, note). Empty note means the camera is directly on the break.
SPOT_CAMS: dict[str, tuple[tuple[str, str], ...]] = {
    # Santa Cruz
    "steamer-lane": (
        ("usgs-cowells", "Dream Inn roof"),
        ("sc-wharf", "Nearby"),
    ),
    "cowells": (
        ("usgs-cowells", ""),
        ("sc-wharf", "Nearby"),
    ),
    "mitchells-cove": (("usgs-cowells", "Nearby"),),
    "swift-street": (("usgs-cowells", "Nearby"),),
    "natural-bridges": (("usgs-cowells", "Nearby"),),
    "capitola": (
        ("capitola-wharf", ""),
        ("sc-wharf", "Nearby"),
    ),
    "privates": (
        ("capitola-wharf", "Nearby"),
        ("sc-wharf", "Nearby"),
    ),
    "the-hook": (
        ("capitola-wharf", "Nearby"),
        ("sc-wharf", "Nearby"),
    ),
    "jacks": (
        ("sc-wharf", "Nearby"),
        ("capitola-wharf", "Nearby"),
    ),
    "pleasure-point": (
        ("sc-wharf", "Nearby"),
        ("capitola-wharf", "Nearby"),
        ("usgs-cowells", "Nearby"),
    ),
    "rockview": (
        ("sc-wharf", "Nearby"),
        ("capitola-wharf", "Nearby"),
    ),
    "wind-and-sea": (("sc-wharf", "Nearby"),),
    "26th-ave": (("sc-wharf", "Nearby"),),
    "sunny-cove": (("sc-wharf", "Nearby"),),
    "blacks-beach": (("sc-wharf", "Nearby"),),
    # Half Moon Bay
    "half-moon-bay": (("surfers-beach", ""),),
    "hmb-state-beach": (("surfers-beach", "Nearby"),),
    "mavericks": (("surfers-beach", "Nearby"),),
    "montara": (
        ("surfers-beach", "Nearby"),
        ("linda-mar", "Nearby"),
    ),
    # Pacifica
    "linda-mar": (
        ("linda-mar", ""),
        ("pacifica-pier", "Nearby"),
    ),
    "linda-mar-north": (
        ("linda-mar", ""),
        ("pacifica-pier", "Nearby"),
    ),
    "pedro-point": (("linda-mar", "Nearby"),),
    "rockaway": (
        ("pacifica-pier", "Nearby"),
        ("linda-mar", "Nearby"),
    ),
    "sharp-park": (
        ("pacifica-pier", ""),
        ("linda-mar", "Nearby"),
    ),
    # San Francisco
    "ocean-beach-north": (("ocean-beach", ""),),
    "ocean-beach": (("ocean-beach", ""),),
    "ocean-beach-south": (("ocean-beach", "Nearby"),),
    "fort-point": (("ocean-beach", "Nearby"),),
}


def _webcoos_get(path: str, token: str) -> dict:
    """Authenticated GET to the WebCOOS API. Raises net.FetchError on failure; never leaks token."""
    req = urllib.request.Request(
        f"{_WEBCOOS_API}/{path.lstrip('/')}",
        headers={"Authorization": f"Token {token}", "User-Agent": net.USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return json.load(r)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise net.FetchError("WebCOOS camera service didn't answer") from e


def _resolve_webcoos_hls(slug: str, token: str) -> str | None:
    if not token:
        return None
    key = f"hls:{slug}"
    now = time.time()
    with _webcoos_lock:
        hit = _webcoos_cache.get(key)
        if hit and now - hit[0] < WEBCOOS_HLS_TTL:
            return hit[1]
    data = _webcoos_get(f"assets/{slug}/", token)
    hls = None
    for feed in data.get("feeds") or []:
        for prod in feed.get("products") or []:
            for svc in prod.get("services") or []:
                conns = ((svc.get("data") or {}).get("properties") or {}).get("connections") or []
                for conn in conns:
                    if conn.get("protocol") == "hls" and isinstance(conn.get("url"), str) and conn["url"].startswith("https://"):
                        hls = conn["url"]
                        break
    if hls:
        with _webcoos_lock:
            _webcoos_cache[key] = (now, hls)
    return hls


def _resolve_webcoos_still(slug: str, token: str, refresh: bool = False) -> str | None:
    if not token:
        return None
    key = f"still:{slug}"
    now = time.time()
    if not refresh:
        with _webcoos_lock:
            hit = _webcoos_cache.get(key)
            if hit and now - hit[0] < WEBCOOS_STILL_TTL:
                return hit[1]
    best_ts, best_url = "", None
    for window in (timedelta(minutes=30), timedelta(hours=18)):
        since = (datetime.now(timezone.utc) - window).strftime("%Y-%m-%dT%H:%M:%SZ")
        data = _webcoos_get(f"elements/?service={slug}-one-minute-stills-s3&starting_after={since}", token)
        for item in data.get("results") or []:
            el = item.get("data") or {}
            url = (el.get("properties") or {}).get("url")
            ts = ((el.get("extents") or {}).get("temporal") or {}).get("min") or item.get("created_at") or ""
            if isinstance(url, str) and url.startswith("https://") and ts >= best_ts:
                best_ts, best_url = ts, url
        if best_url:
            break
    if best_url:
        with _webcoos_lock:
            _webcoos_cache[key] = (now, best_url)
    return best_url


def for_spot(spot: Spot | str, cfg: config.Config | None = None) -> list[dict]:
    """Camera metadata for a spot (zero network calls)."""
    spot_id = spot.id if isinstance(spot, Spot) else spot
    has_webcoos = bool((cfg or config.load()).webcoos_token.strip())
    out = []
    for cam_id, note in SPOT_CAMS.get(spot_id, ()):
        cam = CAMERAS[cam_id]
        has_snap = bool(cam.snapshot or (cam.webcoos_still and has_webcoos))
        has_stream = bool(cam.embed or (cam.webcoos_hls and has_webcoos))
        out.append({
            "id": cam.id,
            "label": cam.label,
            "credit": cam.credit,
            "page": cam.page,
            "note": note,
            "has_snapshot": has_snap,
            "snapshot_url": f"/v1/cam/{cam.id}.jpg" if has_snap else None,
            "has_stream": has_stream,
            "stream_url": f"/v1/cam/{cam.id}/stream" if has_stream else None,
            "stream_page": cam.stream_page,
            "stream_label": cam.stream_label or cam.label,
        })
    return out


def snapshot(cam_id: str, cfg: config.Config | None = None, refresh: bool = False) -> tuple[bytes, float]:
    """Fetch, validate with Pillow, and return (jpeg_bytes, fetched_epoch). Raises KeyError or net.FetchError."""
    cam = CAMERAS[cam_id]
    token = (cfg or config.load()).webcoos_token.strip()
    url = None
    if cam.webcoos_still and token:
        try:
            url = _resolve_webcoos_still(cam.webcoos_still, token, refresh=refresh)
        except net.FetchError:
            if not cam.snapshot:
                raise
    url = url or cam.snapshot
    if not url:
        raise net.FetchError(f"{cam.label} has no static snapshot")
    body, fetched = net.get(url, ttl=0 if refresh else SNAPSHOT_TTL)
    try:
        img = Image.open(io.BytesIO(body), formats=("JPEG", "PNG")).convert("RGB")
    except Exception as e:
        raise net.FetchError(f"{cam.label} returned an unreadable image") from e
    if img.width > MAX_WIDTH:
        img = img.resize((MAX_WIDTH, round(img.height * MAX_WIDTH / img.width)), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=84)
    return out.getvalue(), fetched


def _resolve_ocean_beach(fallback: str) -> str:
    """Resolve the current live YouTube videoId from oceanbeachsurfcam.com/api/event."""
    try:
        body, _ = net.get("https://oceanbeachsurfcam.com/api/event", ttl=EVENT_TTL)
        data = json.loads(body)
        vid = data.get("videoId")
        if data.get("status") == "live" and data.get("embed") is True and isinstance(vid, str) and _YT_ID.match(vid):
            return f"https://www.youtube-nocookie.com/embed/{vid}?autoplay=1&mute=1&playsinline=1&rel=0"
    except (net.FetchError, ValueError, TypeError):
        pass
    return fallback


def stream_info(cam_id: str, cfg: config.Config | None = None) -> dict:
    """Resolve the playable stream info for a known camera. Raises KeyError if unknown."""
    cam = CAMERAS[cam_id]
    token = (cfg or config.load()).webcoos_token.strip()
    info = {
        "id": cam.id,
        "label": cam.label,
        "stream_label": cam.stream_label or cam.label,
        "credit": cam.credit,
        "page": cam.stream_page or cam.page,
        "kind": None,
        "embed_url": None,
        "hls_url": None,
    }
    if cam.webcoos_hls and token:
        hls = _resolve_webcoos_hls(cam.webcoos_hls, token)
        if hls:
            info["kind"] = "hls"
            info["hls_url"] = hls
            return info
    if cam.embed:
        embed = _resolve_ocean_beach(cam.embed) if cam.dynamic == "ocean-beach" else cam.embed
        info["kind"] = "iframe"
        info["embed_url"] = embed
    return info
