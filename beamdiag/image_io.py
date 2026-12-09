"""Use Python's Unicode file APIs so PNG paths work across Windows usernames and drives."""
import os
import json
from pathlib import Path
import cv2
import numpy as np

from .display import camera_preview_u8

_PNG_OPTIONS = (cv2.IMWRITE_PNG_COMPRESSION, 1)
_PREVIEW_PNG_OPTIONS = (*_PNG_OPTIONS, cv2.IMWRITE_PNG_STRATEGY, cv2.IMWRITE_PNG_STRATEGY_RLE)
if hasattr(cv2, "IMWRITE_PNG_FILTER"):
    # Avoid adaptive filter overhead on large, single-channel previews.
    _PREVIEW_PNG_OPTIONS += (cv2.IMWRITE_PNG_FILTER, cv2.IMWRITE_PNG_FILTER_NONE)


def _image_path(path):
    path = Path(path)
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    # Windows can reject a long filename unless it uses the extended-path prefix.
    if len(absolute.encode("utf-16-le", errors="surrogatepass")) < 520 or absolute.startswith(("\\\\?\\", "\\\\.\\")):
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\"+absolute[2:])
    return Path("\\\\?\\"+absolute)


def write_png(path, image, *, options=_PNG_OPTIONS):
    okay, encoded = cv2.imencode(".png", image, options)
    if not okay:
        raise OSError(f"PNG encoding failed: {path}")
    with _image_path(path).open("wb") as stream:
        stream.write(memoryview(encoded))
    return True


def read_image(path):
    with _image_path(path).open("rb") as stream:
        encoded = np.frombuffer(stream.read(), dtype=np.uint8)
    image = cv2.imdecode(encoded, cv2.IMREAD_UNCHANGED)
    if image is None:
        raise OSError(f"Cannot decode image: {path}")
    return image


def validate_saved_roi(roi, width, height):
    """A saved-image crop uses delivered-frame coordinates, never analysis coordinates."""
    if not isinstance(roi, (tuple, list)):
        raise ValueError("Saved-image area must be empty or [x, y, width, height]")
    if not roi:
        return ()
    if len(roi) != 4 or any(type(v) is not int for v in roi):
        raise ValueError("Saved-image area requires four whole numbers")
    x, y, w, h = roi
    if x < 0 or y < 0 or w <= 0 or h <= 0 or x+w > width or y+h > height:
        raise ValueError("Saved-image area must fit inside the delivered frame")
    return tuple(roi)


def write_capture_image(path, image, pixel_format, roi=(), metadata=None):
    """Write uncompressed native TIFF and a coordinate sidecar; never rescale pixels."""
    if image.ndim != 2 or image.dtype not in (np.uint8, np.uint16):
        raise ValueError("Capture images must be unsigned 8/16-bit monochrome")
    height, width = image.shape
    crop = validate_saved_roi(roi, width, height) or (0, 0, width, height)
    x, y, w, h = crop
    path = Path(path)
    if path.suffix.lower() not in (".tif", ".tiff"):
        raise ValueError("Uncompressed capture image path must end in .tif or .tiff")
    okay, encoded = cv2.imencode(".tiff", image[y:y+h, x:x+w], [cv2.IMWRITE_TIFF_COMPRESSION, 1])
    if not okay:
        raise OSError(f"TIFF encoding failed: {path}")
    info = dict(metadata or {})
    sensor = info.get("sensor_origin", (0, 0))
    info.update(schema=1, pixel_format=pixel_format, native_dtype=str(image.dtype),
                source_shape=[height, width], saved_roi=list(crop),
                sensor_origin=[sensor[0]+x, sensor[1]+y], compression="none",
                intensity="native DN; display contrast does not alter saved values")
    with _image_path(path).open("wb") as stream:
        stream.write(memoryview(encoded))
    with _image_path(path.with_suffix(path.suffix+".json")).open("w", encoding="utf-8") as stream:
        json.dump(info, stream, indent=2)
    return info


def write_capture_preview(path, image, pixel_format, role, crop):
    """Write an 8-bit viewing copy for a native image with the same saved area."""
    x, y, width, height = crop
    display, white = camera_preview_u8(image[y:y+height, x:x+width], pixel_format, role)
    target = path.with_name(path.stem+"_display.png")
    write_png(target, display, options=_PREVIEW_PNG_OPTIONS)
    return target, white
