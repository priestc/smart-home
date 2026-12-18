from __future__ import annotations
import json
from pathlib import Path

_CONFIG_DIR = Path.home() / ".config" / "smart-home"
_CAMERAS_FILE = _CONFIG_DIR / "cameras.json"

# Zones other code depends on by name: "sky" is all the Night Sky scan looks at
# (and how night is told), "personally identifiable" is blurred before anything
# is shared. Once a camera has one it can be reshaped but not deleted or
# renamed (the zone editor and its save API both enforce it).
SPECIAL_ZONES = ("sky", "personally identifiable")


def special_zone_name(name: str | None) -> str | None:
    """The canonical special-zone name `name` stands for (case, spaces and
    trailing dots ignored), or None if it isn't one."""
    n = " ".join((name or "").split()).rstrip(".").strip().lower()
    return n if n in SPECIAL_ZONES else None


def check_zone_update(old: list, new: list) -> list:
    """Validate a camera's new zone list against its current one. Special zones
    already present must still be there (same name, >= 3 points) and appear only
    once; their names are normalized. Returns the zones to save; raises
    ValueError saying what's wrong."""
    out, seen = [], set()
    for z in new:
        if not isinstance(z, dict):
            raise ValueError("each zone must be an object")
        sp = special_zone_name(z.get("name"))
        if sp:
            if sp in seen:
                raise ValueError(f"there can only be one '{sp}' zone")
            seen.add(sp)
            if len(z.get("points") or []) < 3:
                raise ValueError(f"the '{sp}' zone needs at least 3 points")
            z = {**z, "name": sp}
        out.append(z)
    had = {special_zone_name(z.get("name")) for z in old} - {None}
    missing = sorted(had - seen)
    if missing:
        raise ValueError("can't delete or rename the special zone(s) "
                         + ", ".join(f"'{m}'" for m in missing)
                         + " (other features depend on them); reshape them instead")
    return out


def load_config() -> list[dict]:
    if _CAMERAS_FILE.exists():
        try:
            with open(_CAMERAS_FILE) as f:
                return json.load(f)
        except (json.JSONDecodeError, ValueError):
            pass
    return []


def save_config(cameras: list[dict]) -> None:
    _CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(_CAMERAS_FILE, "w") as f:
        json.dump(cameras, f, indent=2)


_ROTATION_CODES = {
    90:  "ROTATE_90_CLOCKWISE",
    180: "ROTATE_180",
    270: "ROTATE_90_COUNTERCLOCKWISE",
}

def rotate_jpeg(jpeg_bytes: bytes, degrees: int) -> bytes:
    """Rotate a JPEG by 0/90/180/270 degrees. Returns original bytes if degrees==0."""
    if degrees == 0 or degrees not in _ROTATION_CODES:
        return jpeg_bytes
    import cv2
    import numpy as np
    buf = np.frombuffer(jpeg_bytes, dtype=np.uint8)
    img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    rotated = cv2.rotate(img, getattr(cv2, _ROTATION_CODES[degrees]))
    _, enc = cv2.imencode('.jpg', rotated, [cv2.IMWRITE_JPEG_QUALITY, 90])
    return enc.tobytes()


def get_snapshot_jpeg(base_url: str, snapshot_path: str = "/snapshot") -> tuple[bytes | None, str | None]:
    """Fetch a JPEG from GET <base_url><snapshot_path>.

    Returns (jpeg_bytes, None) on success or (None, error_message) on failure.
    """
    import httpx
    url = f"{base_url.rstrip('/')}{snapshot_path}"
    try:
        r = httpx.get(url, timeout=5.0)
        if r.status_code != 200:
            # Surface the source's own explanation (the RTSP adapter puts a
            # plain-text reason in the body, e.g. "stream stale: newest frame
            # is 69s old"), not just the bare status line.
            detail = (r.text or "").strip()
            return None, detail or f"HTTP {r.status_code} from camera source"
        return r.content, None
    except httpx.ConnectError:
        return None, (f"Could not connect to the camera stream source at {base_url} "
                      f"— the stream service may be down.")
    except httpx.TimeoutException:
        return None, (f"The camera stream source at {base_url} did not respond "
                      f"within 5s.")
    except Exception as e:
        return None, f"Error reading the camera stream source: {e}"
