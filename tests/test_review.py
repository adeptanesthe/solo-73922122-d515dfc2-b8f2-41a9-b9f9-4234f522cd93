"""review 模块单元测试：快照、抽样确定性、行空间可辨识性、批次与上下界。"""
import numpy as np
import pytest

from app import review
from app.bt import build_param_space, contrast_identifiable, contrast_vector, design_matrix


def _snapshot(n_ms=4):
    """n_ms 篇原稿，每稿一条 Alpha(1)|Beta(2) 答卷，编辑 10，参照模型 1。"""
    responses = [
        review.SnapshotResponse(
            match_id=i + 1,
            manuscript_id=f"MS-{i + 1:03d}",
            editor_id=10,
            left_model_id=1,
            right_model_id=2,
            winner="left" if i % 2 == 0 else "right",
        )
        for i in range(n_ms)
    ]
    return review.build_snapshot([1, 2], [10], 1, responses)


def test_snapshot_roundtrip_and_signature():
    snap = _snapshot()
    text = snap.to_json()
    again = review.Snapshot.from_json(text)
    assert again == snap
    assert again.signature() == snap.signature()
    # 答卷内容变化 → 指纹变化
    changed = review.SnapshotResponse(
        match_id=1, manuscript_id="MS-001", editor_id=10,
        left_model_id=1, right_model_id=2, winner="right",
    )
    other = review.build_snapshot([1, 2], [10], 1, [changed] + list(snap.responses[1:]))
    assert other.signature() != snap.signature()


def test_draw_is_deterministic_and_order_independent():
    snap = _snapshot()
    d1 = review.draw_manuscripts(seed=7, round_index=3, manuscript_ids=snap.manuscript_ids)
    d2 = review.draw_manuscripts(seed=7, round_index=3, manuscript_ids=snap.manuscript_ids)
    assert d1 == d2  # 同种子同轮号 → 完全一致
    # 不同轮号 → 不同流（极小概率相同，4 稿抽 4 次几乎不可能）
    d_other = review.draw_manuscripts(seed=7, round_index=4, manuscript_ids=snap.manuscript_ids)
    assert d_other != d1
    # 每轮抽取数量与原稿数相同，且都来自原稿集合
    assert len(d1) == snap.n_manuscripts
    assert set(d1) <= set(snap.manuscript_ids)


def test_contrast_identifiability_basic():
    # 模型 1(参照), 2, 3；编辑 10 → 参数 [s2, s3, b10]
    ps = build_param_space([1, 2, 3], [10], reference_model_id=1)
    # 只有 1|2 的答卷：s3 列全零
    X = design_matrix([(1, 2, 10), (2, 1, 10)], ps)
    assert contrast_identifiable(X, contrast_vector(1, 2, ps))  # 1-2 可辨识
    assert not contrast_identifiable(X, contrast_vector(1, 3, ps))  # 1-3 不可辨识
    assert not contrast_identifiable(X, contrast_vector(2, 3, ps))
    # 补一条涉及模型 3 的行 → 1-3 可辨识
    X2 = design_matrix([(1, 2, 10), (2, 1, 10), (3, 1, 10)], ps)
    assert contrast_identifiable(X2, contrast_vector(1, 3, ps))
    assert contrast_identifiable(X2, contrast_vector(2, 3, ps))


def test_contrast_unidentifiable_when_score_alias_with_bias():
    # 经典混淆：只有一个编辑且每场均为 (1 左, 2 右)，则 s2 与 b10 列完全反向
    ps = build_param_space([1, 2], [10], reference_model_id=1)
    X = design_matrix([(1, 2, 10)] * 5, ps)  # 行 = [-1, +1]，秩 1
    v = contrast_vector(1, 2, ps)  # [0, -1]
    assert not contrast_identifiable(X, v)


def test_compute_round_unknown_when_not_identifiable():
    # 订单对比 1|3，但快照里只有 1|2 的答卷 → 每轮都不可辨识 → unknown
    snap = _snapshot()
    rr = review.compute_round_for_pair(snap, 1, 3, seed=1, round_index=0)
    assert rr.result == review.UNKNOWN
    assert not rr.identifiable
    assert rr.score_diff is None
    # 抽中次数计入：每稿 1 条答卷，4 稿抽 4 次
    assert rr.n_design_rows == 4
    assert len(rr.draws) == 4


