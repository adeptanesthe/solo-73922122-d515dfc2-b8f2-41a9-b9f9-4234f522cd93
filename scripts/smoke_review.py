#!/usr/bin/env python3
"""复核 API 冒烟脚本：开单 → 分批提交（含乱序/重试）→ 重启续跑 → 数据变化 → 新单。

用法：python3 -I scripts/smoke_review.py [base_url]
"""
from __future__ import annotations

import json
import sys

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8011"
c = httpx.Client(base_url=BASE, timeout=30.0)


def step(title: str) -> None:
    print(f"\n=== {title} ===")


def call(method: str, path: str, **kw) -> dict:
    r = c.request(method, path, **kw)
    print(f"{method} {path} -> {r.status_code}")
    if r.status_code >= 400:
        print(r.text[:500])
    r.raise_for_status()
    return r.json()


step("0. 重置")
call("POST", "/admin/reset")

step("1. 登记模型与编辑")
alpha = call("POST", "/models", json={"name": "Alpha"})["id"]
beta = call("POST", "/models", json={"name": "Beta"})["id"]
eva = call("POST", "/editors", json={"name": "Eva"})["id"]
frank = call("POST", "/editors", json={"name": "Frank"})["id"]

step("2. 登记 6 篇原稿、每稿 1 条实收答卷（结构各异，保证可辨识）")
layout = [
    (eva, alpha, beta), (frank, alpha, beta),
    (eva, beta, alpha), (frank, beta, alpha),
    (eva, alpha, beta), (frank, alpha, beta),
]
for i, (ed, left, right) in enumerate(layout):
    call("POST", "/responses", json={
        "manuscript_id": f"MS-{i+1:03d}", "editor_id": ed,
        "left_model_id": left, "right_model_id": right,
        "winner": "left" if i % 2 == 0 else "right",
    })

step("3. 开复核单（Alpha vs Beta, seed=2026）")
order = call("POST", "/review/orders", json={
    "model_a_id": alpha, "model_b_id": beta, "seed": 2026,
})
oid = order["id"]
print(json.dumps(order, ensure_ascii=False, indent=2))
assert order["n_manuscripts"] == 6 and order["n_responses_snapshot"] == 6

step("4. 先提交 3 批（乱序 2,0,4），并对批次 0 重试一次")
for bi in (2, 0, 4):
    body = call("POST", f"/review/orders/{oid}/batches", json={"batch_index": bi})
    assert body["status"] == "done" and len(body["rounds"]) == 8
retry = call("POST", f"/review/orders/{oid}/batches", json={"batch_index": 0})
assert len(retry["rounds"]) == 8
st = call("GET", f"/review/orders/{oid}")
assert st["summary"]["completed_rounds"] == 24
assert st["data_changed"] is False
print("已完成轮数:", st["summary"]["completed_rounds"],
      "| lead:", st["summary"]["n_lead"],
      "not_lead:", st["summary"]["n_not_lead"],
      "unknown:", st["summary"]["n_unknown"])

step("5. 校验：越界批次 422、未知订单 404")
bad = c.post(f"/review/orders/{oid}/batches", json={"batch_index": 8})
print("batch_index=8 ->", bad.status_code)
assert bad.status_code == 422
missing = c.get("/review/orders/999")
print("未知订单 ->", missing.status_code)
assert missing.status_code == 404

step("6. 请手动重启服务后继续（本脚本退出，由驱动方重启后运行 smoke_review_resume.py）")
print(f"ORDER_ID={oid}")
