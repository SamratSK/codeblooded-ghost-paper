"""Invisible mark using Adobe's TrustMark (models download on first use)."""
from functools import lru_cache

from PIL import Image
from trustmark import TrustMark

from .payload import unpack

STRENGTH = 2.0   # higher smudges the page; tuned with image.GRAIN and dots.STRENGTH


@lru_cache(maxsize=1)
def _model() -> TrustMark:
    return TrustMark(verbose=False, model_type="Q", loadRemover=False,
                     encoding_type=TrustMark.Encoding.BCH_SUPER)


def embed(img: Image.Image, bits: list[int], strength: float = STRENGTH) -> Image.Image:
    return _model().encode(img.convert("RGB"), "".join(map(str, bits)), MODE="binary", WM_STRENGTH=strength)


def detect(img: Image.Image, key: str) -> tuple[int, int] | None:
    secret, present, _ = _model().decode(img.convert("RGB"), MODE="binary")
    return unpack(secret[:40], key) if present else None
