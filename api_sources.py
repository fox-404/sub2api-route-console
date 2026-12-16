#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""API 中转站源：集中保存站点地址 + Key，供自定义实测 / 渠道检测 / 切换档位使用。

安全约定：
- 真实凭据只写 private/api_sources.json（已 gitignore），公开仓库只有 *.example.json。
- 界面列表只显示脱敏 Key；日志不打印完整 Key。
"""
import json
import os
import time
from urllib import error, request

import paths

SOURCES = paths.cfg_path("api_sources.json")
PLATFORMS = ("openai", "anthropic", "deepseek")


def load_sources():
    """返回 {"default": 名称或空, "sources": [源字典, ...]}，文件缺失时返回空。

    示例文件只作格式模板，绝不当成真实源加载（否则占位源会混进切换档位）。
    """
    if str(SOURCES).endswith(".example.json"):
        return {"default": "", "sources": []}
    try:
        with open(SOURCES, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        doc = {}
    items = doc.get("sources") or []
    return {
        "default": doc.get("default") or "",
        "sources": [dict(x) for x in items if isinstance(x, dict)],
    }


def save_sources(doc):
    """原子写回，目录不存在时创建。"""
    directory = os.path.dirname(SOURCES)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = SOURCES + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SOURCES)


def import_keys_from_accounts(accounts, timeout=30):
    """登录每个站点读 /keys，把每把 key 按其绑定分组生成/更新为中转站源。

    只读登录 + /keys，不发任何 chat 请求。按完整 key 去重：已存在的 key 只更新
    站点真实的 group/rate/platform/url，保留用户改过的 name 和默认源设置。
    返回 {"added": [name..], "updated": [name..], "errors": [str..], "total": n}。
    """
    import channel_check as cc

    doc = load_sources()
    existing = {}
    for src in (doc.get("sources") or []):
        kv = str(src.get("key") or "").strip()
        if kv:
            existing[kv] = src
    used_names = {str(s.get("name") or "") for s in (doc.get("sources") or [])}
    added, updated, errors = [], [], []

    for site, cfg in (accounts or {}).items():
        if not isinstance(cfg, dict) or not cfg.get("base_url"):
            continue  # 跳过 _说明 / options 等非站点条目
        base = str(cfg["base_url"]).rstrip("/")
        url = base + "/v1"
        try:
            token = cc.login(cfg, timeout)
            groups = cc.get_my_key_groups(base, token, timeout)
        except Exception as exc:
            errors.append("{}: {}".format(site, str(exc)[:100]))
            continue
        for g in groups:
            gname = str(g.get("name") or "").strip()
            platform = str(g.get("platform") or "").strip().lower()
            if platform not in PLATFORMS:
                platform = guess_platform({"name": gname})
            raw_rate = g.get("rate")
            try:
                rate = float(raw_rate) if raw_rate not in (None, "") else None
            except (TypeError, ValueError):
                rate = None
            for k in (g.get("keys") or []):
                kv = str(k.get("key") or "").strip()
                if not kv:
                    continue
                kname = str(k.get("name") or "").strip() or gname or "key"
                src = existing.get(kv)
                if src is not None:
                    changed = False
                    for field, val in (("group", gname), ("platform", platform),
                                       ("rate", rate), ("url", url), ("site", site)):
                        if val is not None and src.get(field) != val:
                            src[field] = val
                            changed = True
                    if changed:
                        updated.append("{}/{}".format(site, kname))
                else:
                    base_name = "{}/{}".format(site, kname)
                    name = base_name
                    n = 2
                    while name in used_names:
                        name = "{}({})".format(base_name, n)
                        n += 1
                    new = {"name": name, "platform": platform, "url": url,
                           "key": kv, "rate": rate, "group": gname, "site": site}
                    doc.setdefault("sources", []).append(new)
                    existing[kv] = new
                    used_names.add(name)
                    added.append(name)

    if added or updated:
        save_sources(doc)
    return {"added": added, "updated": updated, "errors": errors,
            "total": len(existing)}


def mask_key(key):
    s = str(key or "")
    if not s:
        return "-"
    if len(s) <= 12:
        return "*" * len(s)
    return s[:9] + "…" + s[-4:]


def find_by_name(doc, name):
    for src in (doc.get("sources") or []):
        if src.get("name") == name:
            return src
    return None


def default_source(doc=None):
    doc = doc if doc is not None else load_sources()
    name = doc.get("default") or ""
    return find_by_name(doc, name) if name else None


def guess_platform(src):
    p = str(src.get("platform") or "").strip().lower()
    if p in PLATFORMS:
        return p
    hay = (str(src.get("name") or "") + " " + str(src.get("url") or "")).lower()
    if "claude" in hay or "kiro" in hay or "anthropic" in hay:
        return "anthropic"
    if "deepseek" in hay or "国模" in hay:
        return "deepseek"
    return "openai"


def to_tier(src, cfg=None, key_index=None):
    """把已保存的源转换成切换档位。

    优先级（关键）：
    1) key_index（刷新检测时从 /keys 读到的 key→分组映射）：按 key 精确反查，
       用站点真实组名 / 倍率 / 平台 / 站点地址 —— 这才是"不同 key 对应不同分组"的本意。
    2) route_config 里同 key 的既有档位（离线时兜底倍率）。
    3) 手填字段（仅当上面都没有）。
    """
    key = str(src.get("key") or "").strip()
    resolved = (key_index or {}).get(key) if key_index else None
    platform = guess_platform(src)
    name = str(src.get("name") or "未命名源")
    rate = src.get("rate")
    url = src.get("url") or ""
    # 自动读取时已把站点真实分组写进源，作为无 key_index 时的兜底（不再退化成「源/名称」）
    group = str(src.get("group") or "").strip() or None
    source = "saved" if group else "manual"

    if resolved:
        group = resolved.get("group") or None
        platform = resolved.get("platform") or platform
        rate = resolved.get("rate") if resolved.get("rate") is not None else rate
        url = resolved.get("url") or url
        source = "keys"
    elif cfg and key:
        for plat, ladder in (cfg.get("platforms") or {}).items():
            for tier in ladder:
                if tier.get("key") == key:
                    platform = plat
                    group = tier.get("group") or tier.get("label")
                    rate = tier.get("rate") if tier.get("rate") is not None else rate
                    url = tier.get("url") or url
                    source = "cfg"
                    break
            if source == "cfg":
                break

    try:
        rate = float(rate) if rate not in (None, "") else 0.0
    except (TypeError, ValueError):
        rate = 0.0
    # 档位显示真实分组名；反查不到才退化成「源/名称」
    group = group or ("源/" + name)
    return {
        "key": key,
        "url": url,
        "platform": platform,
        "rate": rate,
        "group": group,
        "label": group,
        "_source": True,
        "_source_name": name,
        "_resolved_by": source,
    }


def probe_source(src, timeout=15):
    """只读探测：GET {base}/models 看 key 是否有效、可见多少模型。不发 chat 请求。"""
    url = str(src.get("url") or "").strip().rstrip("/")
    key = str(src.get("key") or "").strip()
    if not url.startswith("http"):
        return {"ok": False, "status": 0, "sec": 0, "models": 0, "error": "地址为空或不是 http(s)"}
    if not key:
        return {"ok": False, "status": 0, "sec": 0, "models": 0, "error": "Key 为空"}
    target = url if url.endswith("/models") else url + "/models"
    req = request.Request(target, headers={
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
        "User-Agent": "OpenAI/Python 1.55.3",
    })
    t0 = time.time()
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(300000).decode("utf-8", "ignore")
            status = resp.status
        data = json.loads(raw) if raw.lstrip().startswith("{") else {}
        models = data.get("data") or []
        return {"ok": True, "status": status, "sec": round(time.time() - t0, 2),
                "models": len(models), "error": ""}
    except error.HTTPError as exc:
        body = exc.read(500).decode("utf-8", "ignore")
        return {"ok": False, "status": exc.code, "sec": round(time.time() - t0, 2),
                "models": 0, "error": body[:120] or str(exc)[:120]}
    except Exception as exc:
        return {"ok": False, "status": 0, "sec": round(time.time() - t0, 2),
                "models": 0, "error": str(exc)[:160]}
