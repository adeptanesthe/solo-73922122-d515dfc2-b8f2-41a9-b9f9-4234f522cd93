#!/usr/bin/env python3
"""复核冒烟（重启后续跑部分）：由 smoke_review.py 之后、服务重启之后运行。

用法：python3 -I scripts/smoke_review_resume.py [base_url] [order_id]
"""
from __future__ import annotations

import json
import sys

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8011"
OID = int(sys.argv[2]) if len(sys.argv) > 2 else 1
c = httpx.Client(base_url=BASE, timeout=30.0)


def step(title: str) -> None:
    print(f"\n=== {title} ===")


def call(method: str, path: str, **kw) -> dict:
    r = c.request(method, path, **kw)
    print(f"{method} {path} -> {r.status_code}")
    r.raise_for_status()
    return r.json()


step("R1. 重启后查询：前 3 批（24 轮）仍在，续跑其余批次")
st = call("GET", f"/review/orders/{OID}")
assert st["summary"]["completed_rounds"] == 24, st["summary"]
print("重启后已完成轮数:", st["summary"]["completed_rounds"])
done = {b["batch_index"] for b in st["batches"] if b["status"] == "done"}
assert done == {0, 2, 4}, done

for bi in range(8):
    if bi in done:
        continue
    body = call("POST", f"/review/orders/{OID}/batches", json={"batch_index": bi})
    assert body["status"] == "done" and len(body["rounds"]) == 8

step("R2. 凑齐 64 轮：领先比例上下界")
st = call("GET", f"/review/orders/{OID}")
s = st["summary"]
assert s["complete"] and s["completed_rounds"] == 64
assert s["n_lead"] + s["n_not_lead"] + s["n_unknown"] == 64
assert abs(s["lower_bound"] - s["n_lead"] / 64) < 1e-12
assert abs(s["upper_bound"] - (s["n_lead"] + s["n_unknown"]) / 64) < 1e-12
print(json.dumps(s, ensure_ascii=False, indent=2))

step("R3. 补收一份新答卷：旧单提示数据已变，但结果不变")
order = st["order"]
before_sig = order["snapshot_signature"]
before_rounds = call("GET", f"/review/orders/{OID}/rounds")
call("POST", "/responses", json={
    "manuscript_id": "MS-001", "editor_id": 1,
    "left_model_id": order["model_a_id"], "right_model_id": order["model_b_id"],
    "winner": "left",
})
st2 = call("GET", f"/review/orders/{OID}")
assert st2["data_changed"] is True
assert st2["current_n_responses"] == order["n_responses_snapshot"] + 1
print(st2["note"])
after_rounds = call("GET", f"/review/orders/{OID}/rounds")
assert after_rounds == before_rounds, "旧单结果必须保持冻结"

step("R4. 新单纳入新收答卷，且不提示数据已变")
new_order = call("POST", "/review/orders", json={
    "model_a_id": order["model_a_id"], "model_b_id": order["model_b_id"], "seed": 2026,
})
assert new_order["n_responses_snapshot"] == st2["current_n_responses"]
nst = call("GET", f"/review/orders/{new_order['id']}")
assert nst["data_changed"] is False
assert nst["order"]["snapshot_signature"] != before_sig
print("新单快照答卷数:", nst["order"]["n_responses_snapshot"])

step("R5. 轮次明细抽样检查")
r0 = after_rounds[0]
print(json.dumps(r0, ensure_ascii=False, indent=2)[:600])
assert len(r0["draws"]) == 6  # 抽取数 = 原稿数
print("\n冒烟全部通过。")
