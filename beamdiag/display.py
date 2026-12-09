"""Render native camera values on a fixed grayscale scale."""
from __future__ import annotations

import cv2
import numpy as np

from .config import PIXEL_BITS


def preview_u8(image: np.ndarray, pixel_format: str) -> tuple[np.ndarray, int]:
    """Map zero and the ADC maximum to black and white for the screen."""
    native_max = 255 if image.dtype == np.uint8 else (1 << PIXEL_BITS[pixel_format])-1
    return cv2.convertScaleAbs(image, alpha=255/native_max), native_max


def resize_preview(image: np.ndarray, width: int, height: int) -> np.ndarray:
    """Preserve the whole view while using fast integer averaging before fractional resizing."""
    while image.shape[1] >= 2*width and image.shape[0] >= 2*height:
        image = cv2.resize(image, ((image.shape[1]+1)//2, (image.shape[0]+1)//2),
                           interpolation=cv2.INTER_AREA)
    if image.shape != (height, width):
        image = cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
    return image
