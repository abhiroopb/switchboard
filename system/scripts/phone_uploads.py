#!/usr/bin/env python3
"""Images the owner attaches in Switchboard: stored on the laptop, named in the message.

The app re-encodes a photo before it leaves the phone (no metadata). The laptop does not trust that: every upload is
decoded here, checked to be a JPEG, PNG or WebP within the size and pixel caps, turned upright, re-encoded as a fresh
JPEG with no metadata at all (EXIF, GPS location, XMP, comments, ICC), and stored with a 320 px thumbnail.

Where: %LOCALAPPDATA%\\switchboard\\phone-uploads (Windows) or ~/.local/share/switchboard/phone-uploads, outside git and outside
Dropbox, so an agent can Read the file by the path the message names. Retention: 30 days, at most 400 files and
300 MB; the oldest go first, checked at every upload.

The message that reaches CoS, a worker or a new worker carries one line per image, "Image from the phone: <path>",
with forward slashes (the cmux shim would read a backslash before n, r, t, e or x as a keystroke). The path comes from
the server's own id, never from the app.

Environment: PHONE_UPLOAD_DIR (tests).
"""
from __future__ import annotations

import io
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_BYTES = 15 * 1024 * 1024          # what the app may send in one upload
MAX_PIXELS = 24_000_000               # decoded size cap (a bomb is refused, never decoded); the app sends <= 2560 px
LONG_SIDE = 2560                      # stored images are at most this many pixels on the long side
THUMB_SIDE = 320
KEEP_DAYS = 30
KEEP_FILES = 400                      # images (each also has a thumbnail file)
KEEP_BYTES = 300 * 1024 * 1024
PER_HOUR = 60                         # uploads an hour across both devices
PER_MESSAGE = 4                       # images one message may carry
LINE_LEAD = "Image from the phone: "
ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{8}$")
ALLOWED = {"JPEG", "PNG", "WEBP"}

_lock = threading.Lock()
_recent: list[float] = []
_decoding = threading.BoundedSemaphore(1)   # one decode at a time: a large PNG can take most of a GB while it runs


class Refused(Exception):
    """An upload the laptop will not keep; the message is safe to show on the phone."""


def folder() -> Path:
    forced = os.environ.get("PHONE_UPLOAD_DIR")
    if forced:
        return Path(forced)
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "switchboard" / "phone-uploads"
    return Path.home() / ".local" / "share" / "switchboard" / "phone-uploads"


def path_for(image_id: str, thumb: bool = False) -> Path | None:
    """The stored file for an id the server issued, or None (bad shape or gone)."""
    if not ID.fullmatch(image_id or ""):
        return None
    path = folder() / (f"{image_id}-thumb.jpg" if thumb else f"{image_id}.jpg")
    return path if path.is_file() else None


def shown_path(image_id: str) -> str:
    """The path as the message names it: absolute, forward slashes."""
    return str((folder() / f"{image_id}.jpg").resolve()).replace("\\", "/")


def _rate_ok() -> bool:
    now = time.time()
    with _lock:
        _recent[:] = [t for t in _recent if now - t < 3600]
        if len(_recent) >= PER_HOUR:
            return False
        _recent.append(now)
        return True


def store(raw: bytes, now: datetime | None = None) -> dict[str, Any]:
    """Decode, check, strip and store one image. Returns {"id", "path", "width", "height", "bytes"}; raises Refused."""
    if not raw:
        raise Refused("The image was empty.")
    if len(raw) > MAX_BYTES:
        raise Refused(f"The image is too large (at most {MAX_BYTES // (1024 * 1024)} MB).")
    try:
        from PIL import Image, ImageOps  # noqa: PLC0415
    except ImportError as error:   # the laptop is missing Pillow: say so rather than keep an unchecked file
        raise Refused("The laptop cannot check images right now.") from error
    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    if not _rate_ok():   # before decoding, so a refused upload costs no decode (review)
        raise Refused(f"Too many images this hour (at most {PER_HOUR}).")
    with _decoding:
        full, thumb, size = _decode(raw, Image, ImageOps)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%d-%H%M%S")
    image_id = f"{stamp}-{secrets.token_hex(4)}"
    base = folder()
    base.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(base, 0o700)
    for name, data in ((f"{image_id}.jpg", full.getvalue()), (f"{image_id}-thumb.jpg", thumb.getvalue())):
        tmp = base / (name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, base / name)
    prune()
    return {"id": image_id, "path": shown_path(image_id), "width": size[0], "height": size[1],
            "bytes": len(full.getvalue())}


