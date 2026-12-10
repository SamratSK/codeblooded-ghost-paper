"""Handwritten-image intake examples: page splitting, OCR orchestration, and custody."""
from __future__ import annotations

import hashlib
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

PIL = pytest.importorskip("PIL")
from PIL import Image, ImageDraw, ImageFont

from app.forensics.intake import EvidenceIntake, OCRResult
from app.forensics.service import ForensicsService


EXAMPLES = [
    "Q1: A cart moves at 5 m/s.",
    "Find its velocity after 3 seconds.",
    "Force = 12 N; x^2 = 16.",
]


def handwritten_page() -> bytes:
    """Render three handwritten-style lines as local OCR fixtures."""
    image = Image.new("RGB", (1180, 430), "white")
    draw = ImageDraw.Draw(image)
    font_path = Path("C:/Windows/Fonts/segoepr.ttf")
    font = ImageFont.truetype(str(font_path), 38) if font_path.exists() else ImageFont.load_default()
    for y, line in zip((35, 165, 295), EXAMPLES):
        draw.text((45, y), line, font=font, fill=(20, 20, 20), stroke_width=0)
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


class _FakeTensor:
    def to(self, _device):
        return self


class _FakeProcessor:
    def __init__(self):
        self.calls = 0

    def __call__(self, *, images, return_tensors):
        assert images.mode == "RGB" and return_tensors == "pt"
        self.calls += 1
        return SimpleNamespace(pixel_values=_FakeTensor())

    def batch_decode(self, generated, skip_special_tokens):
        assert skip_special_tokens
        return generated


class _FakeModel:
    def __init__(self):
        self.calls = 0

    def generate(self, _pixels, **_kwargs):
        self.calls += 1
        return [f"sample line {self.calls}"]


class _FakeTorch:
    @staticmethod
    def inference_mode():
        return nullcontext()


def test_handwritten_examples_and_service_custody(tmp_path, monkeypatch):
    sample = handwritten_page()
    page = Image.open(BytesIO(sample))
    crops = EvidenceIntake.text_line_crops(page)
    assert len(crops) == 3
    assert all(5 < crop.height < page.height // 2 for crop in crops)

    processor = _FakeProcessor()
    intake = EvidenceIntake(str(tmp_path / "custody.jsonl"))
    model = _FakeModel()
    intake._handwriting_model = lambda: (processor, model, "cpu", _FakeTorch)
    recognized = intake.handwriting_to_text(sample)
    assert recognized.text.splitlines() == ["sample line 1", "sample line 2", "sample line 3"]
    assert recognized.engine == "trocr-small-handwritten" and recognized.status == "ok"
    assert processor.calls == 3

    monkeypatch.setenv("GHOST_CUSTODY_LOG", str(tmp_path / "service-custody.jsonl"))
    bank = [{"id": "Q0001", "topic": 0, "setter": 0, "difficulty": 0.0,
             "text": "A cart moves at 5 m/s. Find its velocity after 3 seconds.",
             "options": ["1", "2", "3", "4"]}]
    service = ForensicsService(bank, use_models=False, cache_dir=tmp_path / "cache")
    service.intake._handwriting_model = lambda: (processor, _FakeModel(), "cpu", _FakeTorch)
    report = service.investigate_bytes(sample, source_type="handwritten_image")
    assert report["verified_facts"]["original_sha256"] == hashlib.sha256(sample).hexdigest()
    assert report["verified_facts"]["text_extraction"]["mode"] == "handwritten"
    assert report["verified_facts"]["text_extraction"]["engine"] == "trocr-small-handwritten"
    assert report["verified_facts"]["custody"]["derived_text_sha256"]


def test_handwriting_model_missing_reports_printed_fallback(tmp_path):
    intake = EvidenceIntake(str(tmp_path / "custody.jsonl"))
    intake._handwriting_model = lambda: (_ for _ in ()).throw(
        RuntimeError("model is not cached; install handwriting extra"))
    intake._printed_ocr = lambda _image: OCRResult("printed fallback", "rapidocr", "ok")
    result = intake.recognize_image(handwritten_page(), mode="handwritten")
    assert result.text == "printed fallback"
    assert result.status == "handwriting_model_unavailable"
    assert "not cached" in result.warning
