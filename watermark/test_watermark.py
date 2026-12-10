"""Run: uv run python test_watermark.py"""
import io
import random

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from watermark import dots, image, informed, neural, text
from watermark.payload import pack, unpack

KEY = "test-key"


def page(seed=1, size=(1280, 900)) -> Image.Image:
    """A plain white exam page full of text."""
    rng = random.Random(seed)
    img = Image.new("RGB", size, "white")
    d = ImageDraw.Draw(img)
    font = ImageFont.truetype("arial.ttf", 24)
    words = "find the value of x if matrix graph node proof series limit integral sum".split()
    for y in range(50, size[1] - 60, 52):
        d.text((60, y), " ".join(rng.choice(words) for _ in range(rng.randint(6, 14))), "black", font)
    return img


def leak(img, width=None, quality=None) -> Image.Image:
    if width:
        img = img.resize((width, round(img.height * width / img.width)), Image.LANCZOS)
    if quality:
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality)
        img = Image.open(buf).convert("RGB")
    return img


def half(img):
    return img.crop((317, 101, 317 + img.width // 2, img.height))


def photo(img, seed=0):
    """Rough phone-photo simulation: tilt, blur, uneven light, noise, JPEG."""
    w, h = img.size
    corners = [(90, 70), (1180, 40), (1230, 880), (60, 830)]
    # image.rectify maps corners -> rectangle, so warp the other way round
    rows, rhs = [], []
    for (x, y), (u, v) in zip([(0, 0), (w, 0), (w, h), (0, h)], corners):
        rows += [[u, v, 1, 0, 0, 0, -u * x, -v * x], [0, 0, 0, u, v, 1, -u * y, -v * y]]
        rhs += [x, y]
    c = np.linalg.solve(np.array(rows, float), np.array(rhs, float))
    out = img.transform((w, h), Image.PERSPECTIVE, c.tolist(), Image.BICUBIC, fillcolor=(30, 30, 30))
    a = np.asarray(out.filter(ImageFilter.GaussianBlur(0.8)), np.float32)
    a = a * np.linspace(0.95, 0.75, w)[None, :, None]
    a += np.random.default_rng(seed).normal(0, 3, a.shape)
    return leak(Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)), quality=70), corners


def test_payload():
    for ids in [(0, 0), (65535, 255), (4211, 7)]:
        bits = pack(*ids, KEY)
        assert unpack(bits, KEY) == ids
        assert unpack(bits, "other-key") is None
        assert unpack([bits[0] ^ 1] + bits[1:], KEY) is None
    for bad in [(65536, 0), (-1, 0), (0, 256)]:
        try:
            pack(*bad, KEY)
            raise AssertionError(bad)
        except ValueError:
            pass


def test_dots():
    marked = dots.embed(page(), pack(4211, 7, KEY))
    for name, copy in [("clean", marked), ("480px q40", leak(marked, 480, 40)),
                       ("half crop", half(marked)), ("half crop q40", leak(half(marked), quality=40))]:
        assert dots.detect(copy, KEY) == (4211, 7), name
    assert dots.detect(leak(marked, 480, 40), "other-key") is None
    for seed in range(3):
        assert dots.detect(leak(page(seed), 480, 40), KEY) is None
    for mode in ["RGBA", "L"]:
        assert dots.detect(dots.embed(page().convert(mode), pack(1, 1, KEY)), KEY) == (1, 1), mode
    assert dots.detect(Image.new("RGB", (10, 10)), KEY) is None
    big = dots.embed(page(2, (1920, 1080)), pack(9, 9, KEY))        # 4x downscale
    assert dots.detect(leak(big, 480, 40), KEY) == (9, 9)


def test_combined():
    marked = image.embed(page(), 4211, 7, KEY)
    shot, corners = photo(marked)
    cases = {"clean": marked, "480px q40": leak(marked, 480, 40), "half crop": half(marked)}
    for name, copy in cases.items():
        r = image.detect(copy, KEY)
        print(f"  {name:14} {r.status:10} {r.marks}")
        assert (r.status, r.student, r.exam) == ("found", 4211, 7), name
        if name != "half crop":
            assert r.marks["neural"] == (4211, 7), name
    r = image.detect(shot, KEY, corners, marked.size)       # reported, not required
    print(f"  {'simulated photo':14} {r.status:10} {r.marks}")
    assert r.student in (None, 4211)
    assert image.detect(page(), KEY).status == "not_found"


def test_photo_content():
    rng = np.random.default_rng(4)
    noise = rng.integers(20, 200, (90, 128, 3), dtype=np.uint8)
    src = Image.fromarray(noise).resize((1280, 900), Image.BICUBIC)
    assert not image.is_document(src) and image.is_document(page())
    marked = image.embed(src, 12, 3, KEY)
    for copy in [marked, leak(marked, 480, 40), half(marked)]:
        r = image.detect(copy, KEY)
        assert (r.student, r.exam) == (12, 3), r


