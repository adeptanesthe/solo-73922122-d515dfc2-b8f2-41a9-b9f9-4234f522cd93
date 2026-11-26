"""ORM 模型。"""
from __future__ import annotations

from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, String, Text, func

from .db import Base

# 场次状态
PENDING = "pending"  # 已发出、待交回
COMPLETED = "completed"  # 答卷已收（实收）
WITHDRAWN = "withdrawn"  # 已撤回（其答卷一律无效）

# 场次来源
ORIGIN_MANUAL = "manual"  # 人工登记/发出
ORIGIN_PLAN = "plan"  # 排程器补发

# 复核轮次结论
REVIEW_LEAD = "lead"  # 首个模型可辨识地领先
REVIEW_NOT_LEAD = "not_lead"  # 可辨识但未领先
REVIEW_UNKNOWN = "unknown"  # 分差在该轮设计下不可辨识

# 复核批次状态
BATCH_PENDING = "pending"  # 尚未提交
BATCH_DONE = "done"  # 已完成（8 轮全部计入）
BATCH_FAILED = "failed"  # 拟合失败，整批不计、可重跑


class Model(Base):
    __tablename__ = "models"

    id = Column(Integer, primary_key=True)
    name = Column(String(100), unique=True, nullable=False)


class Editor(Base):
    __tablename__ = "editors"

    id = Column(Integer, primary_key=True)
    name = Column(String(100), unique=True, nullable=False)


class Match(Base):
    """一场盲评：一篇原稿、一位编辑、左右两个模型；交回后记录胜方。"""

    __tablename__ = "matches"

    id = Column(Integer, primary_key=True)
    manuscript_id = Column(String(100), index=True, nullable=False)
    editor_id = Column(Integer, ForeignKey("editors.id"), nullable=False)
    left_model_id = Column(Integer, ForeignKey("models.id"), nullable=False)
    right_model_id = Column(Integer, ForeignKey("models.id"), nullable=False)
    status = Column(String(16), nullable=False, default=PENDING)
    winner = Column(String(8), nullable=True)  # "left" | "right" | None
    origin = Column(String(8), nullable=False, default=ORIGIN_MANUAL)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ReviewOrder(Base):
    """复核单：指定两款模型与随机种子，冻结开单时的数据快照。"""

    __tablename__ = "review_orders"

    id = Column(Integer, primary_key=True)
    model_a_id = Column(Integer, ForeignKey("models.id"), nullable=False)
    model_b_id = Column(Integer, ForeignKey("models.id"), nullable=False)
    seed = Column(Integer, nullable=False)
    n_manuscripts = Column(Integer, nullable=False)  # 快照内原稿数（2..12）
    n_responses_snapshot = Column(Integer, nullable=False)  # 开单时实收答卷数（<=300）
    snapshot_json = Column(Text, nullable=False)  # 冻结的模型/编辑/答卷快照
    snapshot_signature = Column(String(32), nullable=False)  # 快照指纹
    l2 = Column(Float, nullable=False, default=0.1)
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class ReviewRound(Base):
    """复核单的一轮结果（按批次写入；拟合失败的批次不产生任何行）。"""

    __tablename__ = "review_rounds"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("review_orders.id"), index=True, nullable=False)
    round_index = Column(Integer, nullable=False)  # 0..63
    batch_index = Column(Integer, nullable=False)  # 0..7
    n_design_rows = Column(Integer, nullable=False)
    rank = Column(Integer, nullable=False)
    identifiable = Column(Integer, nullable=False)  # SQLite 无布尔：0/1
    score_a = Column(Float, nullable=True)
    score_b = Column(Float, nullable=True)
    score_diff = Column(Float, nullable=True)
    optimizer_success = Column(Integer, nullable=False)
    result = Column(String(16), nullable=False)  # lead | not_lead | unknown
    draws_json = Column(Text, nullable=False)  # 该轮抽中的原稿号（JSON 数组）


class ReviewBatch(Base):
    """复核批次状态：done=8 轮已计入；failed=拟合失败整批不计、可重跑。"""

    __tablename__ = "review_batches"

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey("review_orders.id"), index=True, nullable=False)
    batch_index = Column(Integer, nullable=False)  # 0..7
    status = Column(String(16), nullable=False)  # done | failed
    failure_message = Column(String(500), nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
