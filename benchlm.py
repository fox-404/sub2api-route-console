#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BenchLM 实时综合能力榜：抓 https://benchlm.ai/api/data/leaderboard 并落盘缓存。

- 只存客观能力分（overallScore + categoryScores + 90% 区间），不存偏好分。
- 授权 CC BY-NC 4.0（非商用）；个人使用需在来源标注 BenchLM。
- 失败时保留旧缓存，不覆盖成空，避免推荐页突然全没分。
- 缓存走 paths.cfg_path，真实数据不进公开仓库。
"""
import os
import json
import datetime
import requests

import paths

CACHE = paths.cfg_path("benchlm_scores.json")
URL = "https://benchlm.ai/api/data/leaderboard"
TTL_HOURS = 24
UA = {"User-Agent": "Mozilla/5.0 (compatible; sub2api-route-console/1.0)"}
LICENSE = "CC BY-NC 4.0 · benchlm.ai（非商用，转载请标注来源）"

# 分项中文名（只做展示，量纲与 overall 一致 0-100）
CATEGORY_CN = {
    "agentic": "agent", "coding": "代码", "reasoning": "推理",
    "multimodalGrounded": "多模态", "knowledge": "知识", "multilingual": "多语",
    "instructionFollowing": "指令", "math": "数学",
}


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


def canon(name):
    """与 model_recommend.canon 保持一致（此处独立实现避免循环 import）。"""
    import re
    s = str(name or "").lower()
    s = re.sub(r"\s*[\(（](high|max|xhigh|medium|preview|beta|reasoning|thinking)[\)）]\s*", " ", s)
    return re.sub(r"[^a-z0-9]", "", s)


def fetch(timeout=25):
    """抓取实时榜，返回 {fetched_at, source_updated, license, models:{canon:{...}}}。"""
    r = requests.get(URL, headers=UA, timeout=timeout)
    r.raise_for_status()
    raw = r.json()
    models = {}
    for m in raw.get("models") or []:
        name = m.get("model")
        score = m.get("overallScore")
        if not name or score is None:
            continue
        try:
            score = float(score)
        except (TypeError, ValueError):
            continue
        cats = {}
        for k, v in (m.get("categoryScores") or {}).items():
            if v is not None:
                try:
                    cats[CATEGORY_CN.get(k, k)] = round(float(v), 1)
                except (TypeError, ValueError):
                    pass
        rec = {
            "model": name,
            "score": score,
            "rank": m.get("rank"),
            "categories": cats,
            "interval90": m.get("interval90") or {},
            "evidence": m.get("evidenceStatus") or "",
            "input_price": m.get("inputPrice"),
            "output_price": m.get("outputPrice"),
        }
        models[canon(name)] = rec
    if not models:
        raise RuntimeError("BenchLM 返回空榜")
    doc = {
        "fetched_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_updated": raw.get("lastUpdated") or "",
        "license": LICENSE,
        "count": len(models),
        "models": models,
    }
    return doc


def is_stale(doc=None, ttl_hours=TTL_HOURS):
    doc = doc if doc is not None else load_json(CACHE, {})
    fetched = doc.get("fetched_at")
    if not fetched:
        return True
    try:
        age = (datetime.datetime.now() -
               datetime.datetime.strptime(fetched, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600
        return age >= ttl_hours
    except (ValueError, TypeError):
        return True


def refresh(force=False, timeout=25):
    """过期才抓；成功返回 (doc, 'ok'/'forced')，失败保留旧缓存返回 (old, 'error:...')。"""
    old = load_json(CACHE, {})
    if not force and not is_stale(old):
        return old, "skip"
    try:
        doc = fetch(timeout=timeout)
    except Exception as exc:
        return old, "error:{}".format(str(exc)[:160])
    save_json(CACHE, doc)
    return doc, ("forced" if force else "ok")


def load_scores():
    """给 model_recommend 用：canon名 → {score, source, detail, kind}。"""
    doc = load_json(CACHE, {})
    out = {}
    label = "BenchLM 综合"
    for key, rec in (doc.get("models") or {}).items():
        if not isinstance(rec, dict) or rec.get("score") is None:
            continue
        score = float(rec["score"])
        parts = ["{} {}".format(label, round(score, 1))]
        cats = rec.get("categories") or {}
        for name in ("代码", "推理", "agent"):
            if name in cats:
                parts.append("{}{}".format(name, cats[name]))
        iv = rec.get("interval90") or {}
        if iv.get("lower") is not None and iv.get("upper") is not None:
            parts.append("90%区间 {:.1f}~{:.1f}".format(float(iv["lower"]), float(iv["upper"])))
        out[key] = {
            "score": score,
            "source": label + " · benchlm.ai",
            "detail": "（".join(parts[:1]) + "，" + " / ".join(parts[1:]) + "）" if len(parts) > 1 else parts[0],
            "kind": "benchlm",
            "rank": rec.get("rank"),
            "categories": cats,
            "license": LICENSE,
        }
    return out


if __name__ == "__main__":
    doc, status = refresh(force=True)
    print("BenchLM 抓取：{} · {} 个模型 · 来源更新 {}".format(
        status, doc.get("count") or len(doc.get("models") or {}), doc.get("source_updated")))
