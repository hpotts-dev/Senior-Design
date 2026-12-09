"""Use Python's Unicode file APIs so PNG paths work across Windows usernames and drives."""
import os
import json
from pathlib import Path
import cv2
import numpy as np

CAPTURE_PIXEL_FORMAT = "Mono12"
CAPTURE_MAX_DN = 4095
CAPTURE_INTENSITY = "12-bit DN (0–4095)"
_MONO8_TO_MONO12 = ((np.arange(256, dtype=np.uint32)*CAPTURE_MAX_DN+127)//255).astype(np.uint16)


def capture_12bit(image, pixel_format):
    """Map the sensor's fixed full-scale range to right-aligned 12-bit values."""
    if image.ndim != 2 or image.dtype not in (np.uint8, np.uint16):
        raise ValueError("Capture images must be unsigned 8/16-bit monochrome")
    if image.dtype == np.uint8:
        return _MONO8_TO_MONO12[image]
    if pixel_format == "Mono16":
        return ((image.astype(np.uint32)*CAPTURE_MAX_DN+32767)//65535).astype(np.uint16)
    if image.max(initial=0) > CAPTURE_MAX_DN:
        return np.minimum(image, CAPTURE_MAX_DN)
    return image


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


def write_png(path, image):
    okay, encoded = cv2.imencode(".png", image, [cv2.IMWRITE_PNG_COMPRESSION, 1])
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


def write_capture_image(path, image, pixel_format, roi=(), metadata=None, *, fixed_12bit=True):
    """Write an uncompressed TIFF and a coordinate sidecar."""
    if image.ndim != 2 or image.dtype not in (np.uint8, np.uint16):
        raise ValueError("Capture images must be unsigned 8/16-bit monochrome")
    height, width = image.shape
    crop = validate_saved_roi(roi, width, height) or (0, 0, width, height)
    x, y, w, h = crop
    path = Path(path)
    if path.suffix.lower() not in (".tif", ".tiff"):
        raise ValueError("Uncompressed capture image path must end in .tif or .tiff")
    pixels = image[y:y+h, x:x+w]
    info = dict(metadata or {})
    if fixed_12bit:
        pixels = capture_12bit(pixels, pixel_format)
        info.update(source_pixel_format=pixel_format, source_dtype=str(image.dtype), intensity=CAPTURE_INTENSITY)
        pixel_format = CAPTURE_PIXEL_FORMAT
    okay, encoded = cv2.imencode(".tiff", pixels, [cv2.IMWRITE_TIFF_COMPRESSION, 1])
    if not okay:
        raise OSError(f"TIFF encoding failed: {path}")
    sensor = info.get("sensor_origin", (0, 0))
    info.update(schema=1, pixel_format=pixel_format, native_dtype=str(pixels.dtype),
                source_shape=[height, width], saved_roi=list(crop),
                sensor_origin=[sensor[0]+x, sensor[1]+y], compression="none")
    info.setdefault("intensity", "native sensor DN")
    with _image_path(path).open("wb") as stream:
        stream.write(memoryview(encoded))
    with _image_path(path.with_suffix(path.suffix+".json")).open("w", encoding="utf-8") as stream:
        json.dump(info, stream, indent=2)
    return info
