"""Local demo UI:  uv run python ui.py  then open http://127.0.0.1:8000"""
import base64
import io
import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from PIL import Image, ImageOps

from watermark import image, informed, text

HERE = Path(__file__).parent
MAX_BODY = 30_000_000


def demo_key() -> str:
    if os.environ.get("WATERMARK_KEY"):
        return os.environ["WATERMARK_KEY"]
    path = HERE / ".demo-key"          # kept so marks stay readable after a restart
    if not path.exists():
        path.write_text(secrets.token_hex(16))
    return path.read_text().strip()


KEY = demo_key()


def read_image(url: str) -> Image.Image:
    img = Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1])))
    return ImageOps.exif_transpose(img).convert("RGB")   # match what the browser shows


def data_url(img: Image.Image, fmt="PNG", **opts) -> str:
    buf = io.BytesIO()
    img.save(buf, fmt, **opts)
    return f"data:image/{fmt.lower()};base64," + base64.b64encode(buf.getvalue()).decode()


def handle(path: str, d: dict) -> dict:
    if path == "/embed-image":
        return {"image": data_url(image.embed(read_image(d["image"]), int(d["student"]), int(d["exam"]), KEY))}
    if path == "/leak":                 # simulate a forwarded low-res copy
        img = read_image(d["image"])
        width = max(64, min(int(d["width"]), img.width))
        img = img.resize((width, round(img.height * width / img.width)), Image.LANCZOS)
        return {"image": data_url(img, "JPEG", quality=int(d["quality"]))}
    if path == "/detect-image":
        corners, size = d.get("corners"), d.get("size")
        leak = read_image(d["image"])
        result = image.detect(leak, KEY, corners, tuple(size) if size else None)
        if result.status != "found" and d.get("original"):      # close-up: compare with each copy
            ids = range(int(d["first"]), int(d["last"]) + 1)
            candidates = [(s, int(d["exam"])) for s in [*ids[:2000], int(d["student"])]]
            compared = informed.match(leak, read_image(d["original"]), candidates, KEY)
            if compared.status == "found":
                result = compared
        return result.__dict__
    if path == "/embed-text":
        pairs = text.load_pairs() if d.get("wording") else None
        return {"text": text.embed(d["text"], int(d["student"]), int(d["exam"]), KEY, pairs)}
    if path == "/detect-text":
        hit = text.detect(d["text"], KEY)
        if hit:
            return {"status": "found", "student": hit[0], "exam": hit[1], "method": "hidden characters"}
        if d.get("original"):
            ids = [(s, int(d["exam"])) for s in range(int(d["first"]), int(d["last"]) + 1)][:5000]
            return text.detect_wording(d["text"], d["original"], ids, KEY) | {"method": "wording"}
        return {"status": "not_found"}
    raise ValueError("unknown request")


class Handler(BaseHTTPRequestHandler):
    def reply(self, code: int, body: bytes, kind: str):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def local(self) -> bool:             # blocks DNS-rebinding from other websites
        return self.headers.get("Host", "").split(":")[0] in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self.local() or self.path != "/":
            return self.reply(404, b"not found", "text/plain")
        self.reply(200, (HERE / "ui.html").read_bytes(), "text/html; charset=utf-8")

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            # JSON content type forces a CORS preflight, so other sites cannot post here
            if not self.local() or self.headers.get("Content-Type") != "application/json" or length > MAX_BODY:
                raise ValueError("request refused (too large or not from this page)")
            out, code = handle(self.path, json.loads(self.rfile.read(length))), 200
        except Exception as e:
            out, code = {"error": f"{type(e).__name__}: {e}"}, 400
        self.reply(code, json.dumps(out).encode(), "application/json")


if __name__ == "__main__":
    print("http://127.0.0.1:8000")
    HTTPServer(("127.0.0.1", 8000), Handler).serve_forever()
