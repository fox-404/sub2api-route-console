#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线验证三路信号路由：只喂假数据给 decide()，不改 models.json、不发请求。

优先级：实测失败 > 监控成功率 > 费率表成本（单价×倍率）。
"""
import copy
import json
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import route_router as rr

cfg = json.load(open(os.path.join(BASE, "route_config.json"), encoding="utf-8"))
K_LOW = cfg["platforms"]["openai"][0]["key"]
K_MID = cfg["platforms"]["openai"][2]["key"]
K_LOCK = cfg["locked_keys"][0]
G_LOW = cfg["platforms"]["openai"][0]["group"]
G_LOW2 = cfg["platforms"]["openai"][1]["group"]
G_MID = cfg["platforms"]["openai"][2]["group"]


def model(mid, key):
    return {"id": mid, "name": mid + "（o/低价 0.045x）", "apiKey": key,
            "url": "https://lottery.example.com/v1"}


def mkdata(mon_rows, fee_groups=None):
    """fee_groups: [(组名, rate, 单价dict)]，模拟接口 /keys 拉来的 groups[].fee。"""
    groups = [
        {"id": str(i), "name": g, "platform": "openai", "rate": rate,
         "fee": dict({"rate": rate}, **prices)}
        for i, (g, rate, prices) in enumerate(fee_groups or [])
    ]
    return {"sites": {"lottery": {
        "rate_matrix": [
            {"platform": "openai", "group_name": g, "model": m, "success": s}
            for (g, m, s) in mon_rows
        ],
        "groups": groups,
    }}}


# 模拟接口 /keys 拉来的分组定价：键名是接口原始字段，图片单价应被剔除
FEE_GROUPS = [
    (G_LOW, 0.045, {}),
    (G_LOW2, 0.045, {}),
    (G_MID, 0.12, {"image_price_1k": 0.2}),
]

cases = [
    ("[监控] 成功率极低 → 升档，空缺实测不影响",
     mkdata([(G_LOW, "m1", 0.2), (G_MID, "m1", 0.95)]), [model("m1", K_LOW)], {}, 1),
    ("[监控] 恢复到 0.95 → 切回地板档",
     mkdata([(G_MID, "m1", 0.95), (G_LOW, "m1", 0.7)]), [model("m1", K_MID)], {}, 1),
    ("[实测>监控] 当前档监控45%但实测失败 → 强制升档",
     mkdata([(G_LOW, "m1", 0.45), (G_MID, "m1", 0.92)]), [model("m1", K_LOW)],
     {(rr.norm(G_LOW), "m1"): "HTTP 502"}, 1),
    ("[实测>监控] 当前档监控99%但实测失败 → 仍然升档",
     mkdata([(G_LOW, "m1", 0.99), (G_MID, "m1", 0.92)]), [model("m1", K_LOW)],
     {(rr.norm(G_LOW), "m1"): "404 model not found"}, 1),
    ("[实测否决候选] 候选档实测失败 → 排除，不切",
     mkdata([(G_LOW, "m1", 0.2), (G_MID, "m1", 0.95)]), [model("m1", K_LOW)],
     {(rr.norm(G_MID), "m1"): "HTTP 502"}, 0),
    ("[实测否决地板] 当前恢复但地板档实测失败 → 不切回",
     mkdata([(G_MID, "m1", 0.95), (G_LOW, "m1", 0.7)]), [model("m1", K_MID)],
     {(rr.norm(G_LOW), "m1"): "404"}, 0),
    ("[费率表成本] 同价两地板档均有单价 → 选综合成本更低者",
     mkdata([(G_MID, "m1", 0.95),
             (G_LOW, "m1", 0.95), (G_LOW2, "m1", 0.95)]),
     [model("m1", K_MID)],
     {}, 1),
    ("[锁定] 实测失败也不动锁定 key",
     mkdata([(G_LOW, "m1", 0.2), (G_MID, "m1", 0.95)]), [model("m1", K_LOCK)],
     {(rr.norm(G_LOW), "m1"): "502"}, 0),
    ("[图片剔除] 图片单价不影响成本因子",
     mkdata([(G_LOW, "m1", 0.2), (G_MID, "m1", 0.95)]), [model("m1", K_LOW)], {}, 1),
]

# 单独断言：图片、视频单价都剔除，因子=1；其他（搜索/音频）保留
assert rr.fee_factor({"prices": {"图片1k": 0.2, "图片4k": 2.5}}) == 1.0
assert rr.fee_factor({"prices": {"视频480p": 0.04, "视频720p": 0.06}}) == 1.0
assert rr.fee_factor({"prices": {"图片1k": 1, "视频720p": 0.04}}) == 1.0
assert rr.fee_factor({"prices": {"搜索每1k": 0.03, "音频STT每小时": 0.2}}) == 0.2
print("PASS 图片/视频单价剔除 / 其他计费项保留")

# 单独断言：load_fee_table 从 data 的接口数据(groups[].fee)读费率，而非静态 md
_probe = rr.load_fee_table(mkdata([], FEE_GROUPS))
assert abs(_probe[rr.norm(G_MID)]["rate"] - 0.12) < 1e-9
assert _probe[rr.norm(G_MID)]["prices"].get("图片1k") == 0.2, _probe[rr.norm(G_MID)]
assert rr.fee_factor(_probe[rr.norm(G_MID)]) == 1.0  # 图片剔除后因子=1
print("PASS 费率表从接口 /keys 的 groups[].fee 动态读取")

fails = 0
for name, data, models, failures, expect in cases:
    # data 里补上接口 /keys 的分组定价，费率表从 data 动态读取（不再读 md）
    data["sites"]["lottery"]["groups"] = mkdata([], FEE_GROUPS)["sites"]["lottery"]["groups"]
    idx = rr.build_success_index(data)
    fee_table = rr.load_fee_table(data)
    plans = rr.decide(copy.deepcopy(models), data, cfg, idx, fee_table, failures)
    ok = len(plans) == expect
    print("{} {} | expect={} got={}".format("PASS" if ok else "FAIL", name, expect, len(plans)))
    for p in plans:
        print("     {} → {}: {}".format(p["id"], p["to_label"], p["reason"]))
    if not ok:
        fails += 1
print("\n结果：{} 通过 / {} 失败".format(len(cases) - fails, fails))
sys.exit(1 if fails else 0)
