"""Close-ups and fragments: compare the leak with what each issued copy would look like.

Needs the original (unmarked) question image and the list of IDs it was issued to.
"""
import random

import cv2
import numpy as np
from PIL import Image

from . import image

MIN_Z = 4.5          # best copy must stand this far above the crowd...
MIN_LEAD = 1.5       # ...and this far above the runner-up
CROWD = 300          # never fewer copies than this, padded with never-issued IDs
MIN_PIXELS = 8000
MIN_MATCHES = 15


def _gray(img):
    return cv2.cvtColor(np.asarray(img.convert("RGB")), cv2.COLOR_RGB2GRAY)


def _high(a):
    return a - cv2.GaussianBlur(a, (0, 0), 4)


def align(leak: Image.Image, original: Image.Image):
    """Warp the leak into the original's frame. -> (gray, visible mask, corners in the leak) or None."""
    sift = cv2.SIFT_create(nfeatures=4000, contrastThreshold=0.01)
    leak_gray, orig_gray = _gray(leak), _gray(original)
    ka, da = sift.detectAndCompute(leak_gray, None)
    kb, db = sift.detectAndCompute(orig_gray, None)
    if da is None or db is None or len(kb) < 2:
        return None
    good = [m for m, n in cv2.BFMatcher().knnMatch(da, db, k=2) if m.distance < 0.75 * n.distance]
    if len(good) < MIN_MATCHES:
        return None
    m, inliers = cv2.findHomography(np.float32([ka[g.queryIdx].pt for g in good]),
                                    np.float32([kb[g.trainIdx].pt for g in good]), cv2.RANSAC, 3.0)
    if m is None or inliers.sum() < MIN_MATCHES:
        return None
    size = original.size
    warped = cv2.warpPerspective(leak_gray, m, size, flags=cv2.INTER_CUBIC).astype(np.float32)
    seen = cv2.warpPerspective(np.full(leak_gray.shape, 255, np.uint8), m, size) > 0
    seen = cv2.erode(seen.astype(np.uint8), np.ones((9, 9))) > 0
    try:  # pixel-accurate refinement; keep the rough one if it does not converge
        _, fine = cv2.findTransformECC(
            orig_gray.astype(np.float32), warped, np.eye(3, dtype=np.float32), cv2.MOTION_HOMOGRAPHY,
            (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 200, 1e-6), seen.astype(np.uint8), 5)
        warped = cv2.warpPerspective(warped, fine, size, flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP)
    except cv2.error:
        pass
    w, h = size
    corners = cv2.perspectiveTransform(np.float32([[[0, 0], [w, 0], [w, h], [0, h]]]), np.linalg.inv(m))[0]
    return warped, seen, [(float(x), float(y)) for x, y in corners]


def match(leak: Image.Image, original: Image.Image, candidates, key: str) -> image.Result:
    """candidates: [(student, exam), ...] the question was issued to."""
    aligned = align(leak, original)
    if aligned is None:
        return image.Result("not_found")
    warped, seen, corners = aligned
    base = _high(_gray(original).astype(np.float32))
    use = seen & (cv2.erode((np.abs(base) < 12).astype(np.uint8), np.ones((3, 3))) > 0)   # skip text
    if use.sum() < MIN_PIXELS:
        return image.Result("not_found")

    x = base[use]
    leftover = _high(warped)[use]
    leftover = leftover - x * (leftover @ x) / (x @ x + 1e-9)     # take out the question itself
    leftover = np.clip(leftover - leftover.mean(), -3 * leftover.std(), 3 * leftover.std())

    candidates = list(dict.fromkeys(candidates))
    rng, copies = random.Random(0), list(candidates)
    while len(copies) < CROWD:
        decoy = (rng.randrange(65536), candidates[0][1])
        if decoy not in copies:
            copies.append(decoy)
    marks = np.stack([_high(_gray(image.embed(original.copy(), s, e, key)).astype(np.float32))[use]
                      for s, e in copies])
    marks -= marks.mean(0)                                        # keep only what differs per ID
    marks /= np.linalg.norm(marks, axis=1, keepdims=True) + 1e-9
    score = marks @ (leftover / (np.linalg.norm(leftover) + 1e-9))
    z = (score - np.median(score)) / (score.std() + 1e-9)
    first, second = np.argsort(z)[::-1][:2]
    if first >= len(candidates) or z[first] < MIN_Z or z[first] - z[second] < MIN_LEAD:
        return image.Result("not_found")
    return image.Result("found", *copies[first], marks={"compared": round(float(z[first]), 1)},
                        box=corners)
