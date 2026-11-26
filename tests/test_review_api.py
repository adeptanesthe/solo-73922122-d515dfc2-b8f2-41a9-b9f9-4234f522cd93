"""复核 API 端到端测试：开单 → 分批提交 → 进度/上下界 → 数据变化提示 → 重跑。"""
import numpy as np

from app import review


def _seed_review_data(client, n_manuscripts=6, editors=("Eva", "Frank")):
    """登记 2 个模型、2 位编辑；稿件之间用不同编辑/朝向组合，

    使有放回抽样得到的轮次能张成参数空间（score 与编辑偏置可分离）。
    """
    models = {
        n: client.post("/models", json={"name": n}).json()["id"] for n in ("Alpha", "Beta")
    }
    editor_ids = {n: client.post("/editors", json={"name": n}).json()["id"] for n in editors}
    ms_list = [f"MS-{i + 1:03d}" for i in range(n_manuscripts)]
    layout = [
        (editors[0], "Alpha", "Beta"),
        (editors[1], "Alpha", "Beta"),
        (editors[0], "Beta", "Alpha"),
        (editors[1], "Beta", "Alpha"),
    ]
    for i, ms in enumerate(ms_list):
        ed_name, left_name, right_name = layout[i % len(layout)]
        client.post(
            "/responses",
            json={
                "manuscript_id": ms,
                "editor_id": editor_ids[ed_name],
                "left_model_id": models[left_name],
                "right_model_id": models[right_name],
                "winner": "left",
            },
        )
    return models, editor_ids, ms_list