def test_photo_without_corners():
    """A phone photo of a screen showing a small marked question: no corners, no size given."""
    for seed, size in [(1, (504, 403)), (2, (900, 640))]:
        marked = image.embed(page(seed, size), 4211, 7, KEY)
        screen = Image.new("RGB", (1280, 900), (244, 244, 246))
        d = ImageDraw.Draw(screen)
        d.rectangle((0, 0, 1280, 90), fill=(35, 35, 40))
        screen.paste(marked, (180, 150))
        shot, _ = photo(screen, seed)
        r = image.detect(shot, KEY)
        assert (r.status, r.student) == ("found", 4211), (size, r)
        xs = [x for x, _ in r.box]                      # box hugs the question, not the screen
        assert max(xs) - min(xs) < 0.95 * 1090 * size[0] / 900 + 120, (size, r.box)
    assert image.detect(photo(page(), 0)[0], KEY).status == "not_found"
    line = [(0, 0), (10, 10), (20, 20), (30, 30)]                  # unusable corners
    assert image.detect(page(), KEY, line).status == "not_found"


def test_page_partly_out_of_shot():
    def shot_of(content):
        screen = Image.new("RGB", (1280, 900), (244, 244, 246))
        screen.paste(content, (180, 150))
        taken = photo(screen, 2)[0]
        return taken.crop((390, 0, taken.width, taken.height))     # left part not photographed

    marked = image.embed(page(2, (900, 640)), 4211, 7, KEY)
    r = image.detect(shot_of(marked), KEY)
    assert (r.status, r.student) == ("found", 4211), r
    assert image.detect(shot_of(image.frame(page(2, (900, 640)))), KEY).status == "not_found"


def test_close_up_with_original():
    original = page(2, (504, 403))
    marked = image.embed(original.copy(), 4211, 7, KEY)
    close_up = leak(marked.resize((1008, 806)).crop((60, 160, 660, 500)), quality=75)   # about a quarter
    issued = [(s, 7) for s in range(1, 101)]
    r = informed.match(close_up, original, issued + [(4211, 7)], KEY)
    assert (r.status, r.student) == ("found", 4211), r
    assert informed.match(close_up, original, issued, KEY).status == "not_found"      # true ID not listed
    clean = leak(original.resize((1008, 806)).crop((60, 160, 660, 500)), quality=75)
    assert informed.match(clean, original, issued + [(4211, 7)], KEY).status == "not_found"


ORIGINAL = " ".join(
    f"Question {i}: calculate the value, choose one option, determine the limit and begin the proof."
    for i in range(8)
)


def test_text():
    marked = text.embed(ORIGINAL, 4211, 7, KEY)
    assert text.FRAME.sub("", marked) == ORIGINAL
    assert text.detect(marked, KEY) == (4211, 7)
    assert text.detect(marked[: len(marked) // 3], KEY) == (4211, 7)
    assert text.detect(ORIGINAL, KEY) is None
    assert text.detect(marked, "other-key") is None
    assert text.detect(marked + text.embed("a b", 1, 1, KEY), KEY) is None      # contradiction
    existing = "keep​this‌too"
    assert text.FRAME.sub("", text.embed(existing, 1, 1, KEY)) == existing


def test_wording():
    pairs = text.load_pairs()
    issued = [(s, 7) for s in range(200)]
    marked = text.embed(ORIGINAL, 42, 7, KEY, pairs)
    retyped = text.FRAME.sub("", marked).lower().replace(",", "")
    r = text.detect_wording(retyped, ORIGINAL, issued, KEY)
    assert (r["status"], r.get("student")) == ("found", 42), r
    partial = retyped[len(retyped) // 3:]
    assert text.detect_wording(partial, ORIGINAL, issued, KEY).get("student") == 42
    assert text.detect_wording(retyped[:80], ORIGINAL, issued, KEY)["status"] == "not_enough_text"
    assert text.detect_wording(ORIGINAL, ORIGINAL, issued, KEY)["status"] == "not_found"
    others = [c for c in issued if c[0] != 42]
    assert text.detect_wording(retyped, ORIGINAL, others, KEY)["status"] == "not_found"


if __name__ == "__main__":
    failed = 0
    for fn in [test_payload, test_text, test_wording, test_dots, test_combined, test_photo_content, test_photo_without_corners, test_page_partly_out_of_shot, test_close_up_with_original]:
        try:
            fn()
            print("PASS", fn.__name__)
        except Exception as e:
            failed += 1
            print("FAIL", fn.__name__, type(e).__name__, e)
    raise SystemExit(failed)
