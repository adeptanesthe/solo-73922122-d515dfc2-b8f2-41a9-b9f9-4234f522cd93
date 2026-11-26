"""选稿复核（bootstrap）核心逻辑。

编辑部想知道"模型 A 领先模型 B"的结论有多依赖选稿：
- 开单时冻结当时的模型、编辑与实收答卷快照（新收答卷只纳入新单）；
- 共 N_ROUNDS=64 轮，每轮有放回抽取与原稿数相同数量的稿件，
  每抽中一次就把该稿的全部答卷计入该轮（重复抽中则重复计入）；
- 每轮沿用 Bradley–Terry（l2=0.1）拟合，按该轮设计矩阵的行空间
  判断 A−B 分差能否辨识，不能辨识记为未知；
- 抽样只由 (订单种子, 轮号) 决定，与批次/提交顺序无关；
- 批次按 8 轮划分，同一批重算结果一致（可安全重试），
  拟合失败的批次整批不计、可重跑。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

import numpy as np

from .bt import (
    ParamSpace,
    build_param_space,
    contrast_identifiable,
    contrast_vector,
    design_matrix,
    fit_bradley_terry,
)

N_ROUNDS = 64
BATCH_SIZE = 8
N_BATCHES = N_ROUNDS // BATCH_SIZE  # 8 批
MIN_MANUSCRIPTS = 2
MAX_MANUSCRIPTS = 12
MAX_RESPONSES = 300
REVIEW_L2 = 0.1

# 每轮结论
LEAD = "lead"  # 首个模型可辨识地领先
NOT_LEAD = "not_lead"  # 可辨识但未领先（落后或持平）
UNKNOWN = "unknown"  # 分差在该轮设计下不可辨识


@dataclass(frozen=True)
class SnapshotResponse:
    match_id: int
    manuscript_id: str
    editor_id: int
    left_model_id: int
    right_model_id: int
    winner: str  # "left" | "right"


@dataclass(frozen=True)
class Snapshot:
    """开单时刻的数据冻结。"""

    model_ids: tuple[int, ...]
    editor_ids: tuple[int, ...]
    reference_model_id: int | None
    responses: tuple[SnapshotResponse, ...]
    manuscript_ids: tuple[str, ...]

    @property
    def n_responses(self) -> int:
        return len(self.responses)

    @property
    def n_manuscripts(self) -> int:
        return len(self.manuscript_ids)

    def to_json(self) -> str:
        return json.dumps(
            {
                "model_ids": list(self.model_ids),
                "editor_ids": list(self.editor_ids),
                "reference_model_id": self.reference_model_id,
                "responses": [r.__dict__ for r in self.responses],
                "manuscript_ids": list(self.manuscript_ids),
            },
            ensure_ascii=False,
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, text: str) -> "Snapshot":
        data = json.loads(text)
        return cls(
            model_ids=tuple(data["model_ids"]),
            editor_ids=tuple(data["editor_ids"]),
            reference_model_id=data["reference_model_id"],
            responses=tuple(SnapshotResponse(**r) for r in data["responses"]),
            manuscript_ids=tuple(data["manuscript_ids"]),
        )

    def signature(self) -> str:
        """快照内容指纹：当前实收答卷与开单时不同则指纹不同。"""
        return hashlib.sha256(self.to_json().encode("utf-8")).hexdigest()[:16]


@dataclass
class RoundResult:
    round_index: int  # 0..63
    batch_index: int  # 0..7
    n_design_rows: int  # 该轮设计矩阵行数（含重复抽中的答卷）
    rank: int
    identifiable: bool
    score_a: float | None
    score_b: float | None
    score_diff: float | None  # score(A) - score(B)
    optimizer_success: bool
    result: str  # lead | not_lead | unknown
    draws: list[str] = field(default_factory=list)  # 该轮抽中的原稿号（按抽取顺序）


@dataclass
class BatchOutcome:
    batch_index: int
    rounds: list[RoundResult]
    fit_failed: bool
    failure_message: str | None = None


# ---------------------------------------------------------------- 快照

def build_snapshot(
    model_ids: list[int],
    editor_ids: list[int],
    reference_model_id: int | None,
    responses: list[SnapshotResponse],
) -> Snapshot:
    manuscript_ids = tuple(sorted({r.manuscript_id for r in responses}))
    return Snapshot(
        model_ids=tuple(sorted(model_ids)),
        editor_ids=tuple(sorted(editor_ids)),
        reference_model_id=reference_model_id,
        responses=tuple(sorted(responses, key=lambda r: r.match_id)),
        manuscript_ids=manuscript_ids,
    )


# ---------------------------------------------------------------- 抽样

def round_rng(seed: int, round_index: int) -> np.random.Generator:
    """每轮独立的随机数流：只由 (种子, 轮号) 决定，与提交顺序无关。"""
    # SeedSequence 的 spawn 保证不同轮号得到独立、确定的流
    return np.random.default_rng(np.random.SeedSequence([int(seed), int(round_index)]))


def draw_manuscripts(seed: int, round_index: int, manuscript_ids: tuple[str, ...]) -> list[str]:
    """有放回抽取与原稿数相同数量的稿件。"""
    rng = round_rng(seed, round_index)
    n = len(manuscript_ids)
    idx = rng.integers(0, n, size=n)
    return [manuscript_ids[i] for i in idx]


# ---------------------------------------------------------------- 单轮

def _param_space(snapshot: Snapshot) -> ParamSpace:
    return build_param_space(
        snapshot.model_ids,
        snapshot.editor_ids,
        snapshot.reference_model_id,
    )


def _score_of(model_id: int, theta: np.ndarray, ps: ParamSpace) -> float:
    if model_id == ps.reference_model_id:
        return 0.0
    return float(theta[ps.score_col[model_id]])


def compute_round_for_pair(
    snapshot: Snapshot,
    model_a_id: int,
    model_b_id: int,
    seed: int,
    round_index: int,
    l2: float = REVIEW_L2,
) -> RoundResult:
    batch_index = round_index // BATCH_SIZE
    ps = _param_space(snapshot)
    draws = draw_manuscripts(seed, round_index, snapshot.manuscript_ids)

    by_ms: dict[str, list[SnapshotResponse]] = {}
    for r in snapshot.responses:
        by_ms.setdefault(r.manuscript_id, []).append(r)

    selected: list[SnapshotResponse] = []
    for ms in draws:
        selected.extend(by_ms.get(ms, ()))

    rows = [(r.left_model_id, r.right_model_id, r.editor_id) for r in selected]
    X = design_matrix(rows, ps)
    rank = int(np.linalg.matrix_rank(X)) if X.size else 0
    contrast = contrast_vector(model_a_id, model_b_id, ps)
    identifiable = contrast_identifiable(X, contrast)

    if not identifiable:
        return RoundResult(
            round_index=round_index,
            batch_index=batch_index,
            n_design_rows=len(rows),
            rank=rank,
            identifiable=False,
            score_a=None,
            score_b=None,
            score_diff=None,
            optimizer_success=False,
            result=UNKNOWN,
            draws=draws,
        )

    y = np.array([1.0 if r.winner == "left" else 0.0 for r in selected])
    fit = fit_bradley_terry(X, y, l2)
    score_a = _score_of(model_a_id, fit.theta, ps)
    score_b = _score_of(model_b_id, fit.theta, ps)
    if not fit.success:
        # 拟合失败：结论不可用，compute_batch 会据此让整批失败回滚
        result = UNKNOWN
    else:
        result = LEAD if score_a > score_b else NOT_LEAD

    return RoundResult(
        round_index=round_index,
        batch_index=batch_index,
        n_design_rows=len(rows),
        rank=rank,
        identifiable=True,
        score_a=score_a,
        score_b=score_b,
        score_diff=score_a - score_b,
        optimizer_success=bool(fit.success),
        result=result,
        draws=draws,
    )


def compute_batch(
    snapshot: Snapshot,
    model_a_id: int,
    model_b_id: int,
    seed: int,
    batch_index: int,
    l2: float = REVIEW_L2,
) -> BatchOutcome:
    """计算一批（8 轮）。任一轮拟合失败则整批失败、不计入结果。"""
    start = batch_index * BATCH_SIZE
    rounds: list[RoundResult] = []
    for round_index in range(start, start + BATCH_SIZE):
        outcome = compute_round_for_pair(
            snapshot, model_a_id, model_b_id, seed, round_index, l2
        )
        if outcome.identifiable and not outcome.optimizer_success:
            return BatchOutcome(
                batch_index=batch_index,
                rounds=[],
                fit_failed=True,
                failure_message=f"轮次 {round_index} Bradley–Terry 拟合失败，整批不计",
            )
        rounds.append(outcome)
    return BatchOutcome(batch_index=batch_index, rounds=rounds, fit_failed=False)


# ---------------------------------------------------------------- 汇总

@dataclass
class LeadBounds:
    completed_rounds: int
    n_lead: int
    n_not_lead: int
    n_unknown: int
    lower: float | None  # 未知当作未领先
    upper: float | None  # 未知当作领先

    @property
    def complete(self) -> bool:
        return self.completed_rounds == N_ROUNDS


def summarize(rounds: list[RoundResult]) -> LeadBounds:
    n_lead = sum(1 for r in rounds if r.result == LEAD)
    n_not_lead = sum(1 for r in rounds if r.result == NOT_LEAD)
    n_unknown = sum(1 for r in rounds if r.result == UNKNOWN)
    done = len(rounds)
    if done == 0:
        return LeadBounds(0, 0, 0, 0, None, None)
    return LeadBounds(
        completed_rounds=done,
        n_lead=n_lead,
        n_not_lead=n_not_lead,
        n_unknown=n_unknown,
        lower=n_lead / done,
        upper=(n_lead + n_unknown) / done,
    )
