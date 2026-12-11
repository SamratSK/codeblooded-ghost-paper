"""Optional FastAPI endpoints for local indexing and evidence investigations."""
from __future__ import annotations

import json
import os
from pathlib import Path

try:
    from fastapi import APIRouter, HTTPException, Request
    from fastapi.responses import FileResponse
except ImportError as exc:  # pragma: no cover - depends on optional web extra
    raise RuntimeError("FastAPI routes require `uv sync --extra forensics`") from exc

from .schemas import IndexRequest, InvestigateRequest, SearchFragmentRequest
from .service import ForensicsService

router = APIRouter(prefix="/forensics", tags=["forensics"])
_service_instance: ForensicsService | None = None
_repo_root = Path(__file__).resolve().parents[2]
_UI_FONT_NAMES = frozenset({
    "cal-sans-400.woff2", "figtree-400.woff2", "figtree-500.woff2",
    "figtree-600.woff2", "figtree-700.woff2", "jetbrains-mono-500.woff2",
})


def configure_forensics_service(service: ForensicsService) -> None:
    global _service_instance
    _service_instance = service


def _service() -> ForensicsService:
    global _service_instance
    if _service_instance is None:
        enabled = os.environ.get("GHOST_FORENSICS_MODELS", "1").lower() not in {"0", "false", "no"}
        _service_instance = ForensicsService(use_models=enabled)
    return _service_instance


def _load_local_json(path: str | None) -> list[dict] | None:
    if path is None:
        return None
    resolved = Path(path).resolve()
    if not resolved.is_relative_to(_repo_root):
        raise HTTPException(status_code=400, detail="index paths must be inside the repository")
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=f"could not load local JSON: {exc}") from exc
    if not isinstance(data, list):
        raise HTTPException(status_code=400, detail="index file must contain a JSON list")
    return data


@router.post("/index")
def index_bank(payload: IndexRequest):
    global _service_instance
    bank = _load_local_json(payload.bank_path)
    papers = _load_local_json(payload.papers_path)
    if bank is not None or papers is not None:
        current = _service()
        _service_instance = ForensicsService(bank or current.bank, papers or current.papers,
                                             use_models=current.retriever.model_name is not None,
                                             cache_dir=current.cache_dir)
    try:
        return _service().index(calibrate=payload.calibrate)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/ui", include_in_schema=False)
def search_ui():
    """Serve the local evidence-search workbench."""
    return FileResponse(_repo_root / "app" / "mockup" / "index.html")


@router.get("/ui/fonts/{font_name}", include_in_schema=False)
def search_ui_font(font_name: str):
    """Serve the UI's self-hosted LabLink design-system fonts."""
    if font_name not in _UI_FONT_NAMES:
        raise HTTPException(status_code=404, detail="font not found")
    return FileResponse(_repo_root / "app" / "mockup" / "fonts" / font_name,
                        media_type="font/woff2")


@router.get("/sample-handwritten.png", include_in_schema=False)
def sample_handwritten_image():
    """Serve the bundled handwriting example used by the UI."""
    return FileResponse(_repo_root / "app" / "mockup" / "sample-handwritten.png",
                        media_type="image/png")


@router.get("/health", include_in_schema=False)
def health():
    service = _service()
    return {"status": "ok", "models": service.model_status}


@router.post("/search-fragment")
def search_fragment(payload: SearchFragmentRequest):
    try:
        return _service().search_fragment(payload.fragment, top_k=payload.top_k,
                                          enable_llm_judge=payload.enable_llm_judge)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/investigate")
async def investigate(request: Request):
    content_type = request.headers.get("content-type", "").lower()
    try:
        if "application/json" in content_type:
            payload = InvestigateRequest.model_validate(await request.json())
            return _service().investigate_text(payload.text, source_type=payload.source_type,
                                               merkle_verified=payload.merkle_verified,
                                               enable_llm_judge=payload.enable_llm_judge)
        raw = await request.body()
        source_type = request.query_params.get("source_type", "image" if "image/" in content_type else
                                              "pdf" if "pdf" in content_type else "bytes")
        verified_text = request.query_params.get("merkle_verified")
        merkle_verified = None if verified_text is None else verified_text.lower() in {"true", "1", "yes"}
        return _service().investigate_bytes(raw, source_type=source_type,
                                            merkle_verified=merkle_verified,
                                            enable_llm_judge=request.query_params.get("enable_llm_judge") == "true",
                                            ocr_mode=request.query_params.get("ocr_mode", "printed"))
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
