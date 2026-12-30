"""Free, public coastal webcams: live JPEG snapshots and embeddable live streams.

Every camera here is a free public feed (USGS public-domain CoastCams, NOAA/IOOS WebCOOS,
San Mateo County Harbor District, and public community YouTube streams — never Surfline's
paywalled cams). Snapshots are fetched server-side, validated through Pillow (JPEG/PNG only),
and cached briefly on disk so the web page never loads third-party images on page load. Live
video iframes are only mounted when a user clicks Play.
"""

from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass

from PIL import Image

from . import net
from .spots import Spot

SNAPSHOT_TTL = 180   # seconds to cache a fetched JPEG snapshot
EVENT_TTL = 60       # seconds to cache dynamic live-stream lookup (e.g. Ocean Beach YouTube id)
MAX_WIDTH = 1280
_YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")

# Exact origins permitted in Content-Security-Policy frame-src for integrated live streams.
FRAME_ORIGINS = (
    "https://www.youtube-nocookie.com",
    "https://oceanbeachsurfcam.com",
)


@dataclass(frozen=True)
class Camera:
    id: str
    label: str
    credit: str
    page: str
    snapshot: str | None = None
    embed: str | None = None
    stream_label: str = ""
    stream_page: str | None = None  # external live video page when third-party blocks iframe embedding
    dynamic: str | None = None      # optional resolver name for rotating stream ids


CAMERAS = {c.id: c for c in (
    Camera(
        id="usgs-cowells",
        label="Cowells & Point Santa Cruz",
        credit="USGS CoastCam",
        page="https://www.usgs.gov/centers/pacific-coastal-and-marine-science-center/science/santa-cruz-cowells-beach",
        snapshot="https://cmgp-coastcam.s3-us-west-2.amazonaws.com/cameras/dreaminn/latest/c2_snap.jpg",
        stream_label="Santa Cruz Wharf live (WebCOOS)",
        stream_page="https://webcoos.org/cameras/santacruzwharf",
    ),
    Camera(
        id="sc-wharf",
        label="Santa Cruz Wharf & Main Beach",
        credit="USGS CoastCam · WebCOOS",
        page="https://www.usgs.gov/centers/pacific-coastal-and-marine-science-center/science/santa-cruz-cowells-beach",
        snapshot="https://cmgp-coastcam.s3-us-west-2.amazonaws.com/cameras/dreaminn/latest/c1_snap.jpg",
        stream_label="Santa Cruz Wharf live (WebCOOS)",
        stream_page="https://webcoos.org/cameras/santacruzwharf",
    ),
    Camera(
        id="capitola-wharf",
        label="Capitola Wharf",
        credit="WebCOOS · CeNCOOS",
        page="https://webcoos.org/cameras/capitola_wharf",
        stream_label="Capitola Wharf live (WebCOOS)",
        stream_page="https://webcoos.org/cameras/capitola_wharf",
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


def for_spot(spot: Spot | str) -> list[dict]:
    """Camera metadata for a spot (zero network calls)."""
    spot_id = spot.id if isinstance(spot, Spot) else spot
    out = []
    for cam_id, note in SPOT_CAMS.get(spot_id, ()):
        cam = CAMERAS[cam_id]
        out.append({
            "id": cam.id,
            "label": cam.label,
            "credit": cam.credit,
            "page": cam.page,
            "note": note,
            "has_snapshot": bool(cam.snapshot),
            "snapshot_url": f"/v1/cam/{cam.id}.jpg" if cam.snapshot else None,
            "has_stream": bool(cam.embed),
            "stream_url": f"/v1/cam/{cam.id}/stream" if cam.embed else None,
            "stream_page": cam.stream_page,
            "stream_label": cam.stream_label or cam.label,
        })
    return out


def snapshot(cam_id: str, refresh: bool = False) -> tuple[bytes, float]:
    """Fetch, validate with Pillow, and return (jpeg_bytes, fetched_epoch). Raises KeyError or net.FetchError."""
    cam = CAMERAS[cam_id]
    if not cam.snapshot:
        raise net.FetchError(f"{cam.label} has no static snapshot")
    body, fetched = net.get(cam.snapshot, ttl=0 if refresh else SNAPSHOT_TTL)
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


def stream_info(cam_id: str) -> dict:
    """Resolve the embeddable live stream URL for a known camera. Raises KeyError if unknown."""
    cam = CAMERAS[cam_id]
    embed = cam.embed
    if cam.dynamic == "ocean-beach" and embed:
        embed = _resolve_ocean_beach(embed)
    return {
        "id": cam.id,
        "label": cam.label,
        "stream_label": cam.stream_label or cam.label,
        "credit": cam.credit,
        "page": cam.page,
        "embed_url": embed,
    }
