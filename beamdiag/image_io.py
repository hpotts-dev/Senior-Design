"""Use Python's Unicode file APIs so PNG paths work across Windows usernames and drives."""
import os
from pathlib import Path
import cv2
import numpy as np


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
