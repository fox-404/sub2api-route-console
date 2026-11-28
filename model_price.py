#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从两站「模型广场」抓官方 token 单价，按用户自己配置的分组倍率折算每千 token 单价。

数据源：GET /api/v1/model-plaza → groups[].models[].pricing
  - pricing.input_price / output_price：每 token 美元（如 2e-06 = $2 / 百万 token）
  - pricing.intervals[]：长上下文分段价（用 tier_label 展示，不混进基础单价）
折算：每千 token 单价 = 官方价 × 1000 × 用户 route_config 里当前档的 rate_multiplier
  - 倍率以用户配置为准，不用模型广场自己带的 rate_multiplier（两者可能不同）
  - 显示美元为主，人民币按固定参考汇率 7.2 折算并标注「估」

用法：
  python model_price.py --fetch       # 抓两站模型广场，写缓存 model_prices.json
  python model_price.py --show        # 读缓存，列出 28 个模型的每千 token 单价
  python model_price.py --fetch --show
"""
import paths
import argparse
import json
import os
import sys
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import channel_check as cc

CACHE = os.path.join(BASE_DIR, "model_prices.json")
ROUTE_CFG = paths.cfg_path("route_config.json")
MODELS = os.path.join(os.path.expanduser("~"), ".workbuddy", "models.json")
USD_TO_CNY = 7.2  # 参考汇率，仅用于估算展示
CACHE_TTL_HOURS = 24


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, doc):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def fetch():
    """登录两站拉模型广场，按模型名汇总官方价（同模型多组取第一次出现的完整 pricing）。"""
    accounts = cc.load_accounts()
    prices = {}
    groups_meta = {}
    full_rows = []  # 模型×分组完整关系，供推荐模块用
    for site in ("checkin", "lottery"):
        cfg = accounts[site]
        token = cc.login(cfg, 30)
        resp = cc.api_get(cfg["base_url"], token, "/model-plaza", {}, 30)
        for g in resp.get("groups") or []:
            for m in g.get("models") or []:
                _pricing = m.get("pricing") or {}
                full_rows.append({
                    "site": site, "group": g.get("name"), "group_id": g.get("id"),
                    "platform": m.get("platform") or g.get("platform"),
                    "model": m.get("name"), "rate": g.get("rate_multiplier"),
                    "in": _pricing.get("input_price"),
                    "out": _pricing.get("output_price"),
                    "cache_read": _pricing.get("cache_read_price"),
                    "cache_write": _pricing.get("cache_write_price"),
                    "intervals": [
                        {"tier_label": i.get("tier_label"),
                         "input_price": i.get("input_price"),
                         "output_price": i.get("output_price"),
                         "cache_read_price": i.get("cache_read_price")}
                        for i in (_pricing.get("intervals") or [])
                    ],
                })
                name = m.get("name")
                if not name or name in prices:
                    continue
                pricing = m.get("pricing") or m.get("official_pricing") or {}
                if not pricing:
                    continue
                prices[name] = {
                    "platform": m.get("platform") or g.get("platform"),
                    "input_price": pricing.get("input_price"),
                    "output_price": pricing.get("output_price"),
                    "cache_read_price": pricing.get("cache_read_price"),
                    "cache_write_price": pricing.get("cache_write_price"),
                    "billing_mode": pricing.get("billing_mode"),
                    "intervals": [
                        {"tier_label": i.get("tier_label"),
                         "input_price": i.get("input_price"),
                         "output_price": i.get("output_price")}
                        for i in (pricing.get("intervals") or [])
                    ],
                    "source_site": site,
                    "source_group": g.get("name"),
                }
            groups_meta.setdefault(site, []).append({
                "id": g.get("id"), "name": g.get("name"),
                "platform": g.get("platform"), "rate_multiplier": g.get("rate_multiplier"),
            })
    doc = {
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source": "GET /api/v1/model-plaza（两站）",
        "unit": "USD per token",
        "usd_to_cny": USD_TO_CNY,
        "prices": prices,
        "groups": groups_meta,
    }
    save_json(CACHE, doc)
    # 同时写模型×分组完整关系（推荐模块数据源）
    full_path = os.path.join(BASE_DIR, "_plaza_full.json")
    save_json(full_path, full_rows)
    return doc


def ensure_fresh(force=False):
    doc = load_json(CACHE, {})
    if not force and doc.get("prices"):
        try:
            t = datetime.strptime(doc["fetched_at"], "%Y-%m-%d %H:%M:%S")
            age = (datetime.now() - t).total_seconds() / 3600
            if age < CACHE_TTL_HOURS:
                return doc
        except (ValueError, KeyError):
            pass
    return fetch()


def rate_for(model, cfg):
    """当前模型的分组倍率：从 route_config 的 key_platform + platforms ladder 取。"""
    key = model.get("apiKey")
    plat = (cfg.get("key_platform") or {}).get(key)
    if not plat:
        # 兜底：按模型 id 前缀
        mid = str(model.get("id") or "").lower()
        plat = "openai" if mid.startswith(("gpt", "codex", "o1", "o3", "o4")) else (
            "anthropic" if mid.startswith("claude") else "deepseek")
    for t in cfg.get("platforms", {}).get(plat, []):
        if t.get("key") == key:
            return float(t.get("rate") or 0), t.get("group") or t.get("label")
    return None, None


def per_k_token(price_per_token, rate):
    """每千 token 单价（美元）= 官方每 token 价 × 1000 × 分组倍率。
    倍率为 None（锁定 key / 不在档位表）时不编价，返回 None。"""
    if price_per_token is None or rate is None:
        return None
    return float(price_per_token) * 1000 * float(rate)


def fmt_price(usd_per_k):
    """格式化为 '$x / ¥y'（每千 token），人民币按参考汇率折算。"""
    if usd_per_k is None:
        return "-"
    return "${:.5f} / ¥{:.5f}".format(usd_per_k, usd_per_k * USD_TO_CNY)


def table(force_fetch=False):
    doc = ensure_fresh(force_fetch)
    prices = doc.get("prices") or {}
    cfg = load_json(ROUTE_CFG, {})
    models = load_json(MODELS, [])
    rows = []
    for m in models:
        mid = m.get("id")
        rate, group = rate_for(m, cfg)
        p = prices.get(mid) or {}
        inp = per_k_token(p.get("input_price"), rate)
        out = per_k_token(p.get("output_price"), rate)
        rows.append({
            "id": mid, "group": group, "rate": rate,
            "input_per_k_usd": inp, "output_per_k_usd": out,
            "input_text": fmt_price(inp), "output_text": fmt_price(out),
            "source_site": p.get("source_site"), "found": bool(p),
        })
    return doc, rows


def main():
    ap = argparse.ArgumentParser(description="模型广场官方价 × 用户分组倍率 = 每千 token 单价")
    ap.add_argument("--fetch", action="store_true", help="强制重新抓两站模型广场")
    ap.add_argument("--show", action="store_true", help="显示每千 token 单价表")
    args = ap.parse_args()

    if not args.fetch and not args.show:
        args.show = True

    if args.fetch:
        doc = fetch()
        print("已抓取模型广场：{} 个模型，时间 {}".format(
            len(doc["prices"]), doc["fetched_at"]))

    if args.show:
        doc, rows = table(force_fetch=False)
        print("缓存时间: {} | 汇率 1 USD = {} CNY（估）".format(
            doc.get("fetched_at"), USD_TO_CNY))
        print("单价 = 官方价 × 1000 × 你的分组倍率（每千 token）")
        print("-" * 116)
        print("  {:<26} {:<30} {:<7} {:<26} {}".format(
            "模型", "你的分组", "倍率", "输入/1K", "输出/1K"))
        print("-" * 116)
        for r in rows:
            print("  {:<26} {:<30} {:<7} {:<26} {}".format(
                r["id"][:26], str(r["group"])[:30],
                "" if r["rate"] is None else "×{}".format(r["rate"]),
                r["input_text"], r["output_text"]))
        print("-" * 116)
        found = sum(1 for r in rows if r["found"])
        print("官方价覆盖 {}/{}；未覆盖的模型显示 '-'（不编价）".format(found, len(rows)))


if __name__ == "__main__":
    main()
