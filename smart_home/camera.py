from __future__ import annotations
import json
from pathlib import Path

_CONFIG_DIR = Path.home() / ".config" / "smart-home"
_CAMERAS_FILE = _CONFIG_DIR / "cameras.json"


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