def _decode(raw: bytes, Image: Any, ImageOps: Any) -> tuple[io.BytesIO, io.BytesIO, tuple[int, int]]:  # noqa: N803
    """Check and re-encode one image: upright, flattened onto white, at most LONG_SIDE, no metadata at all."""
    try:
        with Image.open(io.BytesIO(raw)) as probe:
            if probe.format not in ALLOWED:
                raise Refused("Only photos (JPEG, PNG or WebP) can be attached.")
            if probe.width * probe.height > MAX_PIXELS:
                raise Refused("The image has too many pixels.")
            probe.verify()
        with Image.open(io.BytesIO(raw)) as img:
            if img.format == "JPEG":
                img.draft("RGB", (LONG_SIDE, LONG_SIDE))   # decode a big JPEG at a reduced scale: far less memory
            img.load()
            img = ImageOps.exif_transpose(img)   # upright first: the orientation tag is about to be dropped
            if img.mode not in ("RGB", "L"):
                background = Image.new("RGB", img.size, (255, 255, 255))
                rgba = img.convert("RGBA")
                background.paste(rgba, mask=rgba.split()[-1])
                img = background
            elif img.mode == "L":
                img = img.convert("RGB")
            img.thumbnail((LONG_SIDE, LONG_SIDE))
            img = img.copy()
            img.info = {}   # Pillow re-saves info["comment"], ICC and more by default: carry nothing over
            full = io.BytesIO()
            img.save(full, "JPEG", quality=85, optimize=True)   # no exif=, icc_profile= or comment=: nothing carried
            small = img.copy()
            small.info = {}
            small.thumbnail((THUMB_SIDE, THUMB_SIDE))
            thumb = io.BytesIO()
            small.save(thumb, "JPEG", quality=80)
            size = img.size
    except Refused:
        raise
    except Image.DecompressionBombError as error:
        raise Refused("The image has too many pixels.") from error
    except Exception as error:  # noqa: BLE001  (any decoder failure is a refusal, never a stored file)
        raise Refused("That file is not a readable image.") from error
    return full, thumb, size


def prune(now: float | None = None) -> int:
    """Drop images past KEEP_DAYS, then the oldest until within KEEP_FILES and KEEP_BYTES. Returns how many went."""
    base = folder()
    if not base.is_dir():
        return 0
    now = now or time.time()
    groups: dict[str, list[Path]] = {}
    for path in base.iterdir():
        m = re.match(r"^(\d{8}-\d{6}-[0-9a-f]{8})(?:-thumb)?\.jpg(?:\.part)?$", path.name)
        if m and path.is_file():
            groups.setdefault(m.group(1), []).append(path)
    ordered = sorted(groups)   # ids start with their UTC time, so name order is age order
    gone = 0

    def drop(image_id: str) -> None:
        nonlocal gone
        for p in groups.pop(image_id, []):
            try:
                p.unlink()
            except OSError:
                pass
        gone += 1

    for image_id in list(ordered):
        try:
            made = datetime.strptime(image_id[:15], "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        if now - made > KEEP_DAYS * 86400:
            drop(image_id)
    ordered = sorted(groups)

    def total() -> int:
        size = 0
        for paths in groups.values():
            for p in paths:
                try:
                    size += p.stat().st_size
                except OSError:   # another prune (the ensure tick) removed it meanwhile
                    pass
        return size

    while ordered and (len(ordered) > KEEP_FILES or total() > KEEP_BYTES):
        drop(ordered.pop(0))
    return gone


def lines_for(ids: Any) -> tuple[list[str], str]:
    """The message lines for the images a send names, or ([], why) when one is not ours or too many."""
    if not ids:
        return [], ""
    if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
        return [], "The attached images were not understood."
    if len(ids) > PER_MESSAGE:
        return [], f"At most {PER_MESSAGE} images go with one message."
    out = []
    for image_id in dict.fromkeys(ids):
        if not path_for(image_id):
            return [], "An attached image is no longer on the laptop. Attach it again."
        out.append(LINE_LEAD + shown_path(image_id))
    return out, ""


_IN_TEXT = re.compile(r"(?:\s*⏎\s*|\s*\n\s*|\s+)?" + re.escape(LINE_LEAD) +
                      r"[^\n⏎]*?/(\d{8}-\d{6}-[0-9a-f]{8})\.jpg\.?")   # a path may hold spaces


def split_images(text: str) -> tuple[str, list[str]]:
    """A message as shown in the app: the text without its image lines, and the image ids it named."""
    ids = [m.group(1) for m in _IN_TEXT.finditer(text or "")]
    if not ids:
        return text, []
    return _IN_TEXT.sub("", text).strip(), list(dict.fromkeys(ids))
