"""Pydantic v2 API and report schemas for the forensics pipeline."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class QuestionItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    topic: int
    setter: int
    difficulty: float = 0.0
    text: str
    options: list[str] = Field(default_factory=list)


class CustodyRecord(BaseModel):
    artifact_id: str
    original_sha256: str
    received_at: datetime
    source_type: str
    derived_text_sha256: str
    byte_length: int


class CandidateProbability(BaseModel):
    question_id: str
    probability: float = Field(ge=0, le=1)
    retrieval_score: float
    reranker_score: float
    numeric_consistency: float
    triage: Literal["verified", "review", "decoy"]


class FragmentReport(BaseModel):
    fragment_id: str
    text: str
    typed_tokens: dict[str, list[str]]
    candidates: list[CandidateProbability] = Field(default_factory=list)
    p_fake: float = Field(ge=0, le=1)
    selected_question_id: str | None = None
    llm_judge_status: str = "disabled"
    llm_judge_reason: str | None = None


class HypothesisPosterior(BaseModel):
    hypothesis: str
    posterior: float = Field(ge=0, le=1)
    log_score: float
    sources: list[dict] = Field(default_factory=list)
    mixing_shares: list[float] = Field(default_factory=list)


class AttributionReport(BaseModel):
    model_config = ConfigDict(extra="allow")
    artifact_id: str
    verified_facts: dict
    statistical_inference: dict
    fragments: list[FragmentReport]


class SearchFragmentRequest(BaseModel):
    fragment: str = Field(min_length=1, max_length=20_000)
    top_k: int = Field(default=8, ge=1, le=50)
    enable_llm_judge: bool = False


class InvestigateRequest(BaseModel):
    text: str = Field(min_length=1, max_length=200_000)
    source_type: str = "text"
    merkle_verified: bool | None = None
    enable_llm_judge: bool = False
    ocr_mode: Literal["printed", "handwritten", "auto"] = "printed"


class IndexRequest(BaseModel):
    bank_path: str | None = None
    papers_path: str | None = None
    calibrate: bool = True
