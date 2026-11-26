"""选稿复核 API。

接口：
- POST   /review/orders                开单（冻结模型/编辑/实收答卷快照）
- GET    /review/orders                复核单列表
- GET    /review/orders/{id}           进度、领先比例上下界、数据是否已变
- POST   /review/orders/{id}/batches   按批提交（每批 8 轮，幂等、可重试）
- GET    /review/orders/{id}/rounds    已完成轮次明细
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models, review, schemas
from .db import get_db

router = APIRouter(prefix="/review", tags=["选稿复核"])


# ---------------------------------------------------------------- 工具

def _get_order(db: Session, order_id: int) -> models.ReviewOrder:
    order = db.get(models.ReviewOrder, order_id)
    if order is None:
        raise HTTPException(404, f"复核单 {order_id} 不存在")
    return order


def _current_completed(db: Session) -> list[models.Match]:
    stmt = (
        select(models.Match)
        .where(models.Match.status == models.COMPLETED)
        .order_by(models.Match.id)
    )
    return list(db.scalars(stmt).all())


def _snapshot_responses(matches: list[models.Match]) -> list[review.SnapshotResponse]:
    return [
        review.SnapshotResponse(
            match_id=m.id,
            manuscript_id=m.manuscript_id,
            editor_id=m.editor_id,
            left_model_id=m.left_model_id,
            right_model_id=m.right_model_id,
            winner=m.winner,
        )
        for m in matches
    ]


def _order_out(db: Session, order: models.ReviewOrder) -> schemas.ReviewOrderOut:
    ma = db.get(models.Model, order.model_a_id)
    mb = db.get(models.Model, order.model_b_id)
    snapshot = review.Snapshot.from_json(order.snapshot_json)
    return schemas.ReviewOrderOut(
        id=order.id,
        model_a_id=order.model_a_id,
        model_b_id=order.model_b_id,
        model_a_name=ma.name if ma else f"#{order.model_a_id}",
        model_b_name=mb.name if mb else f"#{order.model_b_id}",
        seed=order.seed,
        l2=order.l2,
        n_manuscripts=order.n_manuscripts,
        n_responses_snapshot=order.n_responses_snapshot,
        n_editors_snapshot=len(snapshot.editor_ids),
        n_rounds=review.N_ROUNDS,
        batch_size=review.BATCH_SIZE,
        n_batches=review.N_BATCHES,
        snapshot_signature=order.snapshot_signature,
        created_at=order.created_at,
    )


def _round_out(row: models.ReviewRound) -> schemas.ReviewRoundOut:
    return schemas.ReviewRoundOut(
        round_index=row.round_index,
        batch_index=row.batch_index,
        n_design_rows=row.n_design_rows,
        rank=row.rank,
        identifiable=bool(row.identifiable),
        score_a=row.score_a,
        score_b=row.score_b,
        score_diff=row.score_diff,
        optimizer_success=bool(row.optimizer_success),
        result=row.result,
        draws=json.loads(row.draws_json),
    )


def _batches_and_summary(db: Session, order: models.ReviewOrder):
    batch_rows = list(
        db.scalars(
            select(models.ReviewBatch)
            .where(models.ReviewBatch.order_id == order.id)
            .order_by(models.ReviewBatch.batch_index)
        ).all()
    )
    round_rows = list(
        db.scalars(
            select(models.ReviewRound)
            .where(models.ReviewRound.order_id == order.id)
            .order_by(models.ReviewRound.round_index)
        ).all()
    )
    rounds_by_batch: dict[int, list[schemas.ReviewRoundOut]] = {}
    for r in round_rows:
        rounds_by_batch.setdefault(r.batch_index, []).append(_round_out(r))

    done_batches = {b.batch_index for b in batch_rows if b.status == models.BATCH_DONE}
    failed_batches = {
        b.batch_index: b.failure_message for b in batch_rows if b.status == models.BATCH_FAILED
    }
    batches: list[schemas.ReviewBatchOut] = []
    for i in range(review.N_BATCHES):
        if i in done_batches:
            batches.append(
                schemas.ReviewBatchOut(
                    batch_index=i, status=models.BATCH_DONE, rounds=rounds_by_batch.get(i, [])
                )
            )
        elif i in failed_batches:
            batches.append(
                schemas.ReviewBatchOut(
                    batch_index=i,
                    status=models.BATCH_FAILED,
                    failure_message=failed_batches[i],
                    rounds=[],
                )
            )
        else:
            batches.append(schemas.ReviewBatchOut(batch_index=i, status=models.BATCH_PENDING))

    bounds = review.summarize(
        [
            review.RoundResult(
                round_index=r.round_index,
                batch_index=r.batch_index,
                n_design_rows=r.n_design_rows,
                rank=r.rank,
                identifiable=bool(r.identifiable),
                score_a=r.score_a,
                score_b=r.score_b,
                score_diff=r.score_diff,
                optimizer_success=bool(r.optimizer_success),
                result=r.result,
            )
            for r in round_rows
        ]
    )
    summary = schemas.ReviewSummaryOut(
        completed_rounds=bounds.completed_rounds,
        n_lead=bounds.n_lead,
        n_not_lead=bounds.n_not_lead,
        n_unknown=bounds.n_unknown,
        lower_bound=bounds.lower,
        upper_bound=bounds.upper,
        complete=bounds.complete,
    )
    return batches, summary


def _data_changed(db: Session, order: models.ReviewOrder) -> tuple[bool, int, str]:
    """当前实收答卷与开单快照比较（模型/编辑集合沿用快照冻结值）。"""
    snapshot = review.Snapshot.from_json(order.snapshot_json)
    current_matches = _current_completed(db)
    current_snapshot = review.build_snapshot(
        list(snapshot.model_ids),
        list(snapshot.editor_ids),
        snapshot.reference_model_id,
        _snapshot_responses(current_matches),
    )
    current_sig = current_snapshot.signature()
    return current_sig != order.snapshot_signature, len(current_matches), current_sig


# ---------------------------------------------------------------- 开单

@router.post("/orders", response_model=schemas.ReviewOrderOut, status_code=201)
def create_order(body: schemas.ReviewOrderIn, db: Session = Depends(get_db)):
    """开复核单：指定两款模型与随机种子，冻结当时的模型、编辑和实收答卷。"""
    if db.get(models.Model, body.model_a_id) is None:
        raise HTTPException(404, f"模型 {body.model_a_id} 不存在")
    if db.get(models.Model, body.model_b_id) is None:
        raise HTTPException(404, f"模型 {body.model_b_id} 不存在")

    model_ids = sorted(db.scalars(select(models.Model.id)).all())
    editor_ids = sorted(db.scalars(select(models.Editor.id)).all())
    reference = model_ids[0] if model_ids else None

    matches = _current_completed(db)
    n_responses = len(matches)
    if n_responses > review.MAX_RESPONSES:
        raise HTTPException(
            422,
            f"实收答卷 {n_responses} 份，超过上限 {review.MAX_RESPONSES} 份，不能开单",
        )

    snapshot = review.build_snapshot(
        model_ids, editor_ids, reference, _snapshot_responses(matches)
    )
    n_manuscripts = snapshot.n_manuscripts
    if not (review.MIN_MANUSCRIPTS <= n_manuscripts <= review.MAX_MANUSCRIPTS):
        raise HTTPException(
            422,
            f"实收答卷覆盖 {n_manuscripts} 篇原稿，"
            f"开单要求 {review.MIN_MANUSCRIPTS}..{review.MAX_MANUSCRIPTS} 篇",
        )

    order = models.ReviewOrder(
        model_a_id=body.model_a_id,
        model_b_id=body.model_b_id,
        seed=body.seed,
        n_manuscripts=n_manuscripts,
        n_responses_snapshot=n_responses,
        snapshot_json=snapshot.to_json(),
        snapshot_signature=snapshot.signature(),
        l2=review.REVIEW_L2,
    )
    db.add(order)
    db.commit()
    db.refresh(order)
    return _order_out(db, order)


@router.get("/orders", response_model=list[schemas.ReviewOrderOut])
def list_orders(db: Session = Depends(get_db)):
    rows = db.scalars(select(models.ReviewOrder).order_by(models.ReviewOrder.id)).all()
    return [_order_out(db, o) for o in rows]


# ---------------------------------------------------------------- 批次提交

@router.post("/orders/{order_id}/batches", response_model=schemas.ReviewBatchOut)
def submit_batch(
    order_id: int,
    body: schemas.ReviewBatchSubmitIn,
    db: Session = Depends(get_db),
):
    """提交一批（8 轮）。

    - 抽样只由 (订单种子, 轮号) 决定，与批次提交顺序无关；
    - 已完成的批次重复提交原样返回（同批重试只计一次）；
    - 拟合失败的批次整批不计，重试会重新计算。
    """
    order = _get_order(db, order_id)
    batch_index = body.batch_index
    existing = db.scalar(
        select(models.ReviewBatch).where(
            models.ReviewBatch.order_id == order.id,
            models.ReviewBatch.batch_index == batch_index,
        )
    )
    if existing is not None and existing.status == models.BATCH_DONE:
        # 幂等：已完成批次重算结果必然相同，直接返回已存结果
        rounds = list(
            db.scalars(
                select(models.ReviewRound)
                .where(
                    models.ReviewRound.order_id == order.id,
                    models.ReviewRound.batch_index == batch_index,
                )
                .order_by(models.ReviewRound.round_index)
            ).all()
        )
        return schemas.ReviewBatchOut(
            batch_index=batch_index,
            status=models.BATCH_DONE,
            rounds=[_round_out(r) for r in rounds],
        )

    snapshot = review.Snapshot.from_json(order.snapshot_json)
    outcome = review.compute_batch(
        snapshot,
        order.model_a_id,
        order.model_b_id,
        order.seed,
        batch_index,
        order.l2,
    )

    if existing is not None:
        # 上次失败：清掉旧的失败记录后重写
        db.delete(existing)
        db.flush()

    if outcome.fit_failed:
        db.add(
            models.ReviewBatch(
                order_id=order.id,
                batch_index=batch_index,
                status=models.BATCH_FAILED,
                failure_message=outcome.failure_message,
            )
        )
        db.commit()
        return schemas.ReviewBatchOut(
            batch_index=batch_index,
            status=models.BATCH_FAILED,
            failure_message=outcome.failure_message,
            rounds=[],
        )

    for rr in outcome.rounds:
        db.add(
            models.ReviewRound(
                order_id=order.id,
                round_index=rr.round_index,
                batch_index=rr.batch_index,
                n_design_rows=rr.n_design_rows,
                rank=rr.rank,
                identifiable=1 if rr.identifiable else 0,
                score_a=rr.score_a,
                score_b=rr.score_b,
                score_diff=rr.score_diff,
                optimizer_success=1 if rr.optimizer_success else 0,
                result=rr.result,
                draws_json=json.dumps(rr.draws, ensure_ascii=False),
            )
        )
    db.add(
        models.ReviewBatch(
            order_id=order.id,
            batch_index=batch_index,
            status=models.BATCH_DONE,
            failure_message=None,
        )
    )
    db.commit()

    rounds = list(
        db.scalars(
            select(models.ReviewRound)
            .where(
                models.ReviewRound.order_id == order.id,
                models.ReviewRound.batch_index == batch_index,
            )
            .order_by(models.ReviewRound.round_index)
        ).all()
    )
    return schemas.ReviewBatchOut(
        batch_index=batch_index,
        status=models.BATCH_DONE,
        rounds=[_round_out(r) for r in rounds],
    )


# ---------------------------------------------------------------- 查询

@router.get("/orders/{order_id}", response_model=schemas.ReviewStatusOut)
def get_order(order_id: int, db: Session = Depends(get_db)):
    """复核进度：已完成轮数、领先比例上下界；实收答卷变化时给出提示。"""
    order = _get_order(db, order_id)
    batches, summary = _batches_and_summary(db, order)
    changed, current_n, current_sig = _data_changed(db, order)
    if changed:
        note = (
            f"数据已变：当前实收答卷 {current_n} 份，与开单时 "
            f"{order.n_responses_snapshot} 份不同；本单仍按开单快照计算，"
            "新收答卷请另开新单。"
        )
    else:
        note = "实收答卷与开单时一致。"
    return schemas.ReviewStatusOut(
        order=_order_out(db, order),
        batches=batches,
        summary=summary,
        data_changed=changed,
        current_n_responses=current_n,
        current_signature=current_sig,
        note=note,
    )


@router.get("/orders/{order_id}/rounds", response_model=list[schemas.ReviewRoundOut])
def list_rounds(order_id: int, db: Session = Depends(get_db)):
    """已完成轮次的明细（含每轮抽中的稿件与拟合分数）。"""
    order = _get_order(db, order_id)
    rows = db.scalars(
        select(models.ReviewRound)
        .where(models.ReviewRound.order_id == order.id)
        .order_by(models.ReviewRound.round_index)
    ).all()
    return [_round_out(r) for r in rows]
