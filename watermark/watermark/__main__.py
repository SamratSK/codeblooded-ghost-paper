import argparse
import json
import os
import sys
from pathlib import Path

from PIL import Image, ImageOps

from . import text


def main():
    p = argparse.ArgumentParser(prog="watermark")
    p.add_argument("action", choices=["embed", "detect"])
    p.add_argument("kind", choices=["image", "text"])
    p.add_argument("input")
    p.add_argument("-o", "--output")
    p.add_argument("--student", type=int)
    p.add_argument("--exam", type=int)
    p.add_argument("--key", default=os.environ.get("WATERMARK_KEY"), help="or set WATERMARK_KEY")
    p.add_argument("--wording", action="store_true", help="text: also vary words from words.json")
    p.add_argument("--original", help="text detect: unmarked original, for retyped leaks")
    p.add_argument("--candidates", help='text detect: issued IDs as "student:exam,student:exam"')
    p.add_argument("--corners", help='hard photos only: "x,y x,y x,y x,y" from top-left, clockwise')
    p.add_argument("--size", help='photo: original "WIDTHxHEIGHT"')
    a = p.parse_args()

    if not a.key:
        p.error("--key or WATERMARK_KEY is required")
    if a.action == "embed" and (a.student is None or a.exam is None or not a.output):
        p.error("embed needs --student, --exam and --output")

    if a.kind == "image":
        from . import image            # loads torch only when needed

        img = ImageOps.exif_transpose(Image.open(a.input))
        if a.action == "embed":
            image.embed(img, a.student, a.exam, a.key).save(a.output)
            return
        corners = [tuple(map(float, c.split(","))) for c in a.corners.split()] if a.corners else None
        size = tuple(map(int, a.size.lower().split("x"))) if a.size else None
        r = image.detect(img, a.key, corners, size)
        print(json.dumps(r.__dict__))
        sys.exit(0 if r.status == "found" else 1)

    body = Path(a.input).read_text("utf-8-sig")
    if a.action == "embed":
        pairs = text.load_pairs() if a.wording else None
        Path(a.output).write_text(text.embed(body, a.student, a.exam, a.key, pairs), "utf-8")
        return
    hit = text.detect(body, a.key)
    if hit:
        r = {"status": "found", "student": hit[0], "exam": hit[1], "method": "hidden_characters"}
    elif a.original and a.candidates:
        ids = [tuple(map(int, c.split(":"))) for c in a.candidates.split(",")]
        original = Path(a.original).read_text("utf-8-sig")
        r = text.detect_wording(body, original, ids, a.key) | {"method": "wording"}
    else:
        r = {"status": "not_found"}
    print(json.dumps(r))
    sys.exit(0 if r["status"] == "found" else 1)


main()
