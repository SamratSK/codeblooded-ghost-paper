"""Evidence hashing, custody metadata, fragment splitting, and typed anchors."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import hashlib
import json
import os
import re
import tempfile
import threading
import uuid
from pathlib import Path


NUMBER_RE = re.compile(r"(?<![\w.^])(?:[-+]?\d+/\d+|[-+]?(?:\d+(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?)(?![\w.])", re.I)
POWER_RE = re.compile(r"\b[a-z][a-z0-9]*\s*\^\s*-?\d+", re.I)
FORMULA_RE = re.compile(r"\b(?:sin|cos|tan|log|ln)\s*\([^)]*\)|\b[a-z][\w]*(?:\s*\^\s*-?\d+)?\s*(?:=|[+*/-])\s*[-+\w.^*/()]+", re.I)
UNIT_RE = re.compile(r"\b(?:m/s(?:\^?\d+)?|kg/m\^?\d+|mol/L|kJ/mol|J\s*s|N\s*m|Pa|Hz|V|Ω|μF|pH)\b", re.I)
INEQUALITY_RE = re.compile(r"(?:<=|>=|!=|<|>)\s*-?\d+(?:\.\d+)?")
PREFIX_RE = re.compile(r"^\s*(?:(?:Q(?:uestion)?\s*)?\d{1,3}\s*[).:\-]|[-*•]\s*)", re.I)


def canonical_number(value: str) -> str:
    """Normalize decimal spellings so 4, 4.0 and 4.00 compare as the same value."""
    try:
        if "/" in value:
            rational = Fraction(value)
        else:
            rational = Fraction(Decimal(value.replace(",", "")))
        denominator = rational.denominator
        remainder = denominator
        for factor in (2, 5):
            while remainder % factor == 0:
                remainder //= factor
        if remainder == 1:
            decimal = Decimal(rational.numerator) / Decimal(denominator)
            return format(decimal.normalize(), "f") if decimal else "0"
        return f"{rational.numerator}/{rational.denominator}"
    except (ValueError, ZeroDivisionError, InvalidOperation):
        return value.casefold()


def _canonical_formula(value: str) -> str:
    compact = re.sub(r"\s+", "", value.casefold()).replace("**", "^")
    return NUMBER_RE.sub(lambda match: canonical_number(match.group()), compact)


def extract_typed_token_counts(text: str) -> dict[str, Counter[str]]:
    """Extract canonical number, formula and unit counts for scoring comparisons."""
    formula_text = UNIT_RE.sub(" ", text)
    formulas = [_canonical_formula(value) for value in FORMULA_RE.findall(formula_text)]
    formulas.extend(_canonical_formula(value) for value in POWER_RE.findall(formula_text))
    formulas.extend(_canonical_formula(value) for value in INEQUALITY_RE.findall(formula_text))
    units = [re.sub(r"\s+", "", value.casefold()).replace("²", "^2")
             for value in UNIT_RE.findall(text)]
    numbers = [canonical_number(value) for value in NUMBER_RE.findall(text)]
    return {"numbers": Counter(numbers), "formulas": Counter(formulas), "units": Counter(units)}


def extract_typed_tokens(text: str) -> dict[str, list[str]]:
    """Extract canonical numeric/algebraic anchors while preserving source text elsewhere."""
    counts = extract_typed_token_counts(text)
    return {
        kind: sorted(values) for kind, values in counts.items()
    }


def split_fragments(text: str) -> list[str]:
    """Split numbered lists, Q1/Q2 lines, and paragraphs into question fragments."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.strip() for line in cleaned.split("\n")]
    fragments: list[str] = []
    current: list[str] = []
    for line in lines:
        if not line:
            if current:
                fragments.append(" ".join(current).strip())
                current = []
            continue
        marker = PREFIX_RE.match(line)
        if marker and current:
            fragments.append(" ".join(current).strip())
            current = []
        line = PREFIX_RE.sub("", line, count=1)
        current.append(line)
    if current:
        fragments.append(" ".join(current).strip())
    return [fragment for fragment in fragments if fragment]


@dataclass(frozen=True)
class Evidence:
    original_bytes: bytes
    original_sha256: str
    text: str
    source_type: str
    custody: dict


@dataclass(frozen=True)
class OCRResult:
    text: str
    engine: str
    status: str
    warning: str | None = None