def test_compute_round_repeated_draws_count_all_responses_each_time():
    # 2 篇原稿、每稿 3 条答卷；每轮抽 2 次 → 设计行数 = 6
    responses = []
    mid = 0
    for ms in ("MS-1", "MS-2"):
        for k in range(3):
            mid += 1
            responses.append(
                review.SnapshotResponse(mid, ms, 10, 1, 2, "left" if k % 2 else "right")
            )
    snap = review.build_snapshot([1, 2], [10], 1, responses)
    # 固定种子让两篇稿都被抽中（有放回抽样，尝试若干种子）
    found = None
    for seed in range(50):
        rr = review.compute_round_for_pair(snap, 1, 2, seed=seed, round_index=0)
        if len(set(rr.draws)) == 2:
            found = (seed, rr)
            break
    assert found is not None
    _, rr = found
    assert rr.n_design_rows == 6  # 每抽中一次计入该稿全部 3 条，共抽 2 次


def _identifiable_snapshot(n_ms=4):
    """稿件间结构不同（编辑/朝向组合变化），使抽样轮次能张成整个参数空间。

    参数为 [s2, b10, b20]（模型 1 参照）；对比方向 e_s 需要秩 3 才能辨识。
    """
    layout = [
        (10, 1, 2),  # 编辑 10，模型 1 在左
        (20, 1, 2),
        (10, 2, 1),  # 编辑 10，模型 2 在左
        (20, 2, 1),
    ]
    responses = []
    for i in range(n_ms):
        ed, left, right = layout[i % len(layout)]
        responses.append(
            review.SnapshotResponse(i + 1, f"MS-{i + 1:03d}", ed, left, right, "left")
        )
    return review.build_snapshot([1, 2], [10, 20], 1, responses)


def test_compute_round_lead_and_not_lead():
    snap = _identifiable_snapshot()
    # 找到一个可辨识轮次（有放回抽样下部分轮次可辨识）
    identifiable = [
        review.compute_round_for_pair(snap, 1, 2, seed=2, round_index=k)
        for k in range(review.N_ROUNDS)
    ]
    rr = next(r for r in identifiable if r.identifiable)
    # 所有答卷均为 left 胜 → 左栏模型更强；1 在左的稿子上即模型 1 领先
    assert rr.optimizer_success
    assert rr.result == review.LEAD
    assert rr.score_diff > 0
    # 反过来：首个模型指定为 2 → not_lead（同轮抽样完全一致）
    rr2 = review.compute_round_for_pair(snap, 2, 1, seed=2, round_index=rr.round_index)
    assert rr2.identifiable
    assert rr2.result == review.NOT_LEAD
    assert rr2.score_diff < 0


def test_compute_batch_is_deterministic_and_order_independent():
    snap = _identifiable_snapshot(6)
    b0 = review.compute_batch(snap, 1, 2, seed=11, batch_index=0)
    b0_again = review.compute_batch(snap, 1, 2, seed=11, batch_index=0)
    assert not b0.fit_failed
    assert [r.result for r in b0.rounds] == [r.result for r in b0_again.rounds]
    assert [r.draws for r in b0.rounds] == [r.draws for r in b0_again.rounds]
    assert [r.round_index for r in b0.rounds] == list(range(0, 8))


def test_compute_batch_failed_when_optimizer_fails(monkeypatch):
    snap = _identifiable_snapshot()
    n_params = review._param_space(snap).n_params

    class _BadFit:
        success = False
        theta = np.zeros(n_params)
        neg_log_likelihood = 0.0
        message = "boom"

    monkeypatch.setattr(review, "fit_bradley_terry", lambda X, y, l2: _BadFit())
    # 找一个含可辨识轮次的批次
    outcome = review.compute_batch(snap, 1, 2, seed=3, batch_index=0)
    assert outcome.fit_failed
    assert outcome.rounds == []
    assert "拟合失败" in outcome.failure_message


def test_summarize_bounds():
    def mk(result):
        return review.RoundResult(0, 0, 1, 1, result != review.UNKNOWN,
                                  None, None, None, True, result)

    rounds = [mk(review.LEAD)] * 3 + [mk(review.NOT_LEAD)] * 2 + [mk(review.UNKNOWN)] * 3
    bounds = review.summarize(rounds)
    assert bounds.completed_rounds == 8
    assert bounds.n_lead == 3 and bounds.n_not_lead == 2 and bounds.n_unknown == 3
    assert bounds.lower == pytest.approx(3 / 8)  # 未知当作未领先
    assert bounds.upper == pytest.approx(6 / 8)  # 未知当作领先
    assert not bounds.complete

    empty = review.summarize([])
    assert empty.lower is None and empty.upper is None

    full = [mk(review.LEAD)] * review.N_ROUNDS
    assert review.summarize(full).complete
