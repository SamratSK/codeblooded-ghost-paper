"""Guess where the page is inside a photo or screenshot."""
import cv2
import numpy as np
from PIL import Image

MAX_QUADS = 24


def _ordered(points: np.ndarray) -> np.ndarray:
    """top-left, top-right, bottom-right, bottom-left"""
    s, d = points.sum(1), points[:, 0] - points[:, 1]
    return np.array([points[s.argmin()], points[d.argmax()], points[s.argmax()], points[d.argmin()]])


def find_quads(img: Image.Image) -> list[list[tuple[float, float]]]:
    """Four-sided regions that could be the page, largest first."""
    gray = np.array(img.convert("L"))
    k = min(1.0, 1200 / max(gray.shape))
    gray = cv2.resize(gray, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    soft = cv2.GaussianBlur(gray, (5, 5), 0)

    masks = [cv2.dilate(cv2.Canny(soft, lo, 3 * lo), np.ones((3, 3), np.uint8), iterations=n)
             for lo in (8, 20, 50) for n in (1, 2)]
    masks += [cv2.threshold(soft, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]]

    found = []
    for mask in masks:
        for c in cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)[0]:
            hull = cv2.convexHull(c)
            area = cv2.contourArea(hull)
            if area < 0.05 * gray.size or area > 0.97 * gray.size:
                continue
            quad = cv2.approxPolyDP(hull, 0.02 * cv2.arcLength(hull, True), True)
            if len(quad) != 4:
                continue
            quad = _ordered(quad[:, 0, :].astype(float))
            if all(np.abs(quad - other).max() > 12 for _, other in found):   # skip duplicates
                found.append((area, quad))
    found.sort(key=lambda f: -f[0])
    return [[(float(x / k), float(y / k)) for x, y in quad] for _, quad in found[:MAX_QUADS]]


def quad_size(quad) -> tuple[int, int]:
    """Approximate width and height of the page as it appears."""
    p = np.array(quad)
    w = (np.linalg.norm(p[1] - p[0]) + np.linalg.norm(p[2] - p[3])) / 2
    h = (np.linalg.norm(p[3] - p[0]) + np.linalg.norm(p[2] - p[1])) / 2
    return max(64, round(w)), max(64, round(h))
