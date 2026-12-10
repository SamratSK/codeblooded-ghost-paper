"""Both image marks together."""
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw

from . import dots, neural
from .locate import find_quads, quad_size
from .payload import pack


@dataclass
class Result:
    status: str                      # "found" | "not_found" | "conflict"
    student: int | None = None
    exam: int | None = None
    marks: dict | None = None        # what each mark read
    box: list | None = None          # corners of the area it was read from


GRAIN = 12        # grey levels of paper texture; plain white starves the invisible mark
GRAIN_PX = 12


def texture(img: Image.Image) -> Image.Image:
    """Faint paper grain, multiplied in so black text stays black."""
    a = np.asarray(img.convert("RGB"), np.float32)
    h, w = a.shape[:2]
    noise = np.random.default_rng(3).random((h // GRAIN_PX + 1, w // GRAIN_PX + 1))
    t = Image.fromarray(noise.astype(np.float32)).resize((w, h), Image.BICUBIC)
    t = np.clip(np.asarray(t), 0, 1)
    return Image.fromarray((a * (1 - GRAIN * t[..., None] / 255)).round().astype(np.uint8))


PHOTO_STRENGTH = 1.4   # photos already have texture, so they need a much weaker mark


def is_document(img: Image.Image) -> bool:
    return float((np.asarray(img.convert("L")) > 235).mean()) > 0.5


def frame(img: Image.Image) -> Image.Image:
    """Thin grey border, so the page's edges can be found again in a photo."""
    ImageDraw.Draw(img).rectangle((0, 0, img.width - 1, img.height - 1),
                                  outline=(120, 120, 120), width=max(2, round(img.width / 400)))
    return img


def embed(img: Image.Image, student: int, exam: int, key: str) -> Image.Image:
    bits = pack(student, exam, key)
    if is_document(img):
        return frame(dots.embed(neural.embed(texture(img), bits), bits))
    return frame(dots.embed(neural.embed(img, bits, PHOTO_STRENGTH), bits))


def rectify(img: Image.Image, corners, size) -> Image.Image:
    """Flatten a photo. corners: top-left, top-right, bottom-right, bottom-left."""
    w, h = size
    rows, rhs = [], []
    for (u, v), (x, y) in zip([(0, 0), (w, 0), (w, h), (0, h)], corners):
        rows += [[u, v, 1, 0, 0, 0, -u * x, -v * x], [0, 0, 0, u, v, 1, -u * y, -v * y]]
        rhs += [x, y]
    coeffs = np.linalg.solve(np.array(rows, float), np.array(rhs, float))
    return img.convert("RGB").transform((w, h), Image.PERSPECTIVE, coeffs.tolist(), Image.BICUBIC)


def _read_quad(img, quad, key, size=None) -> dict:
    """Flatten one candidate page and read it. {} if the corners are unusable."""
    try:
        flat = rectify(img, quad, size or quad_size(quad))
    except np.linalg.LinAlgError:
        return {}
    marks = {"neural": neural.detect(flat, key)}
    if size:                         # exact original size known: the dots can line up
        s = dots.tile_size(size[0]) / dots.TILE
        marks["dots"] = dots.detect(flat, key, (0.98 * s, 1.02 * s))
    return marks


MISSING = np.arange(0.07, 0.56, 0.03)   # share of the page that may be out of shot


def _cut_sides(quad, size, margin=4) -> list:
    """Sides of a candidate page that run off the photo."""
    (tl, tr, br, bl), (w, h) = quad, size
    return [side for side, cut in (
        ("left", max(tl[0], bl[0]) <= margin), ("right", min(tr[0], br[0]) >= w - 1 - margin),
        ("top", max(tl[1], tr[1]) <= margin), ("bottom", min(bl[1], br[1]) >= h - 1 - margin),
    ) if cut]


def _read_partial(img, quads, key):
    """Page partly out of shot: put the visible part back on a full page and read it.

    Returns [(payload, quad)] only when two or more guesses agree and none disagrees.
    """
    reads = []
    for quad in quads:
        for side in _cut_sides(quad, img.size):
            try:
                flat = np.asarray(rectify(img, quad, quad_size(quad)))
            except np.linalg.LinAlgError:
                continue
            axis = 1 if side in ("left", "right") else 0
            for missing in MISSING:
                extra = round(flat.shape[axis] * missing / (1 - missing))
                pad = [(0, 0), (0, 0), (0, 0)]
                pad[axis] = (extra, 0) if side in ("left", "top") else (0, extra)
                hit = neural.detect(Image.fromarray(np.pad(flat, pad, constant_values=255)), key)
                if hit:
                    reads.append((hit, quad))
            if len(reads) >= 2:
                break
        if len(reads) >= 2:
            break
    return reads if len(reads) >= 2 and len({hit for hit, _ in reads}) == 1 else []


def detect(img: Image.Image, key: str, corners=None, size=None) -> Result:
    """Works on screenshots and photos. corners/size are only a fallback for hard photos."""
    w, h = img.size
    box = [(0, 0), (w, 0), (w, h), (0, h)]
    if corners:
        box = list(corners)
        marks = {"dots": None, "neural": None} | _read_quad(img, corners, key, size)
    else:
        marks = {"dots": dots.detect(img, key), "neural": neural.detect(img, key)}
        if not any(marks.values()):  # a photo: look for the page inside it
            reads, quads = {}, find_quads(img)
            for quad in quads:                       # largest first; keep the tightest hit
                hit = _read_quad(img, quad, key).get("neural")
                if hit:
                    reads[hit] = quad
            if not reads:
                reads = dict(_read_partial(img, quads, key))
            if reads:
                box = list(reads.values())[0]
            if len(reads) > 1:
                return Result("conflict", marks=marks)
            marks["neural"] = next(iter(reads), None)
    hits = {m for m in marks.values() if m}
    if len(hits) == 1:
        return Result("found", *hits.pop(), marks=marks, box=box)
    return Result("conflict" if hits else "not_found", marks=marks)
