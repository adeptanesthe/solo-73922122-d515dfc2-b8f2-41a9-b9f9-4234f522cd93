"""Pydantic 请求/响应模型。"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .review import MAX_MANUSCRIPTS, MAX_RESPONSES, MIN_MANUSCRIPTS, N_BATCHES

Winner = Literal["left", "right"]


# ---------- 登记 ----------

class NamedIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class NamedOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str


# ---------- 场次 / 答卷 ----------

class PairIn(BaseModel):
    manuscript_id: str = Field(min_length=1, max_length=100)
    editor_id: int
    left_model_id: int
    right_model_id: int

    @model_validator(mode="after")
    def _distinct_models(self):
        if self.left_model_id == self.right_model_id:
            raise ValueError("left_model_id 与 right_model_id 必须是不同模型")
        return self


class ResponseIn(PairIn):
    """登记一份已有答卷（直接成为实收场次）。"""

    winner: Winner


class SubmitIn(BaseModel):
    winner: Winner


class MatchOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    manuscript_id: str
    editor_id: int
    left_model_id: int
    right_model_id: int
    status: str
    winner: str | None
    origin: str
    created_at: datetime | None


# ---------- 排名 ----------

class ModelScore(BaseModel):
    model_id: int
    name: str
    score: float
    rank: int


class EditorBias(BaseModel):
    editor_id: int
    name: str
    bias: float


class RankingOk(BaseModel):
    status: Literal["ok"] = "ok"
    reference_model_id: int | None
    l2: float
    rank: int
    n_params: int
    n_responses: int
    n_pending: int
    neg_log_likelihood: float | None
    optimizer_success: bool | None
    models: list[ModelScore]
    editors: list[EditorBias]


class PlannedMatch(BaseModel):
    manuscript_id: str
    editor_id: int
    left_model_id: int
    right_model_id: int


class PlanOut(BaseModel):
    feasible: bool
    max_candidates: int
    candidates_considered: int
    n_selected: int
    matches: list[PlannedMatch]
    max_achievable_rank: int | None = None
    note: str


class RankingInsufficient(BaseModel):
    status: Literal["insufficient_rank"] = "insufficient_rank"
    rank: int
    n_params: int
    deficiency: int
    n_responses: int
    n_pending: int
    plan: PlanOut


class ApplyOk(BaseModel):
    status: Literal["sent"] = "sent"
    rank_before: int
    n_params: int
    deficiency: int
    created: list[MatchOut]


# ---------- 状态 ----------

class ManuscriptOut(BaseModel):
    manuscript_id: str
    status: str  # free | occupied | supplemented
    n_matches: int


class StatusOut(BaseModel):
    n_models: int
    n_editors: int
    reference_model_id: int | None
    matches: dict[str, int]
    n_params: int
    rank_received: int
    rank_with_pending: int
    full_rank: bool


# ---------- 选稿复核 ----------

class ReviewOrderIn(BaseModel):
    model_a_id: int = Field(description="首个模型（统计其领先比例）")
    model_b_id: int = Field(description="对照模型")
    seed: int = Field(ge=0, le=2**31 - 1, description="随机种子；抽样只由 (种子, 轮号) 决定")

    @model_validator(mode="after")
    def _distinct_models(self):
        if self.model_a_id == self.model_b_id:
            raise ValueError("model_a_id 与 model_b_id 必须是不同模型")
        return self


class ReviewOrderOut(BaseModel):
    id: int
    model_a_id: int
    model_b_id: int
    model_a_name: str
    model_b_name: str
    seed: int
    l2: float
    n_manuscripts: int = Field(description=f"开单时原稿数（限 {MIN_MANUSCRIPTS}..{MAX_MANUSCRIPTS}）")
    n_responses_snapshot: int = Field(description=f"开单时实收答卷数（至多 {MAX_RESPONSES}）")
    n_editors_snapshot: int
    n_rounds: int
    batch_size: int
    n_batches: int
    snapshot_signature: str
    created_at: datetime | None


class ReviewRoundOut(BaseModel):
    round_index: int
    batch_index: int
    n_design_rows: int
    rank: int
    identifiable: bool
    score_a: float | None
    score_b: float | None
    score_diff: float | None
    optimizer_success: bool
    result: Literal["lead", "not_lead", "unknown"]
    draws: list[str]


class ReviewBatchOut(BaseModel):
    batch_index: int = Field(ge=0, le=N_BATCHES - 1)
    status: Literal["done", "failed", "pending"]
    failure_message: str | None = None
    rounds: list[ReviewRoundOut] = []


class ReviewBatchSubmitIn(BaseModel):
    batch_index: int = Field(ge=0, le=N_BATCHES - 1)


class ReviewSummaryOut(BaseModel):
    completed_rounds: int
    n_lead: int
    n_not_lead: int
    n_unknown: int
    lower_bound: float | None = Field(description="首个模型领先比例下界：未知当作未领先")
    upper_bound: float | None = Field(description="首个模型领先比例上界：未知当作领先")
    complete: bool


class ReviewStatusOut(BaseModel):
    order: ReviewOrderOut
    batches: list[ReviewBatchOut]
    summary: ReviewSummaryOut
    data_changed: bool = Field(description="当前实收答卷与开单快照不同则为 true")
    current_n_responses: int
    current_signature: str
    note: str
