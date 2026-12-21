#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""两个站点的渠道状态检测 + 我实际使用的密钥分组对应。

站点与接口差异（2026-11-25 实测）：
  签到站 checkin.example.com  → v2 接口 /api/v1/channel-monitor-v2/*
                              matrix?group_by=platform_group_model 带 group_name / group_id
  抽奖站 lottery.example.com    → 只有 v1 接口 /api/v1/channel-monitors
                              v2 返回 403 CHANNEL_MONITOR_MODE_MISMATCH
                              v1 无 group_id，name 即分组名（group_name 字段为空）
我的分组：两站都用 GET /api/v1/keys（分页），每条密钥自带 group{id,name,platform,rate_multiplier}。
          取的是「我创建的密钥实际绑定的分组」，不是站点 groups/available 的开放清单。
匹配规则：v2 用 group_id 精确匹配；v1 用规范化的组名严格包含匹配（避免把 free 号池误认成 heavy 池）。

用法：
  python channel_check.py                       # 两站单次检测
  python channel_check.py --out report.md       # 保存报告
  python channel_check.py --site checkin        # 只测一站（checkin / lottery）
  python channel_check.py --watch --interval 300 --notify
"""
import paths
import argparse
import ctypes
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS = paths.cfg_path("accounts.json")
STATE = paths.cfg_path("channel_state.json")

SITES = [
    {"key": "checkin", "name": "签到站", "api": "v2"},
    {"key": "lottery", "name": "抽奖站", "api": "v1"},
]
SITE_URL = {}


def load_accounts():
    with open(ACCOUNTS, encoding="utf-8") as f:
        return json.load(f)


def login(cfg, timeout):
    url = cfg["base_url"].rstrip("/") + "/api/v1/auth/login"
    r = requests.post(
        url,
        json={"email": cfg["email"], "password": cfg["password"]},
        headers={"X-User-UI-Request": "1"},
        timeout=timeout,
    )
    r.raise_for_status()
    token = ((r.json() or {}).get("data") or {}).get("access_token")
    if not token:
        raise RuntimeError("登录失败：响应中没有 access_token")
    return token


def api_get(base, token, path, params=None, timeout=30):
    r = requests.get(
        base.rstrip("/") + "/api/v1" + path,
        headers={"Authorization": "Bearer " + token, "Accept-Language": "zh-CN", "X-User-UI-Request": "1"},
        params=dict(params or {}, timezone="Asia/Shanghai"),
        timeout=timeout,
    )
    r.raise_for_status()
    payload = r.json()
    if payload.get("code") not in (0, None):
        raise RuntimeError("接口 {} 返回错误：{}".format(path, payload.get("message")))
    return payload.get("data") or {}


def pct(x):
    return "-" if x is None else "{:.1f}%".format(float(x) * 100)


def ms(x):
    return "-" if x is None else "{:.1f}s".format(float(x) / 1000)


def health_label(x):
    return {
        "healthy": "正常", "operational": "正常", "warning": "警告",
        "critical": "严重", "degraded": "降级", "error": "故障",
        "unknown": "样本不足",
    }.get(x, x or "-")


BAD_HEALTH = ("warning", "critical", "degraded", "error")


def norm(s):
    """组名模糊匹配用的规范化。"""
    return re.sub(r"[\s\-_（）()《》【】\[\]·/、,，.]+", "", str(s or "")).lower()


def get_my_key_groups(base, token, timeout):
    """读 /keys：我创建的密钥及其绑定分组；不是站点开放的分组清单。"""
    items = []
    page = 1
    while True:
        d = api_get(base, token, "/keys", {"page": page, "page_size": 100}, timeout)
        batch = d.get("items") or []
        items.extend(batch)
        pages = d.get("pages") or 1
        if page >= pages or not batch:
            break
        page += 1

    groups = {}
    for k in items:
        g = k.get("group") or {}
        gid = k.get("group_id") if k.get("group_id") is not None else g.get("id")
        if gid is None:
            continue
        # 保留 /keys 里分组的完整定价字段，供路由动态读取（倍率+单价），不依赖静态 md 快照
        price_keys = [
            "image_price_1k", "image_price_2k", "image_price_4k",
            "video_price_480p", "video_price_720p", "video_price_1080p",
            "web_search_price_per_call", "search_price_per_1k",
            "audio_realtime_price_per_min", "audio_tts_price_per_million_chars",
            "audio_stt_price_per_hour",
        ]
        fee = {"rate": g.get("rate_multiplier")}
        for pk in price_keys:
            if g.get(pk) not in (None, ""):
                try:
                    fee[pk] = float(g[pk])
                except (ValueError, TypeError):
                    pass
        row = groups.setdefault(str(gid), {
            "id": gid, "name": g.get("name"), "platform": g.get("platform"),
            "rate": g.get("rate_multiplier"), "status": g.get("status"),
            "fee": fee,
            "keys": [],
        })
        row["keys"].append({
            "id": k.get("id"), "name": k.get("name"), "status": k.get("status"),
            "last_used": k.get("last_used_at"), "usage_7d": k.get("usage_7d"),
            # key 值只用于按 key 反查分组，render_site 不读这个字段
            "key": k.get("key"),
        })
    out = []
    for row in groups.values():
        row["used"] = any(x["status"] == "active" and x["last_used"] for x in row["keys"])
        out.append(row)
    out.sort(key=lambda x: (str(x.get("platform") or ""), str(x.get("name") or "")))
    return out


def v2_check(base, token, short, long, timeout):
    """签到站：v2 snapshot + matrix(platform_group_model)"""
    s = api_get(base, token, "/channel-monitor-v2/snapshot", {"range": short}, timeout)
    l = api_get(base, token, "/channel-monitor-v2/snapshot", {"range": long}, timeout)

    def flat(d, rng):
        m = d.get("metrics") or {}; h = d.get("health") or {}; tt = m.get("ttft") or {}
        return {
            "range": rng, "success": m.get("success_rate"), "error": m.get("error_rate"),
            "cache": m.get("cache_rate"), "p50": tt.get("p50_ms"), "avg": tt.get("avg_ms"),
            "p90": tt.get("p90_ms"), "health": h.get("overall"),
            "through": (d.get("coverage") or {}).get("data_through"),
        }

    def rows(rng):
        d = api_get(base, token, "/channel-monitor-v2/matrix",
                    {"range": rng, "group_by": "platform_group_model"}, timeout)
        out = []
        for it in d.get("items") or []:
            m = it.get("metrics") or {}; tt = m.get("ttft") or {}; h = it.get("health") or {}
            out.append({
                "platform": it.get("platform"), "group_id": it.get("group_id"),
                "group_name": it.get("group_name"), "model": it.get("model"),
                "success": m.get("success_rate"), "error": m.get("error_rate"),
                "ttft": tt.get("avg_ms"), "health": h.get("overall"),
            })
        return out

    s_rows, l_rows = rows(short), rows(long)
    l_map = {(r["platform"], r.get("group_name"), r["model"]): r for r in l_rows}
    anomalies = []
    for r in s_rows:
        if r["health"] not in BAD_HEALTH:
            continue
        old = l_map.get((r["platform"], r.get("group_name"), r["model"]), {})
        anomalies.append(dict(r, long_success=old.get("success"), long_health=old.get("health")))
    order = {"critical": 0, "error": 0, "degraded": 1, "warning": 2}
    anomalies.sort(key=lambda x: (order.get(x["health"], 9), x["success"] or 1))

    sh = flat(s, short)
    severity = "OK"
    if sh["health"] in ("critical", "error") or any(a["health"] in ("critical", "error") for a in anomalies):
        severity = "CRITICAL"
    elif sh["health"] in BAD_HEALTH or anomalies:
        severity = "WARNING"

    return {
        "summary": [sh, flat(l, long)],
        "anomalies": anomalies,
        "monitored_groups": sorted({(r.get("group_name"), r.get("group_id"), r["platform"]) for r in s_rows if r.get("group_name")}),
        "severity": severity,
        "through": sh["through"],
        # 全量成功率矩阵（含正常项），供路由模块读取；成功率 0-1
        "rate_matrix": [
            {"group_name": r.get("group_name"), "group_id": r.get("group_id"),
             "platform": r.get("platform"), "model": r.get("model"),
             "success": r.get("success"), "health": r.get("health"),
             # v2 无 timeline；health=degraded 即当前降级，仅作提醒字段
             "degraded_now": r.get("health") == "degraded",
             "degraded_n": 0, "degraded_last": None,
             "degraded": r.get("health") == "degraded"}
            for r in s_rows
        ],
    }


def v1_check(base, token, timeout):
    """抽奖站：v1 channel-monitors"""
    d = api_get(base, token, "/channel-monitors", timeout=timeout)
    items = d.get("items") or []
    anomalies = []
    for it in items:
        h = it.get("primary_status"); av = it.get("availability_7d") or 0
        bad = h in ("error", "failed", "down") or av < 95
        if bad:
            anomalies.append({
                "name": it.get("name"), "platform": it.get("provider"),
                "model": it.get("primary_model"), "status": h,
                "latency": it.get("primary_latency_ms"), "avail": av,
                "health": "critical" if (h in ("error", "failed", "down") or av < 80) else "warning",
            })
    anomalies.sort(key=lambda x: (x["avail"], -(x["latency"] or 0)))
    severity = "CRITICAL" if any(a["health"] == "critical" for a in anomalies) else ("WARNING" if anomalies else "OK")
    through = ""
    if items:
        tl = items[0].get("timeline") or []
        if tl:
            through = tl[0].get("checked_at")
    def degrade_of(it):
        """降级提醒（对齐站点 /monitor 页）：当前 primary_status=degraded，或 timeline 近 24h 出现 degraded。
        只作提醒字段，不进 anomalies / severity，避免误报。"""
        tl = it.get("timeline") or []
        hits = [x.get("checked_at") for x in tl if x.get("status") == "degraded"]
        return {
            "degraded_now": it.get("primary_status") == "degraded",
            "degraded_n": len(hits),
            "degraded_last": hits[0] if hits else None,
            "degraded": it.get("primary_status") == "degraded" or bool(hits),
        }

    rate_matrix = []
    for it in items:
        row = {"group_name": it.get("name"), "group_id": None,
               "platform": it.get("provider"), "model": it.get("primary_model"),
               "success": (it.get("availability_7d") / 100.0) if it.get("availability_7d") is not None else None,
               "health": "healthy" if (it.get("availability_7d") or 0) >= 95 and it.get("primary_status") not in ("error", "failed", "down") else "warning"}
        row.update(degrade_of(it))
        rate_matrix.append(row)

    return {
        "summary": [], "anomalies": anomalies,
        "monitored_groups": [(it.get("name"), None, it.get("provider")) for it in items],
        "total_monitors": len(items), "severity": severity, "through": through,
        # 全量成功率矩阵（含正常项），供路由模块读取； avail 0-100 归一到 0-1
        "rate_matrix": rate_matrix,
    }


def usage_check(base, token, timeout, days=2, max_pages=20):
    """抽奖站实际调用日志（GET /api/v1/usage），只记成功计费请求。

    和渠道监控互补：监控有失败/可用率，usage 有真实调用次数、耗时、计费倍率与费用。
    安全：只保留 api_key 的 id 和 name，绝不保存 key 明文。
    """
    start_date = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    items = []
    page = 1
    while page <= max_pages:
        d = api_get(base, token, "/usage", {
            "start_date": start_date, "page": page, "page_size": 100,
        }, timeout)
        batch = d.get("items") or []
        items.extend(batch)
        if page >= (d.get("pages") or 1) or not batch:
            break
        page += 1

    def new_row():
        return {"calls": 0, "last_at": None, "duration_ms": 0.0,
                "total_cost": 0.0, "actual_cost": 0.0, "rates": [], "models": []}

    def add(row, it):
        row["calls"] += 1
        at = it.get("created_at")
        if at and (not row["last_at"] or str(at) > str(row["last_at"])):
            row["last_at"] = at
        row["duration_ms"] += float(it.get("duration_ms") or 0)
        row["total_cost"] += float(it.get("total_cost") or 0)
        row["actual_cost"] += float(it.get("actual_cost") or 0)
        rate = it.get("rate_multiplier")
        if rate is not None and rate not in row["rates"]:
            row["rates"].append(rate)
        model = it.get("model")
        if model and model not in row["models"]:
            row["models"].append(model)

    by_key, by_group_model = {}, {}
    for it in items:
        key = it.get("api_key") or {}
        grp = it.get("group") or {}
        gname = grp.get("name")
        kid = it.get("api_key_id")
        krow = by_key.setdefault(str(kid), dict(new_row(), key_id=kid, key_name=key.get("name"), group_name=gname))
        add(krow, it)
        platform = grp.get("platform")
        model = it.get("model")
        gm_id = "{}|{}|{}".format(platform, gname, model)
        grow = by_group_model.setdefault(gm_id, dict(
            new_row(), group_id=it.get("group_id"), group_name=gname,
            platform=platform, model=model, rate_config=grp.get("rate_multiplier")))
        add(grow, it)

    for row in list(by_key.values()) + list(by_group_model.values()):
        n = row["calls"] or 1
        row["avg_duration_ms"] = row["duration_ms"] / n
        row["rate"] = row["rates"][0] if len(row["rates"]) == 1 else (row["rates"] or None)

    recent = [{
        "at": it.get("created_at"), "model": it.get("model"),
        "group": (it.get("group") or {}).get("name"),
        "key_name": (it.get("api_key") or {}).get("name"),
        "rate": it.get("rate_multiplier"), "duration_ms": it.get("duration_ms"),
        "total_cost": it.get("total_cost"), "actual_cost": it.get("actual_cost"),
        "user_agent": it.get("user_agent"),
    } for it in items[:10]]

    try:
        stats = api_get(base, token, "/usage/stats", {}, timeout)
    except Exception as exc:
        stats = {"_error": str(exc)[:160]}
    # /usage/stats 不吃 start_date，是账户全量累计；另算本窗口聚合口径
    window = {
        "requests": len(items),
        "total_cost": sum(float(i.get("total_cost") or 0) for i in items),
        "actual_cost": sum(float(i.get("actual_cost") or 0) for i in items),
        "avg_duration_ms": (sum(float(i.get("duration_ms") or 0) for i in items) / len(items)) if items else 0,
    }
    return {
        "days": days, "start_date": start_date, "fetched": len(items),
        "stats": {k: stats.get(k) for k in (
            "total_requests", "total_cost", "total_actual_cost",
            "average_duration_ms", "endpoints") if k in stats},
        "window": window,
        "by_key": by_key, "by_group_model": by_group_model, "recent": recent,
    }


def match_group(mon_name, groups, group_id=None):
    """把监控项匹配到我的密钥分组。v2 优先 group_id 精确，v1 用组名严格包含。"""
    if group_id is not None:
        for g in groups:
            if str(g["id"]) == str(group_id):
                return g
        # 有 group_id 就只按 id 判定，避免「满血pro」被名称包含误认成「pro」
        return None
    n = norm(mon_name)
    if not n:
        return None
    for g in groups:
        gn = norm(g["name"])
        if gn and (gn == n or gn in n or n in gn):
            return g
    return None


def short_time(ts):
    if not ts:
        return "未使用"
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone().strftime("%m-%d %H:%M")
    except (ValueError, TypeError):
        return str(ts)[:16]


def anomaly_line(site, a, tag):
    if site["api"] == "v2":
        return "    [{}] {:<9} {:<9} {:<24} 成功率 {}（7d {}）错误率 {} 首Token {} {}".format(
            health_label(a["health"]), a.get("platform") or "", str(a.get("group_name") or "-"),
            str(a.get("model") or "-"), pct(a["success"]), pct(a.get("long_success")),
            pct(a["error"]), ms(a["ttft"]), tag)
    return "    [{}] {:<8} {:<24} 模型 {:<22} 可用率 {} 延迟 {}ms status={} {}".format(
        health_label(a["health"]), a.get("platform") or "", str(a["name"] or "-"),
        str(a["model"] or "-"), "{:.1f}%".format(a["avail"]), a["latency"], a["status"], tag)


def render_site(site, groups, result):
    lines = []
    lines.append("【{}】{}  接口 {}   站点总体：{}".format(
        site["name"], SITE_URL.get(site["key"], ""), site["api"], result["severity"]))
    byp = {}
    for g in groups:
        byp.setdefault(g["platform"] or "-", []).append(g)
    all_keys = [k for g in groups for k in g["keys"]]
    used_keys = [k for k in all_keys if k["status"] == "active" and k["last_used"]]
    lines.append("  我的密钥分组：{} 个 / {} 个平台（密钥 {} 把，其中 {} 把近期有使用）".format(
        len(groups), len(byp), len(all_keys), len(used_keys)))
    for plat, gs in sorted(byp.items()):
        lines.append("    【{}】".format(plat))
        for g in gs:
            rate = "-" if g["rate"] is None else "×{}".format(g["rate"])
            keys = "、".join("{}({})".format(k["name"], short_time(k["last_used"])) for k in g["keys"])
            lines.append("      {:<28} id={:<5} 倍率 {:<7} ← {}".format(str(g["name"]), g["id"], rate, keys))

    if site["api"] == "v2":
        lines.append("  整体窗口：")
        lines.append("    {:<6} {:<9} {:<9} {:<22} {:<9} {:<8}".format("窗口", "成功率", "错误率", "首Token P50/AVG/P90", "缓存率", "健康"))
        for x in result["summary"]:
            lines.append("    {:<6} {:<9} {:<9} {:<22} {:<9} {:<8}".format(
                x["range"], pct(x["success"]), pct(x["error"]),
                "{}/{}/{}".format(ms(x["p50"]), ms(x["avg"]), ms(x["p90"])),
                pct(x["cache"]), health_label(x["health"])))

    mine, others = [], []
    for a in result["anomalies"]:
        g = match_group(a.get("group_name") or a.get("name") or "", groups, a.get("group_id"))
        (mine if g else others).append((a, g))

    my_sev = "CRITICAL" if any(a["health"] in ("critical", "error") for a, _ in mine) else ("WARNING" if mine else "OK")
    lines.append("  我的密钥分组状态：{}".format(my_sev))
    lines.append("  命中我密钥分组的异常（{} 条）：".format(len(mine)))
    if not mine:
        lines.append("    无")
    for a, g in mine:
        tag = "[我的组 {} id={} / 密钥 {}]".format(
            g["name"], g["id"], "、".join(k["name"] for k in g["keys"]))
        lines.append(anomaly_line(site, a, tag))

    if others:
        lines.append("  其他异常（不属于我的密钥分组，仅供参考，{} 条）：".format(len(others)))
        for a, _ in others:
            lines.append(anomaly_line(site, a, "[非我的密钥分组]"))

    mon_names = [norm(m[0]) for m in result["monitored_groups"] if m[0]]
    mon_ids = {str(m[1]) for m in result["monitored_groups"] if m[1] is not None} if site["api"] == "v2" else set()
    uncovered = []
    for g in groups:
        gn = norm(g["name"])
        covered = str(g["id"]) in mon_ids or any(gn and (gn in n or n in gn) for n in mon_names)
        if not covered:
            uncovered.append(g)
    if uncovered:
        lines.append("  我的密钥分组但无监控覆盖（{} 个）：{}".format(
            len(uncovered), "、".join("{} (id={})".format(g["name"], g["id"]) for g in uncovered)))

    usage = result.get("usage")
    if usage:
        if usage.get("_error"):
            lines.append("  实际调用日志(/usage)：读取失败 {}".format(usage["_error"]))
        else:
            st = usage.get("stats") or {}
            lines.append("  实际调用日志(/usage)：近 {} 天抓到 {} 条（仅成功计费请求，key 不落明文）".format(
                usage.get("days"), usage.get("fetched")))
            w = usage.get("window") or {}
            if w:
                lines.append("    本窗口({} 起) {} 条：计价 ${:.4f} / 实际成本 ${:.6f} / 平均 {}ms".format(
                    usage.get("start_date"), w.get("requests", 0),
                    w.get("total_cost") or 0, w.get("actual_cost") or 0,
                    round(w.get("avg_duration_ms") or 0)))
            if st:
                lines.append("    账户全量累计(/stats 不支持日期筛选)：请求 {} 次 / 计价 ${:.4f} / 实际成本 ${:.6f} / 平均 {}ms".format(
                    st.get("total_requests", "-"),
                    st.get("total_cost") or 0, st.get("total_actual_cost") or 0,
                    round(st.get("average_duration_ms") or 0)))
                for ep in st.get("endpoints") or []:
                    lines.append("      {:<24} {} 次  ${:.6f}（实际 ${:.6f}）".format(
                        str(ep.get("endpoint")), ep.get("requests"),
                        ep.get("cost") or 0, ep.get("actual_cost") or 0))
            lines.append("    按密钥（真实计费倍率/费用，{:<4} {:<10} {:<11} {:<7} {:<9} {:<12} {:<12}".format(
                "次数", "密钥", "分组", "倍率", "计价$", "实际成本$", "最近调用"))
            for row in sorted(usage.get("by_key", {}).values(),
                              key=lambda x: -(x.get("actual_cost") or 0)):
                rate = row.get("rate")
                rate_s = "-" if rate is None else ("×{}".format(rate) if isinstance(rate, (int, float)) else str(rate))
                lines.append("      {:<4} {:<10} {:<11} {:<7} {:<9.6f} {:<12.7f} {}".format(
                    row.get("calls"), str(row.get("key_name") or "-")[:10],
                    str(row.get("group_name") or "-")[:11], rate_s,
                    row.get("total_cost") or 0, row.get("actual_cost") or 0,
                    short_time(row.get("last_at"))))
            lines.append("    最近实际调用：")
            for r in usage.get("recent") or []:
                rate = r.get("rate")
                rate_s = "-" if rate is None else "×{}".format(rate)
                lines.append("      {} {:<20} {:<26} {:<10} 倍率 {} 耗时 {}ms 计价 ${:.6f} 实际 ${:.7f} ua={}".format(
                    short_time(r.get("at")), str(r.get("model") or "-")[:20],
                    str(r.get("group") or "-")[:26], str(r.get("key_name") or "-")[:10],
                    rate_s, r.get("duration_ms"), r.get("total_cost") or 0,
                    r.get("actual_cost") or 0, r.get("user_agent") or "-"))
    return "\n".join(lines)


RATE_HISTORY = paths.cfg_path("rate_history.json")
MODEL_PRICE_CACHE = paths.cfg_path("model_prices.json")
ROUTE_CONFIG = paths.cfg_path("route_config.json")


def _safe_float(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def load_rate_history():
    """读组倍率历史快照（private/，不上传）。"""
    try:
        with open(RATE_HISTORY, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_rate_history(doc):
    tmp = RATE_HISTORY + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    os.replace(tmp, RATE_HISTORY)


def seed_rate_history():
    """首次运行：用已有 model_prices.json 里的组倍率当基线，这样第一次就能报出真实变动。"""
    try:
        with open(MODEL_PRICE_CACHE, encoding="utf-8") as f:
            snap = json.load(f)
    except (OSError, ValueError):
        snap = {}
    groups = {}
    for site_key, rows in (snap.get("groups") or {}).items():
        for r in rows:
            gid, rate = r.get("id"), _safe_float(r.get("rate_multiplier"))
            if gid is None or rate is None:
                continue
            groups["{}:{}".format(site_key, gid)] = {
                "site": site_key, "id": gid, "name": r.get("name"),
                "platform": r.get("platform"), "rate": rate, "min_rate": rate,
                "seen_at": snap.get("fetched_at"),
            }
    doc = {"updated_at": snap.get("fetched_at"),
           "seeded_from": "model_prices.json", "groups": groups}
    save_rate_history(doc)
    return doc


def diff_group_rates(site_key, groups, hist):
    """对比本次 /keys 的组倍率与历史快照，写回变动到 hist（不写盘）。

    只标记倍率变化，不动 severity / anomalies —— 站点调价不是故障，避免误报。
    """
    prev = hist.setdefault("groups", {})
    changes = []
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for g in groups:
        gid, rate = g.get("id"), g.get("rate")
        if gid is None:
            continue
        new = _safe_float(rate)
        if new is None:
            continue
        key = "{}:{}".format(site_key, gid)
        old_rec = prev.get(key) or {}
        old = _safe_float(old_rec.get("rate"))
        plat = g.get("platform")
        vals = [_safe_float(x.get("rate")) for x in groups if x.get("platform") == plat]
        vals = [v for v in vals if v is not None]
        plat_min = min(vals) if vals else None
        if old is not None and abs(new - old) > 1e-9:
            delta = new - old
            hist_min = _safe_float(old_rec.get("min_rate"))
            to_lowest = delta < 0 and (
                (plat_min is not None and abs(new - plat_min) < 1e-9)
                or (hist_min is not None and new < hist_min)
            )
            changes.append({
                "site": site_key, "id": gid, "group": g.get("name"), "platform": plat,
                "old": old, "new": new, "delta": delta,
                "pct": (delta / old * 100) if old else 0,
                "direction": "down" if delta < 0 else "up",
                "to_lowest": bool(to_lowest), "at": now,
            })
        hist_min = _safe_float(old_rec.get("min_rate"))
        old_rec.update({
            "site": site_key, "id": gid, "name": g.get("name"), "platform": plat,
            "rate": new, "min_rate": min(hist_min, new) if hist_min is not None else new,
            "seen_at": now,
        })
        prev[key] = old_rec
    hist["updated_at"] = now
    return changes


def sync_ladder_rates(hist):
    """把站点实时倍率同步回 route_config.json 的切换档位。

    匹配规则：分组名(去首尾空白) + 平台 完全一致才认；同名多站取 seen_at 最新的一条。
    只更新档位的 rate 与 label 末尾的倍率数字；key/url/pinned/locked 一概不动。
    写前备份 route_config.json.bak.<时间戳>，原子替换，返回变更清单。
    """
    by_name = {}
    for rec in (hist.get("groups") or {}).values():
        name = str(rec.get("name") or "").strip()
        plat = rec.get("platform")
        rate = _safe_float(rec.get("rate"))
        if not name or not plat or rate is None:
            continue
        k = (plat, name)
        prev = by_name.get(k)
        if prev is None or str(rec.get("seen_at") or "") > str(prev.get("seen_at") or ""):
            by_name[k] = rec

    try:
        with open(ROUTE_CONFIG, encoding="utf-8") as f:
            raw = f.read()
        cfg = json.loads(raw)
    except (OSError, ValueError):
        return []

    synced = []
    import re
    for plat, ladder in (cfg.get("platforms") or {}).items():
        if not isinstance(ladder, list):
            continue
        for tier in ladder:
            name = str(tier.get("group") or "").strip()
            rec = by_name.get((plat, name))
            if not rec:
                continue
            new = _safe_float(rec.get("rate"))
            old = _safe_float(tier.get("rate"))
            if new is None or old is None or abs(new - old) < 1e-9:
                continue
            tier["rate"] = new
            label = tier.get("label")
            if isinstance(label, str):
                tier["label"] = re.sub(r"[\d.]+x\s*$", "{}x".format(new), label)
            synced.append({"platform": plat, "group": name,
                           "old": old, "new": new, "label": tier.get("label")})
    if not synced:
        return []

    backup = "{}.bak.{}".format(ROUTE_CONFIG, datetime.now().strftime("%Y%m%d_%H%M%S"))
    with open(backup, "w", encoding="utf-8") as f:
        f.write(raw)
    tmp = ROUTE_CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, ROUTE_CONFIG)
    return synced


def check_all(short="90m", long="7d", timeout=30, only=None):
    accounts = load_accounts()
    hist = load_rate_history()
    if not hist.get("groups"):
        hist = seed_rate_history()
    out = {"checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "sites": {},
           # 按密钥值索引它绑定的分组（供「中转站源」按 key 反查真实组名/倍率/平台）
           # 独立字段、不并入 groups，避免 render_site 把 key 写进报告
           "key_index": {}}
    for site in SITES:
        if only and site["key"] != only:
            continue
        cfg = accounts[site["key"]]
        token = login(cfg, timeout)
        base = cfg["base_url"]
        groups = get_my_key_groups(base, token, timeout)
        result = v2_check(base, token, short, long, timeout) if site["api"] == "v2" else v1_check(base, token, timeout)
        result["groups"] = groups
        # key -> 真实分组索引：{key: {site, group, platform, rate, url}}
        for grp in groups:
            for krow in (grp.get("keys") or []):
                kv = str(krow.get("key") or "").strip()
                if kv:
                    out["key_index"][kv] = {
                        "site": site["key"], "group": grp.get("name"),
                        "platform": grp.get("platform"), "rate": grp.get("rate"),
                        "url": base.rstrip("/") + "/v1",
                    }
        result["rate_changes"] = diff_group_rates(site["key"], groups, hist)
        # 实际调用日志：只对抽奖站抓（用户指定 lottery.example.com/usage）；失败不影响主监控
        if site["key"] == "lottery":
            try:
                result["usage"] = usage_check(base, token, timeout)
            except Exception as exc:
                result["usage"] = {"_error": str(exc)[:200]}
        out["sites"][site["key"]] = result
    out["rate_changes"] = [c for r in out["sites"].values() for c in (r.get("rate_changes") or [])]
    out["rate_changes"].sort(key=lambda c: (not c["to_lowest"], c["pct"]))
    hist["last_changes"] = out["rate_changes"]
    hist["last_checked_at"] = out["checked_at"]
    save_rate_history(hist)
    # 站点当前倍率同步回切换档位（只改能精确匹配的组；失败不影响检测结果）
    try:
        out["ladder_synced"] = sync_ladder_rates(hist)
        hist["last_ladder_sync"] = out["ladder_synced"]
        save_rate_history(hist)
    except Exception as exc:
        out["ladder_synced"] = []
        out["ladder_sync_error"] = str(exc)[:200]
    out["severity"] = "CRITICAL" if any(r["severity"] == "CRITICAL" for r in out["sites"].values()) else (
        "WARNING" if any(r["severity"] == "WARNING" for r in out["sites"].values()) else "OK")
    return out


def render_all(data):
    lines = ["=" * 78, "双站渠道检测    检测时间：{}    总体：{}".format(data["checked_at"], data["severity"]), "=" * 78, ""]
    for site in SITES:
        if site["key"] not in data["sites"]:
            continue
        r = data["sites"][site["key"]]
        lines.append(render_site(site, r["groups"], r))
        lines.append("")
    return "\n".join(lines)


def toast(title, body):
    def run():
        ctypes.windll.user32.MessageBoxW(0, body, title, 0x40)
    threading.Thread(target=run, daemon=True).start()


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def signature(data):
    """通知签名只看命中我密钥分组的异常，避免别人的组抖动也弹窗。"""
    sig = []
    for key, r in data["sites"].items():
        groups = r.get("groups") or []
        mine = [a for a in r["anomalies"] if match_group(
            a.get("group_name") or a.get("name") or "", groups, a.get("group_id"))]
        sev = "CRITICAL" if any(a["health"] in ("critical", "error") for a in mine) else ("WARNING" if mine else "OK")
        sig.append(key + ":" + sev)
        for a in mine:
            sig.append("{}/{}/{}".format(a.get("group_name") or a.get("name"), a.get("model"), a["health"]))
    return "|".join(sig)


def main():
    global SITE_URL
    accounts = load_accounts()
    SITE_URL = {k: accounts[k]["base_url"] for k in ("checkin", "lottery")}

    ap = argparse.ArgumentParser(description="双站渠道状态检测 + 我实际使用的密钥分组对应")
    ap.add_argument("--short", default="90m", help="短窗口，默认 90m（仅 v2 站）")
    ap.add_argument("--long", default="7d", help="长窗口，默认 7d（仅 v2 站）")
    ap.add_argument("--site", choices=["checkin", "lottery"], help="只测一站")
    ap.add_argument("--watch", action="store_true", help="常驻巡检")
    ap.add_argument("--interval", type=int, default=300, help="巡检间隔秒")
    ap.add_argument("--notify", action="store_true", help="异常状态变化时弹窗（无提示音）")
    ap.add_argument("--out", default="", help="报告输出路径")
    args = ap.parse_args()

    def one_round():
        data = check_all(args.short, args.long, only=args.site)
        text = render_all(data)
        print(text)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                f.write(text + "\n")
        if args.notify and data["severity"] != "OK":
            st = load_state(); sig = signature(data)
            if st.get("last_signature") != sig:
                st.update(last_signature=sig, last_check=data["checked_at"])
                save_state(st)
                toast("渠道异常：{}".format(data["severity"]), text[:1800])
        return data

    if not args.watch:
        one_round()
        return 0

    print("双站渠道巡检启动：每 {} 秒检测一次，Ctrl+C 退出".format(args.interval))
    while True:
        try:
            one_round()
        except Exception as exc:
            print("[{}] 检测失败：{}".format(datetime.now().strftime("%H:%M:%S"), exc))
        time.sleep(max(30, args.interval))


if __name__ == "__main__":
    sys.exit(main())