class EvidenceIntake:
    """Create immutable hashes/custody data before deriving normalized text."""

    _log_lock = threading.Lock()

    def __init__(self, custody_log: str | None = None):
        self.custody_log = custody_log or os.environ.get(
            "GHOST_CUSTODY_LOG", str(Path(tempfile.gettempdir()) / "ghost-paper-custody.jsonl"))
        self._trocr_bundle = None
        self._trocr_lock = threading.Lock()

    def _record(self, custody: dict) -> None:
        try:
            with self._log_lock, open(self.custody_log, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(custody, sort_keys=True) + "\n")
            custody["custody_log_status"] = "recorded"
        except OSError as exc:
            custody["custody_log_status"] = "write_failed"
            custody["custody_log_error"] = str(exc)

    def accept(self, value: str | bytes | list[str], *, source_type: str | None = None) -> Evidence:
        if isinstance(value, list):
            raw = "\n".join(str(item) for item in value).encode("utf-8")
            kind = source_type or "snippet_list"
        elif isinstance(value, str):
            raw = value.encode("utf-8")
            kind = source_type or "text"
        elif isinstance(value, bytes):
            raw = value
            kind = source_type or "bytes"
        else:
            raise TypeError("evidence must be text, bytes, or a list of snippets")
        original_hash = hashlib.sha256(raw).hexdigest()
        text = raw.decode("utf-8-sig", errors="replace")
        derived_hash = None if kind in {"image", "handwritten_image", "pdf"} else hashlib.sha256(text.encode("utf-8")).hexdigest()
        custody = {
            "artifact_id": str(uuid.uuid4()),
            "original_sha256": original_hash,
            "received_at": datetime.now(timezone.utc).isoformat(),
            "source_type": kind,
            "derived_text_sha256": derived_hash,
            "byte_length": len(raw),
            "prov_type": "prov:Entity",
        }
        custody["prov"] = {"entity": "prov:Entity", "activity": "prov:Activity",
                           "used": original_hash, "generated": derived_hash}
        self._record(custody)
        return Evidence(raw, original_hash, text, kind, custody)

    def record_derivation(self, custody: dict, text: str) -> dict:
        """Append a provenance activity connecting received bytes to extracted text."""
        derived_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        record = dict(custody)
        record.update({"derived_text_sha256": derived_hash,
                       "prov": {"entity": "prov:Entity", "activity": "prov:Activity",
                                "used": custody["original_sha256"], "generated": derived_hash},
                       "activity_type": "local_text_extraction"})
        self._record(record)
        return record

    @staticmethod
    def text_line_crops(image):
        """Split a page image into horizontal text lines for line-recognition models."""
        try:
            import numpy as np
        except ImportError as exc:
            raise RuntimeError("image preprocessing unavailable; install the 'handwriting' extra") from exc
        from PIL import ImageOps
        gray = ImageOps.autocontrast(image.convert("L"))
        pixels = np.asarray(gray)
        ink = pixels < 190
        if not ink.any():
            return []
        row_counts = ink.sum(axis=1)
        threshold = max(2, int(pixels.shape[1] * 0.0015))
        active = row_counts >= threshold
        # Bridge small gaps caused by dotted letters and detached ascenders/descenders.
        max_gap = max(2, int(pixels.shape[0] * 0.004))
        start = None
        last = None
        bands = []
        for y, on in enumerate(active):
            if on:
                if start is None:
                    start = y
                last = y
            elif start is not None and y - last > max_gap:
                bands.append((start, last + 1))
                start = last = None
        if start is not None:
            bands.append((start, last + 1))
        if not bands:
            return [image.convert("RGB")]
        height, width = pixels.shape
        pad_y = max(3, int(height * 0.008))
        crops = []
        for top, bottom in bands:
            top, bottom = max(0, top - pad_y), min(height, bottom + pad_y)
            columns = np.flatnonzero(ink[top:bottom].any(axis=0))
            if not len(columns):
                continue
            pad_x = max(4, int(width * 0.01))
            left, right = max(0, int(columns[0]) - pad_x), min(width, int(columns[-1]) + pad_x + 1)
            if bottom - top >= 5 and right - left >= 8:
                crops.append(image.crop((left, top, right, bottom)).convert("RGB"))
        return crops or [image.convert("RGB")]

    def _handwriting_model(self):
        """Load TrOCR from disk only; the first call must never download weights."""
        if self._trocr_bundle is not None:
            return self._trocr_bundle
        try:
            import torch
            from transformers import TrOCRProcessor, VisionEncoderDecoderModel
        except ImportError as exc:
            raise RuntimeError(f"handwriting OCR dependencies could not load: {exc}") from exc
        model_name = os.environ.get("GHOST_HANDWRITING_MODEL", "microsoft/trocr-small-handwritten")
        try:
            processor = TrOCRProcessor.from_pretrained(model_name, local_files_only=True)
            model = VisionEncoderDecoderModel.from_pretrained(model_name, local_files_only=True)
        except (OSError, ValueError, RuntimeError) as exc:
            raise RuntimeError(
                "local TrOCR handwriting model is not cached; see README to prepare it before offline use"
            ) from exc
        device = "cuda" if torch.cuda.is_available() else "cpu"
        model = model.to(device).eval()
        with self._trocr_lock:
            if self._trocr_bundle is None:
                self._trocr_bundle = (processor, model, device, torch)
        return self._trocr_bundle

    def handwriting_to_text(self, image_bytes: bytes) -> OCRResult:
        """Recognize handwritten English notes with local, single-line TrOCR inference."""
        try:
            from PIL import Image, ImageOps
            import io
        except ImportError as exc:
            raise RuntimeError(f"handwriting OCR requires Pillow, but it could not load: {exc}") from exc
        try:
            image = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("RGB")
        except Exception as exc:
            raise ValueError("could not decode image; upload a valid PNG, JPEG, or TIFF") from exc
        crops = self.text_line_crops(image)
        if not crops:
            return OCRResult("", "trocr-small-handwritten", "no_text_detected")
        processor, model, device, torch = self._handwriting_model()
        lines = []
        for crop in crops[:120]:
            inputs = processor(images=crop, return_tensors="pt").pixel_values.to(device)
            with torch.inference_mode():
                generated = model.generate(inputs, max_new_tokens=128, num_beams=2)
            line = processor.batch_decode(generated, skip_special_tokens=True)[0].strip()
            if line:
                lines.append(line)
        return OCRResult("\n".join(lines), "trocr-small-handwritten", "ok")

    def _printed_ocr(self, image_bytes: bytes) -> OCRResult:
        try:
            from rapidocr_onnxruntime import RapidOCR
            from PIL import Image, ImageOps
            import io
            import numpy as np
        except ImportError as exc:
            raise RuntimeError("local image OCR unavailable; install the 'ocr' extra") from exc
        try:
            image = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("RGB")
        except Exception as exc:
            raise ValueError("could not decode image; upload a valid PNG, JPEG, or TIFF") from exc
        result, _ = RapidOCR()(np.asarray(image))
        text = "\n".join(str(row[1]) for row in (result or []) if len(row) > 1)
        return OCRResult(text, "rapidocr", "ok" if text else "no_text_detected")

    def recognize_image(self, image_bytes: bytes, *, mode: str = "printed") -> OCRResult:
        """Select printed, handwritten, or automatic local OCR with explicit fallback status."""
        if mode not in {"printed", "handwritten", "auto"}:
            raise ValueError("OCR mode must be 'printed', 'handwritten', or 'auto'")
        if mode == "printed":
            return self._printed_ocr(image_bytes)
        if mode == "handwritten":
            try:
                return self.handwriting_to_text(image_bytes)
            except RuntimeError as exc:
                fallback = self._printed_ocr(image_bytes)
                return OCRResult(fallback.text, fallback.engine, "handwriting_model_unavailable",
                                 str(exc))
        printed = self._printed_ocr(image_bytes)
        if printed.text.strip():
            return printed
        try:
            return self.handwriting_to_text(image_bytes)
        except RuntimeError as exc:
            return OCRResult(printed.text, printed.engine, "no_text_model_unavailable", str(exc))

    def image_to_text(self, image_bytes: bytes, *, mode: str = "printed") -> str:
        """Backwards-compatible text-only wrapper around local OCR selection."""
        return self.recognize_image(image_bytes, mode=mode).text

    def pdf_to_text(self, pdf_bytes: bytes) -> str:
        """Extract selectable PDF text locally, falling back to optional OCR per page."""
        try:
            import pymupdf
        except ImportError as exc:
            raise RuntimeError("local PDF extraction unavailable; install the 'ocr' extra") from exc
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        chunks = []
        for page in doc:
            text = page.get_text().strip()
            if not text:
                pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
                text = self.image_to_text(pix.tobytes("png"))
            chunks.append(text)
        return "\n\n".join(chunks)
