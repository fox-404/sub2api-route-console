#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 /usage 真实调用记录聚合"你实际付的单价"，用于比价。

口径：actual_unit = sum(actual_cost) / sum(all_tokens) × 1000   # 美元 / 1K token
这是你真金白银付的钱（已含分组倍率、长上下文分段、缓存价差异），
不是"官方价 × 倍率"的理论值——后者在 cache 占比高、长上下文时会严重失真。

数据源：_usage_all.json（由 channel_check.usage_check 或 model_cost_check.fetch_usage 抓取）
"""
import collections
import json
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)
import paths

USAGE = paths.cfg_path("_usage_all.json")
PLAZA = paths.cfg_path("_plaza_full.json")
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_creation_tokens", "cache_read_tokens")


def load(days=None):
    """读 _usage_all.json；days 过滤按 created_at（可选）。"""
    try:
        with open(USAGE, encoding="utf-8") as f:
            items = json.load(f)
    except (OSError, ValueError):
        return []
    if days:
        from datetime import datetime, timedelta
        cutoff = (datetime.now() - timedelta(days=days)).isoformat()
        items = [i for i in items if str(i.get("created_at") or "") >= cutoff[:10]]
    return items


def aggregate(items):
    """按模型聚合真实单价。"""
    agg = collections.defaultdict(lambda: {
        "calls": 0, "tok": 0.0, "actual": 0.0, "listed": 0.0,
        "in": 0.0, "out": 0.0, "cache_read": 0.0, "rates": set(),
    })
    for it in items:
        a = agg[it.get("model")]
        a["calls"] += 1
        tok = sum(float(it.get(k) or 0) for k in TOKEN_FIELDS)
        a["tok"] += tok
        a["actual"] += float(it.get("actual_cost") or 0)
        a["listed"] += float(it.get("total_cost") or 0)
        a["in"] += float(it.get("input_tokens") or 0)
        a["out"] += float(it.get("output_tokens") or 0)
        a["cache_read"] += float(it.get("cache_read_tokens") or 0)
        if it.get("rate_multiplier") is not None:
            a["rates"].add(float(it["rate_multiplier"]))
    rows = []
    for model, a in agg.items():
        if a["tok"] <= 0:
            continue
        rows.append({
            "model": model,
            "calls": a["calls"],
            "tokens": a["tok"],
            "actual_per_k": a["actual"] / a["tok"] * 1000,
            "listed_per_k": a["listed"] / a["tok"] * 1000,
            "actual_total": a["actual"],
            "listed_total": a["listed"],
            "cache_ratio": a["cache_read"] / a["tok"] * 100,
            "rates": sorted(a["rates"]),
        })
    rows.sort(key=lambda r: r["actual_per_k"])
    return rows


def token_struct(items, model, exclude_promo=True, promo_below=0.011):
    """某模型的典型 token 结构 [input, output, cache_read]；可选排除促销倍率。"""
    s = [0.0, 0.0, 0.0]
    for it in items:
        if it.get('model') != model:
            continue
        r = it.get('rate_multiplier')
        if exclude_promo and r is not None and float(r) < promo_below:
            continue
        s[0] += float(it.get('input_tokens') or 0)
        s[1] += float(it.get('output_tokens') or 0)
        s[2] += float(it.get('cache_read_tokens') or 0)
    return s


def price_at(model, group):
    """从 _plaza_full.json 取 (模型, 分组) 的当前单价。"""
    try:
        with open(PLAZA, encoding="utf-8") as f:
            rows = json.load(f)
    except (OSError, ValueError):
        return None
    return next((r for r in rows if r.get('model') == model and r.get('group') == group), None)


def cost_at(model, group, rate, items=None):
    """按指定分组+倍率+典型token结构，算模型现在的价（美元/1K）。
    排除历史促销倍率，用当前广场价；这是"现在的计价模式"口径。"""
    items = items if items is not None else load()
    s = token_struct(items, model)
    tot = sum(s)
    if tot <= 0:
        return None
    p = price_at(model, group)
    if not p or p.get('in') is None:
        return None
    per_k = (s[0] * p['in'] + s[1] * (p['out'] or 0)
             + s[2] * (p.get('cache_read') or 0)) * float(rate) / tot * 1000
    return {"per_k": per_k, "cache_ratio": s[2] / tot * 100, "price": p}


def compare(rows):
    """GPT 与 DeepSeek 的实际单价对比。"""
    gpt = [r for r in rows if r["model"].startswith(("gpt", "codex"))]
    ds = [r for r in rows if "deepseek" in r["model"]]
    out = {}
    if gpt:
        out["gpt_min"] = min(r["actual_per_k"] for r in gpt)
        out["gpt_max"] = max(r["actual_per_k"] for r in gpt)
    if ds:
        out["ds_min"] = min(r["actual_per_k"] for r in ds)
        out["ds_max"] = max(r["actual_per_k"] for r in ds)
    if gpt and ds:
        out["ratio"] = out["gpt_min"] / out["ds_min"] if out["ds_min"] else None
    return out


if __name__ == "__main__":
    rows = aggregate(load())
    print("{:<30} {:>6} {:>10} {:>13} {:>9} {}".format(
        "模型", "次数", "token(M)", "实际$/1K", "cache%", "倍率"))
    for r in rows:
        print("{:<30} {:>6} {:>10.1f} {:>13.7f} {:>8.0f}% {}".format(
            r["model"][:30], r["calls"], r["tokens"] / 1e6,
            r["actual_per_k"], r["cache_ratio"],
            ",".join("×{}".format(x) for x in r["rates"])))
    c = compare(rows)
    if c:
        print("\nGPT 最便宜 ${:.7f}/1K vs DS 最便宜 ${:.7f}/1K = {:.2f}x".format(
            c.get("gpt_min", 0), c.get("ds_min", 0), c.get("ratio", 0)))