def _create_order(client, models, seed=42):
    r = client.post(
        "/review/orders",
        json={"model_a_id": models["Alpha"], "model_b_id": models["Beta"], "seed": seed},
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_create_order_validates_limits_and_models(client):
    models, _, ms_list = _seed_review_data(client, n_manuscripts=2)

    # 模型不存在
    r = client.post("/review/orders", json={"model_a_id": 999, "model_b_id": models["Beta"], "seed": 1})
    assert r.status_code == 404
    # 两款模型相同 → 422
    r = client.post(
        "/review/orders",
        json={"model_a_id": models["Alpha"], "model_b_id": models["Alpha"], "seed": 1},
    )
    assert r.status_code == 422

    order = _create_order(client, models)
    assert order["n_manuscripts"] == 2
    assert order["n_responses_snapshot"] == 2
    assert order["n_rounds"] == 64 and order["batch_size"] == 8 and order["n_batches"] == 8
    assert order["l2"] == review.REVIEW_L2


def test_manuscript_count_out_of_range(client):
    # 只有 1 篇原稿 → 不满足下限 2
    models = {n: client.post("/models", json={"name": n}).json()["id"] for n in ("Alpha", "Beta")}
    ed = client.post("/editors", json={"name": "Eva"}).json()["id"]
    client.post(
        "/responses",
        json={"manuscript_id": "MS-1", "editor_id": ed,
              "left_model_id": models["Alpha"], "right_model_id": models["Beta"], "winner": "left"},
    )
    r = client.post(
        "/review/orders",
        json={"model_a_id": models["Alpha"], "model_b_id": models["Beta"], "seed": 1},
    )
    assert r.status_code == 422
    assert "原稿" in r.json()["detail"]


def test_too_many_manuscripts_rejected(client):
    # 13 篇原稿 → 超过上限 12
    models = {n: client.post("/models", json={"name": n}).json()["id"] for n in ("Alpha", "Beta")}
    ed = client.post("/editors", json={"name": "Eva"}).json()["id"]
    for i in range(13):
        client.post(
            "/responses",
            json={"manuscript_id": f"MS-{i+1:02d}", "editor_id": ed,
                  "left_model_id": models["Alpha"], "right_model_id": models["Beta"], "winner": "left"},
        )
    r = client.post(
        "/review/orders",
        json={"model_a_id": models["Alpha"], "model_b_id": models["Beta"], "seed": 1},
    )
    assert r.status_code == 422
    assert "原稿" in r.json()["detail"]


def test_too_many_responses_rejected(client):
    models, editor_ids, _ = _seed_review_data(client, n_manuscripts=2)
    ed = next(iter(editor_ids.values()))
    # 再灌到超过 300 份（同稿多条答卷是允许的）
    for i in range(300):
        r = client.post(
            "/responses",
            json={"manuscript_id": "MS-001", "editor_id": ed,
                  "left_model_id": models["Alpha"], "right_model_id": models["Beta"],
                  "winner": "left" if i % 2 else "right"},
        )
        assert r.status_code == 201
    r = client.post(
        "/review/orders",
        json={"model_a_id": models["Alpha"], "model_b_id": models["Beta"], "seed": 1},
    )
    assert r.status_code == 422
    assert "300" in r.json()["detail"]


def test_full_batch_workflow_and_bounds(client):
    models, _, _ = _seed_review_data(client)
    order = _create_order(client, models, seed=123)
    oid = order["id"]

    # 初始状态
    status = client.get(f"/review/orders/{oid}").json()
    assert status["summary"]["completed_rounds"] == 0
    assert status["summary"]["lower_bound"] is None
    assert len(status["batches"]) == 8
    assert all(b["status"] == "pending" for b in status["batches"])
    assert status["data_changed"] is False

    # 逐批提交（故意乱序：3, 0, 7, 1, 2, 4, 5, 6）
    order_of_submit = [3, 0, 7, 1, 2, 4, 5, 6]
    for bi in order_of_submit:
        r = client.post(f"/review/orders/{oid}/batches", json={"batch_index": bi})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "done"
        assert len(body["rounds"]) == 8
        assert all(rr["round_index"] // 8 == bi for rr in body["rounds"])

    status = client.get(f"/review/orders/{oid}").json()
    summary = status["summary"]
    assert summary["complete"] is True
    assert summary["completed_rounds"] == 64
    assert summary["n_lead"] + summary["n_not_lead"] + summary["n_unknown"] == 64
    assert 0.0 <= summary["lower_bound"] <= summary["upper_bound"] <= 1.0
    # 下界 = lead/64（未知当未领先），上界 = (lead+unknown)/64（未知当领先）
    assert abs(summary["lower_bound"] - summary["n_lead"] / 64) < 1e-12
    assert abs(summary["upper_bound"] - (summary["n_lead"] + summary["n_unknown"]) / 64) < 1e-12
    assert all(b["status"] == "done" for b in status["batches"])

    rounds = client.get(f"/review/orders/{oid}/rounds").json()
    assert [r["round_index"] for r in rounds] == list(range(64))


def test_sampling_is_order_independent_and_idempotent(client):
    models, _, _ = _seed_review_data(client)
    o1 = _create_order(client, models, seed=77)["id"]
    o2 = _create_order(client, models, seed=77)["id"]

    # 订单 1 按 0..7 顺序提交，订单 2 逆序提交
    for bi in range(8):
        assert client.post(f"/review/orders/{o1}/batches", json={"batch_index": bi}).status_code == 200
    for bi in range(7, -1, -1):
        assert client.post(f"/review/orders/{o2}/batches", json={"batch_index": bi}).status_code == 200

    r1 = client.get(f"/review/orders/{o1}/rounds").json()
    r2 = client.get(f"/review/orders/{o2}/rounds").json()
    assert [(r["draws"], r["result"], r["score_diff"]) for r in r1] == \
           [(r["draws"], r["result"], r["score_diff"]) for r in r2]

    # 同批重试只计一次：重复提交返回相同内容，轮次不增加
    again = client.post(f"/review/orders/{o1}/batches", json={"batch_index": 0}).json()
    assert again["status"] == "done" and len(again["rounds"]) == 8
    assert len(client.get(f"/review/orders/{o1}/rounds").json()) == 64


def test_failed_batch_is_excluded_and_rerunnable(client, monkeypatch):
    models, _, _ = _seed_review_data(client)
    oid = _create_order(client, models, seed=5)["id"]

    from app import review as review_mod
    real_fit = review_mod.fit_bradley_terry
    # 该单布局：2 个模型（1 个参照）+ 2 位编辑 → 1 个分数参数 + 2 个偏置 = 3
    n_params = 3

    class _BadFit:
        success = False
        theta = np.zeros(n_params)
        neg_log_likelihood = 0.0
        message = "boom"

    calls = {"n": 0}

    def flaky(X, y, l2):
        calls["n"] += 1
        if calls["n"] <= 2:
            return _BadFit()
        return real_fit(X, y, l2)

    monkeypatch.setattr(review_mod, "fit_bradley_terry", flaky)

    # 第一次提交批次 0：拟合失败 → 整批不计
    r = client.post(f"/review/orders/{oid}/batches", json={"batch_index": 0})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "failed" and body["rounds"] == []
    status = client.get(f"/review/orders/{oid}").json()
    assert status["batches"][0]["status"] == "failed"
    assert status["summary"]["completed_rounds"] == 0

    # 重跑：恢复真实拟合后成功，8 轮全部计入
    monkeypatch.setattr(review_mod, "fit_bradley_terry", real_fit)
    r = client.post(f"/review/orders/{oid}/batches", json={"batch_index": 0})
    assert r.json()["status"] == "done"
    assert len(r.json()["rounds"]) == 8
    status = client.get(f"/review/orders/{oid}").json()
    assert status["batches"][0]["status"] == "done"
    assert status["summary"]["completed_rounds"] == 8


def test_data_changed_flag_after_new_responses(client):
    models, editor_ids, _ = _seed_review_data(client)
    oid = _create_order(client, models, seed=9)["id"]
    ed = next(iter(editor_ids.values()))

    # 开单后新收答卷：不影响已开单的快照，但查询要提示数据已变
    r = client.post(
        "/responses",
        json={"manuscript_id": "MS-001", "editor_id": ed,
              "left_model_id": models["Alpha"], "right_model_id": models["Beta"], "winner": "left"},
    )
    assert r.status_code == 201
    status = client.get(f"/review/orders/{oid}").json()
    assert status["data_changed"] is True
    assert "数据已变" in status["note"]
    assert status["current_n_responses"] == status["order"]["n_responses_snapshot"] + 1

    # 新单纳入新收答卷，且不提示数据已变
    new_order = _create_order(client, models, seed=9)
    status2 = client.get(f"/review/orders/{new_order['id']}").json()
    assert status2["data_changed"] is False
    assert status2["order"]["n_responses_snapshot"] == status["current_n_responses"]


def test_unknown_rounds_when_contrast_not_identifiable(client):
    # 只有一个编辑、且每场都是 Alpha 左 Beta 右：score 与编辑偏置混淆 → 分差不可辨识
    models = {n: client.post("/models", json={"name": n}).json()["id"] for n in ("Alpha", "Beta")}
    ed = client.post("/editors", json={"name": "Solo"}).json()["id"]
    for i in range(3):
        for _ in range(2):
            client.post(
                "/responses",
                json={"manuscript_id": f"MS-{i + 1}", "editor_id": ed,
                      "left_model_id": models["Alpha"], "right_model_id": models["Beta"],
                      "winner": "left"},
            )
    oid = _create_order(client, models, seed=3)["id"]
    r = client.post(f"/review/orders/{oid}/batches", json={"batch_index": 0}).json()
    assert r["status"] == "done"
    assert all(rr["result"] == "unknown" for rr in r["rounds"])
    status = client.get(f"/review/orders/{oid}").json()
    s = status["summary"]
    assert s["n_unknown"] == 8 and s["n_lead"] == 0
    assert s["lower_bound"] == 0.0 and s["upper_bound"] == 1.0


def test_unknown_order_404_and_bad_batch_index(client):
    r = client.get("/review/orders/999")
    assert r.status_code == 404
    models, _, _ = _seed_review_data(client)
    oid = _create_order(client, models)["id"]
    assert client.post(f"/review/orders/{oid}/batches", json={"batch_index": 8}).status_code == 422
    assert client.post(f"/review/orders/{oid}/batches", json={"batch_index": -1}).status_code == 422
