#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按平台每组推荐三个模型：性能 / 性价比 / 综合。

能力：ability_objective.json 七个榜，优先级 AA智能指数v5 > ECI > Ramp SWE-Bench
      > WebDev/Design/Image→HTML(任务绑定偏好榜) > agent 任务成功率。
      通用 LMArena 盲测偏好分用户已明确不要，完全剔除（不展示、不打分）。
价格：中转站实际价 = 官方每token价 × 你的分组倍率（走 route_config.json）。
来源：_plaza_full.json（模型广场抓的 模型×分组×官方价）。

三类（均用同一榜的能力分，分榜隔离不混排）：
  性能优先 = 主榜内能力分最高
  性价比   = 主榜内 ability / 你实际每 1K 付费（能力每美元）
  综合     = 0.6×本榜内位次 + 0.4×便宜度（价格 log 尺度）

无能力分的模型：沿用同系列上一代分数，并按代差加一个可配置百分比（默认每代 +5%，
在『数据源设置』页调整），显式标注为估算分；榜单有真实数据后立即改用真实分。

用法：
  python model_recommend.py --refresh        # 重抓两站模型广场
  python model_recommend.py --show           # 显示推荐
"""
import paths
import argparse
import json
import os
import re
import sys
from collections import defaultdict

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

FULL = os.path.join(BASE, "_plaza_full.json")
ARENA = os.path.join(BASE, "arena_scores.json")
CFG = paths.cfg_path("route_config.json")
ARENA_URL = "https://www.readaitime.com/llm/quality"
PLAT_ORDER = ["openai", "anthropic", "grok", "deepseek", "zhipu", "gemini"]

# 新模型尚未上榜时的代际加成：每跨一代默认 +5%，最多算 5 代（防止older版本很远时飘太高）。
DEFAULT_NEW_GEN_BONUS_PCT = 5.0
MAX_BONUS_GENERATIONS = 5


def canon(s):
    s = str(s or "").lower()
    s = re.sub(r"\s*[\(（](high|max|xhigh|medium|preview|beta|reasoning|thinking)[\)）]\s*", " ", s)
    return re.sub(r"[^a-z0-9]", "", s)


def version_tuple(name):
    """模型名里的版本号（同系列新版优先）：gpt-6.3-astra → (6, 3)。"""
    m = re.search(r"(\d+(?:\.\d+)*)", str(name or ""))
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def prev_series_names(name):
    """同系列上一代候选：gpt-6.3-astra → gpt-6.2-astra … gpt-6-astra。"""
    m = re.match(r"^(.*?)(\d+(?:\.\d+)*)(.*)$", str(name or ""))
    if not m:
        return []
    prefix, ver, suffix = m.group(1), m.group(2), m.group(3)
    parts = [int(x) for x in ver.split(".")]
    out = []
    while parts[-1] > 0:
        parts[-1] -= 1
        out.append("{}{}{}".format(prefix, ".".join(map(str, parts)), suffix))
    if len(parts) > 1:
        out.append("{}{}{}".format(prefix, ".".join(map(str, parts[:-1])), suffix))
    return out


def _boost_inherited(rec, name, prev, label):
    """把上一代分数按代差加成，返回带估算标注的副本；不改原始榜单记录。"""
    base = float(rec["score"])
    pct = load_options()["new_generation_bonus_pct"]
    steps = generation_steps(name, prev)
    bonus_pct = round(pct * steps, 1)
    out = dict(rec)
    out["score"] = round(base * (1 + bonus_pct / 100.0), 2)
    out["base_score"] = base
    out["bonus_pct"] = bonus_pct
    out["inherited_from"] = prev
    out["detail"] = "{}（沿用{} 基础{:.1f}，新模型未上榜 +{}% 新代估算）".format(
        label, prev, base, bonus_pct)
    return out


def inherited_score(name, abidx, aidx):
    """新模型尚未被权威榜收录时，沿用同系列上一代分数 + 每代可配置百分比加成，
    并显式标注来源。只做展示/排序兜底，绝不改写榜单数据文件；找不到上一代就不编造分数。"""
    for prev in prev_series_names(name):
        rec = abidx.get(canon(prev))
        if rec:
            return _boost_inherited(rec, name, prev, rec.get("detail") or prev), prev
        a = aidx.get(canon(prev))
        if a and a.get("agent") is not None:
            base = float(a["agent"])
            label = "arena.ai 智能体任务成功率 {}%".format(a["agent"])
            boosted = _boost_inherited({"score": base, "source": "arena.ai agent榜",
                                        "kind": "agent"}, name, prev)
            boosted["detail"] = "{}（沿用{} 基础{}，新模型未上榜 +{}% 新代加成）".format(
                label, prev, a["agent"], boosted["bonus_pct"])
            return boosted, prev
    return None, None


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def refresh_arena():
    """抓 readaitime 的 LMArena 文本榜（100 行）。"""
    import requests
    r = requests.get(ARENA_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=60)
    html = r.text
    rows = []
    for m in re.finditer(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", m.group(1), re.S)
        if len(cells) >= 4:
            cells = [re.sub(r"<[^>]+>", "", c).strip() for c in cells]
            if re.fullmatch(r"\d{1,3}", cells[0]):
                score = re.match(r"(\d{3,4})", cells[3])
                if score:
                    rows.append({"rank": int(cells[0]), "model": cells[1],
                                 "org": cells[2], "arena": int(score.group(1))})
    if not rows:
        raise SystemExit("未解析到榜单数据")
    with open(ARENA, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    return rows


def refresh_plaza():
    import channel_check as cc
    accounts = cc.load_accounts()
    rows = []
    for site in ("checkin", "lottery"):
        cfg = accounts[site]
        token = cc.login(cfg, 40)
        data = cc.api_get(cfg["base_url"], token, "/model-plaza", {}, 40)
        for g in data.get("groups") or []:
            for m in g.get("models") or []:
                p = m.get("pricing") or {}
                rows.append({"site": site, "group": g.get("name"), "group_id": g.get("id"),
                             "platform": m.get("platform") or g.get("platform"),
                             "model": m.get("name"), "rate": g.get("rate_multiplier"),
                             "in": p.get("input_price"), "out": p.get("output_price")})
    with open(FULL, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    return rows


def load_rows():
    rows = load_json(FULL, [])
    if rows:
        return rows
    # 回退：从 model_prices.json（无分组关系）
    prices = load_json(os.path.join(BASE, "model_prices.json"), {}).get("prices", {})
    return [{"site": v.get("source_site") or "-", "group": v.get("source_group") or "-",
             "group_id": None, "platform": v.get("platform"), "model": k,
             "rate": None, "in": v.get("input_price"), "out": v.get("output_price")}
            for k, v in prices.items()]


def objective_index():
    """客观跑分（AIMap：MMLU-Pro / SWE-bench Verified），0-100 百分制。"""
    doc = load_json(os.path.join(BASE, "objective_scores.json"), {})
    return doc.get("models", {})


SOURCES_FILE = os.path.join(BASE, "data_sources.json")


def load_options():
    """数据源页的可配置项：new_generation_bonus_pct = 新模型每跨一代加多少百分比。"""
    doc = load_json(SOURCES_FILE, {}) or {}
    try:
        pct = float(doc.get("new_generation_bonus_pct", DEFAULT_NEW_GEN_BONUS_PCT))
    except (TypeError, ValueError):
        pct = DEFAULT_NEW_GEN_BONUS_PCT
    return {"new_generation_bonus_pct": min(max(pct, 0.0), 30.0)}


def generation_steps(name, prev):
    """两代之间差几代：6.3 vs 6.2 → 1；6.3 vs 6 → 3。最低按 1 代算。"""
    a, b = version_tuple(name), version_tuple(prev)
    if not a or not b:
        return 1
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return max(1, min(MAX_BONUS_GENERATIONS, sum(max(0, x - y) for x, y in zip(a, b))))


# 内置全部可用榜（key → (显示名, 量纲, 取分位置)）。enabled/优先级由 data_sources.json 决定。
_ALL_BOARDS = {
    "benchlm":         ("BenchLM 实时综合榜", "客观综合 0-100（日更·CC BY-NC）", "benchlm_scores.json"),
    "aa_intelligence_v5": ("AA 智能指数 v5", "综合9评测 0-65", "ability_objective.json"),
    "eci":             ("Epoch AI ECI", "综合难度分 150-170", "ability_objective.json"),
    "ramp_swe_v2":     ("Ramp SWE-Bench v2", "代码 pass@1 0-1", "ability_objective.json"),
    "webdev_arena":    ("WebDev Arena", "前端美学 Elo 1600-1933", "ability_objective.json"),
    "design_arena":    ("Design Arena", "网页设计 Elo 1240-1430", "ability_objective.json"),
    "image2html_arena":("Image→HTML Arena", "视觉还原 Elo 1200-1293", "ability_objective.json"),
    "agent":           ("agent 任务成功率", "arena.ai 智能体 % -10~27", "ability_table.json:agent_score"),
    "arena":           ("通用 LMArena 盲测偏好", "人类盲测偏好 Elo 1400-1510", "ability_table.json:arena_score"),
}


def load_sources():
    """读数据源设置：返回 (all_sources, enabled_keys, kind_rank)。
    all_sources = [{key,name,unit,enabled}, ...] 按配置顺序；文件缺失时用内置默认。"""
    doc = load_json(SOURCES_FILE, None)
    if not doc or not doc.get("sources"):
        # 默认：内置顺序，除 arena 外全开
        srcs = [{"key": k, "name": v[0], "unit": v[1], "enabled": (k != "arena")}
                for k, v in _ALL_BOARDS.items()]
    else:
        srcs = []
        for s in doc["sources"]:
            k = s.get("key")
            if k not in _ALL_BOARDS:
                continue
            srcs.append({"key": k, "name": s.get("name") or _ALL_BOARDS[k][0],
                         "unit": s.get("unit") or _ALL_BOARDS[k][1],
                         "enabled": bool(s.get("enabled", False))})
        # 配置里没列出的内置榜补到末尾（默认关）
        seen = {s["key"] for s in srcs}
        for k, v in _ALL_BOARDS.items():
            if k not in seen:
                srcs.append({"key": k, "name": v[0], "unit": v[1], "enabled": False})
    enabled = [s["key"] for s in srcs if s["enabled"]]
    rank = {k: i for i, k in enumerate([s["key"] for s in srcs])}
    return srcs, enabled, rank


def save_sources(srcs, options=None):
    """保存数据源设置。srcs = [{key,name,unit,enabled}, ...] 顺序即优先级。
    options 为顶层可选项（如新代加成百分比）；未传时保留磁盘上的旧值。"""
    old = load_json(SOURCES_FILE, {}) or {}
    opts = dict(load_options())
    for k, v in old.items():
        if k not in ("version", "note", "sources") and k not in opts:
            opts[k] = v
    opts.update(options or {})
    doc = {"version": 1,
           "note": "数据源设置：enabled 控制是否参与推荐/出图，列表顺序即优先级。",
           "sources": srcs}
    doc.update(opts)
    with open(SOURCES_FILE, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    return True


def active_boards():
    """当前启用的榜元数据：key → (显示名, 量纲, True)。供图表下拉用。"""
    _, enabled, _ = load_sources()
    return {k: (_ALL_BOARDS[k][0], _ALL_BOARDS[k][1], True) for k in enabled if k in _ALL_BOARDS}


BOARDS = active_boards()  # 兼容：图表下拉默认取启用榜
KIND_RANK = load_sources()[2]


def board_scores(key):
    """取某个榜的 canon名 → {score, source, detail, kind}。支持 ability_table 的 agent/arena。"""
    if key == "benchlm":
        import benchlm
        return benchlm.load_scores()
    if key in ("agent", "arena"):
        field = "agent_score" if key == "agent" else "arena_score"
        label = _ALL_BOARDS[key][0]
        out = {}
        for a in load_json(os.path.join(BASE, "ability_table.json"), {}).get("models", []):
            v = a.get(field)
            if v is None:
                continue
            name = a.get("display_name") or a.get("id", "").split("/")[-1]
            out[canon(name)] = {"score": float(v), "source": label,
                                "detail": "{} {}".format(label, v), "kind": key}
        return out
    doc = load_json(os.path.join(BASE, "ability_objective.json"), {})
    label, unit, _ = _ALL_BOARDS.get(key, (key, "", ""))
    out = {}
    for model, score in (doc.get(key) or {}).items():
        out[canon(model)] = {"score": float(score), "source": label,
                             "detail": "{} {}".format(label, score), "kind": key}
    return out


def objective_ability_index():
    """启用的榜合并：canon名 → 最高优先级榜的分数（供推荐默认模式用）。
    只纳入 data_sources.json 里 enabled 的榜。"""
    _, enabled, rank = load_sources()
    idx = {}
    # 低优先级先写，高优先级覆盖
    for key in sorted(enabled, key=lambda k: -rank.get(k, 99)):
        for name, rec in board_scores(key).items():
            idx[name] = rec
    return idx


def arena_index():
    """模型名匹配索引（仅为取 agent 任务成功率）。
    通用 LMArena 盲测偏好分用户已明确不要，arena_scores.json 不再读入。"""
    idx = {}
    table = load_json(os.path.join(BASE, "ability_table.json"), {})
    for a in table.get("models", []):
        rec = {"model": a.get("display_name") or a.get("id", "").split("/")[-1],
               "agent": a.get("agent_score"), "agent_rank": a.get("agent_rank"),
               "official_in": a.get("price_in"), "official_out": a.get("price_out")}
        idx[canon(rec["model"])] = rec
        idx.setdefault(canon(a.get("id", "").split("/")[-1]), rec)
    return idx


def match_arena(name, aidx):
    """匹配能力表：精确 → 数字点/连字符归一 → 已知别名表。
    不编造分数：匹配不上就是 None。"""
    c = canon(name)
    if c in aidx:
        return aidx[c]
    c2 = c.replace(".", "")
    for k, v in aidx.items():
        if k.replace(".", "") == c2:
            return v
    # 已知别名（中转站命名 → 榜单命名），仅收录确证的同款
    alias = {
        "haiku55": "claudehaiku55",
        "grok47buildfast": "grok47", "gemini4argonlow": "gemini4argon",
        "gemini4argonmedium": "gemini4argon",
    }
    target = alias.get(c)
    if target:
        for k, v in aidx.items():
            if k.replace(".", "") == target.replace(".", ""):
                return v
    return None


def user_rate(cfg, model, group_hint=None):
    """该模型在你配置里的分组倍率（优先 models.json 的 key，再按平台默认档）。"""
    models = load_json(os.path.expanduser("~/.workbuddy/models.json"), [])
    for m in models:
        if m.get("id") == model:
            key = m.get("apiKey")
            plat = (cfg.get("key_platform") or {}).get(key)
            if plat:
                for t in cfg.get("platforms", {}).get(plat, []):
                    if t.get("key") == key and t.get("rate") is not None:
                        return float(t["rate"])
                # 平台默认最低档
                ladder = cfg.get("platforms", {}).get(plat, [])
                if ladder:
                    return min(float(t["rate"]) for t in ladder if t.get("rate") is not None)
    return None


def build(rows, cfg=None, board=None):
    """board=None → 每模型取最高优先级榜（推荐默认）；board='eci' 等 → 只用指定榜打分。"""
    cfg = cfg or load_json(CFG, {})
    aidx = arena_index()
    idx = {}
    for r in rows:
        name = r.get("model")
        if not name or r.get("in") is None or r.get("out") is None:
            continue
        plat = r.get("platform") or "-"
        k = (plat, name)
        e = idx.setdefault(k, {"platform": plat, "model": name, "in": r["in"], "out": r["out"],
                               "groups": [], "rate": r.get("rate")})
        e["groups"].append({"site": r.get("site"), "name": r.get("group"), "rate": r.get("rate")})
    oidx = objective_index()
    abidx = board_scores(board) if board else objective_ability_index()
    scored = []
    for e in idx.values():
        a = match_arena(e["model"], aidx)  # 仅用于取 agent 任务成功率（非 Arena 偏好分）
        ab = abidx.get(canon(e["model"]))  # 能力分（指定榜 or 最高优先榜）
        obj = oidx.get(canon(e["model"]))  # 旧客观分（交叉验证）
        agent = a.get("agent") if a else None
        # 指定榜模式：只认该榜有分的模型；默认模式：客观benchmark > agent
        if ab:
            ability = ab["score"]
            score_type, score_name, score_detail, source = (
                "objective", e["model"], ab["detail"], ab["source"])
        elif agent is not None:
            ability = float(agent)
            score_type, score_name, score_detail, source = (
                "agent", a["model"], "arena.ai 智能体任务成功率 {}%".format(agent), "arena.ai agent榜")
        else:
            # 权威榜尚未收录的新模型（如 gpt-6.3-astra）：沿用同系列上一代分数并显式标注，
            # 避免"无分"被整个踢出推荐、让同价位旧版一直占位。不改写任何榜单数据。
            inh, from_name = inherited_score(e["model"], abidx, aidx)
            if not inh:
                continue  # 无同系列可继承；通用 Arena 偏好分已剔除（用户明确不要）
            ab = inh
            ability = float(inh["score"])
            score_type = "objective" if inh.get("kind") != "agent" else "agent"
            score_name, score_detail, source = from_name, inh["detail"], inh["source"]
            if score_type == "agent":
                agent = ability
        objective = float(obj["objective_avg"]) if obj and obj.get("objective_avg") is not None else None
        official_k = (float(e["in"]) + float(e["out"])) / 2 * 1000  # 官方美元/1K
        rate = user_rate(cfg, e["model"], e.get("groups"))
        actual_k = official_k * (rate if rate is not None else 1.0)
        scored.append({"platform": e["platform"], "model": e["model"],
                       "ability": ability, "score_type": score_type,
                       "score_name": score_name, "score_detail": score_detail,
                       "source": source, "objective": objective, "agent": agent,
                       "ability_kind": ab.get("kind") if ab else "agent",
                       "inherited_from": ab.get("inherited_from") if ab else None,
                       "bonus_pct": ab.get("bonus_pct", 0) if ab else 0,
                       "base_score": ab.get("base_score") if ab else None,
                       "official_k": official_k,
                       "rate": rate, "actual_k": actual_k,
                       "value": ability / actual_k if actual_k > 0 else 0,
                       "groups": e["groups"]})
    # 分榜归一化：ECI(150-170) / Ramp(0-1) / agent(-10~27) 量纲完全不同，
    # 绝不能混排算百分位（否则 Ramp 0.76 会被 ECI 167 挤成 0 位次）。
    # 按 (平台, ability_kind) 分组，每组内部独立算 0-100 百分位。
    # 注意：必须遍历所有出现的平台/榜，否则缺 relative 字段导致界面崩。
    groups = {}
    for s in scored:
        groups.setdefault((s["platform"], s.get("ability_kind", "agent")), []).append(s)
    for (plat, kind), group in groups.items():
        vals = sorted(s["ability"] for s in group)
        for s in group:
            if len(vals) <= 1:
                s["relative"] = 100.0
            else:
                pos = sum(1 for v in vals if v < s["ability"])
                s["relative"] = round(pos / (len(vals) - 1) * 100, 1)
    return scored


def recommend(scored):
    out = {}
    _, _, rank = load_sources()  # 动态读优先级，改设置后立即生效
    for plat in PLAT_ORDER:
        rows = [s for s in scored if s["platform"] == plat]
        if not rows:
            continue
        # 只保留最高优先级榜（按 data_sources.json 顺序），避免跨榜量纲混选
        best_kind = min((s.get("ability_kind", "agent") for s in rows),
                        key=lambda k: rank.get(k, 99))
        rows = [s for s in rows if s.get("ability_kind", "agent") == best_kind]

        # 新版沿用旧版分数时，旧版不再单独占位推荐（同分同价，留新版即可），
        # 否则 gpt-6.2-astra 会一直顶在推荐位、gpt-6.3-astra 永远排在后面。
        inherited_from = {canon(s["inherited_from"]) for s in rows if s.get("inherited_from")}
        if inherited_from:
            rows = [s for s in rows if canon(s["model"]) not in inherited_from]
        if not rows:
            continue

        # 同分同价时版本号更大者优先（gpt-6.3-astra 优先于 gpt-6.2-astra）
        vk = lambda s: version_tuple(s["model"])
        perf = max(rows, key=lambda s: (s["relative"], s["ability"], vk(s)))
        # 性价比：同榜内 ability 量纲一致，直接按 能力/价 排（不用相对位次筛选——
        # 榜内只有2-3个模型时位次是0/50/100，≥70 筛不到，会错选最便宜的弱模型）
        value = max(rows, key=lambda s: (s["value"], vk(s)))
        # 综合：能力百分位 + 便宜度（对数尺度）各半
        import math
        lc = [math.log10(max(s["actual_k"], 1e-9)) for s in rows]
        lo, hi = min(lc), max(lc)
        def cheap(s):
            c = math.log10(max(s["actual_k"], 1e-9))
            return 1 - (c - lo) / (hi - lo) if hi > lo else 0.5
        def comp(s):
            return 0.6 * (s["relative"] / 100.0) + 0.4 * cheap(s)
        overall = max(rows, key=lambda s: (comp(s), vk(s)))

        picks, seen = [], set()
        for label, s in (("性能优先", perf), ("性价比", value), ("综合", overall)):
            if canon(s["model"]) in seen:
                s = next((x for x in sorted(rows, key=lambda x: (comp(x), vk(x)), reverse=True)
                          if canon(x["model"]) not in seen), s)
            seen.add(canon(s["model"]))
            picks.append({"label": label, **s})
        out[plat] = picks
    return out


def fmt(s):
    r = "" if s["rate"] is None else "×{}".format(s["rate"])
    obj = "" if s.get("objective") is None else " 旧客观{:.1f}".format(s["objective"])
    tag = {"benchlm": "BenchLM", "aa_intelligence_v5": "AA", "eci": "ECI", "ramp_swe_v2": "Ramp",
           "webdev_arena": "WebDev", "design_arena": "Design", "image2html_arena": "I2H",
           "agent": "agent", "arena": "偏好"}.get(s.get("ability_kind"), "能力")
    inh = " ←{}(+{}%估算)".format(
        s["inherited_from"], s.get("bonus_pct", 0)) if s.get("inherited_from") else ""
    return "{:<26} {}{:<7.1f} 位次{:<6} 你的价${:.5f}/1K {:<6}{}{}".format(
        s["model"][:26], tag, s["ability"], s["relative"], s["actual_k"], r, obj, inh)


def show():
    rows = load_rows()
    scored = build(rows)
    rec = recommend(scored)
    for plat in PLAT_ORDER:
        if plat not in rec:
            continue
        print("=" * 110)
        print("【{}】".format(plat))
        for p in rec[plat]:
            print("  {:<8} {}".format(p["label"], fmt(p)))
    print("=" * 110)
    print("排序能力=AA智能指数v5 / ECI / Ramp SWE-bench / WebDev·Design·Image→HTML(任务绑定偏好榜) / agent 任务成功率；")
    print("通用 LMArena 盲测偏好分已剔除（用户明确不要）。位次=本榜内百分位；价格=官方价×你的分组倍率。")
    print("数据 ability_objective.json + ability_table.json + objective_scores.json。")


def main():
    ap = argparse.ArgumentParser(description="按客观能力分(AA/ECI/Ramp/任务偏好榜/agent) + 中转站实际价推荐模型")
    ap.add_argument("--refresh", action="store_true", help="抓两站模型广场")
    ap.add_argument("--show", action="store_true", help="显示推荐（默认）")
    args = ap.parse_args()
    if args.refresh:
        print("已刷新模型广场：{} 条".format(len(refresh_plaza())))
    if args.show or not args.refresh:
        show()


if __name__ == "__main__":
    main()
