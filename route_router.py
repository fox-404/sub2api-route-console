#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按三路信号改 models.json 的路由（key/url），不自建代理网关、不自己发请求。

数据流：channel_monitor.run_round() 里 cc.check_all() 拿到 data（含 rate_matrix），
        本模块读 data 的成功率 + 费率表 + 实测失败记录 → 决策 → 原子写回
        ~/.workbuddy/models.json。/usage 实际调用日志只进监控报告展示。

三路信号优先级（高 → 低）：
  1. 实测失败（live_test_results.json 里 ok=false）：最高优先。
     当前档实测失败 → 忽略监控成功率强制升档；候选档实测失败 → 一律排除；
     地板档实测失败 → 不切回。日志空缺时不产生任何影响，按下一级信号走。
  2. 监控成功率：成功率 < switch_below(0.5) 升档；>= recover_at(0.9) 且非地板档
     切回地板档（地板档要 >= 0.5）。监控无覆盖的条目不动。
  3. 费率表成本：动态读监控 data 里 groups[].fee（来自两站 /api/v1/keys 接口的
     rate_multiplier 与单价字段，由 channel_check 每轮拉取），不再读静态 md 快照。
     综合成本 = 单价 × 倍率（图片/视频单价剔除，无单价时因子=1），候选/地板档按成本从低到高选。

其他规则：锁定 key（grok / ds最低档）完全不动；同倍率档之间不互切（只认「更贵」）。

费率来源是本轮监控已拉取的接口数据，本模块本身不发任何网络请求。
"""
import paths
import json
import os
import re
import shutil
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CFG = paths.cfg_path("route_config.json")
MODELS = paths.models_path()
LOG = paths.cfg_path("route.log")
STATE = paths.cfg_path("route_state.json")
LIVE_TEST = paths.cfg_path("live_test_results.json")


def rlog(msg):
    line = "{} {}\n".format(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line)
    print("[route] " + line.strip())


def load_config():
    with open(CFG, encoding="utf-8") as f:
        return json.load(f)


def load_models():
    with open(MODELS, encoding="utf-8") as f:
        return json.load(f)


# WorkBuddy 列表排序：每个等级「当前可用的最强型号」依次置顶，其余按「家族 → 等级 → 版本（新的在前）」排列
# 顺序即 astro → 6.2sol → 6.1terra，其余老版本一律排在这三个之后
_MODEL_FRONT = ("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra")
_FAMILY_ORDER = {"gpt": 0, "claude": 1, "deepseek": 2, "grok": 3, "glm": 4, "kimi": 5, "codex": 6}
_GPT_TIERS = {"astra": 0, "sol": 1, "terra": 2}
_CLAUDE_TIERS = {"fable": 0, "opus": 1, "sonnet": 2, "haiku": 3}


def _model_front_rank(model):
    """WorkBuddy 列表排序。

    先把「当前可用的最强型号」依次置顶：gpt-6.3-astra → gpt-6.2-sol → gpt-6.1-terra。
    其余一律排在这三个之后，再按家族（gpt→claude→deepseek→grok→glm→kimi→codex）
    分组，家族内按等级（GPT：astra→sol→terra；Claude：fable→opus→sonnet→haiku）分组，
    同一等级内版本号越高越靠前（新在前、老在后）。未识别模型排各家族之后。
    """
    mid = str(model.get("id") or "").strip().lower()
    if mid in _MODEL_FRONT:
        return (0, _MODEL_FRONT.index(mid), 0, (0, 0, 0), 0)

    fam, tier, ver = "other", "", ()
    m = re.match(r"^gpt[-_ ]?v?(\d+(?:[.\-]\d+)*)(?:[-_ ]+([a-z]+))?", mid)
    if m:
        fam = "gpt"
        ver = tuple(int(x) for x in re.split(r"[.\-]", m.group(1)) if x.isdigit())
        tier = (m.group(2) or "").lower()
    else:
        m = re.match(r"^(?:claude[-_ ]*)?(fable|opus|sonnet|haiku)[-_ ]?(\d+(?:[.\-]\d+)*)", mid)
        if m:
            fam = "claude"
            tier = m.group(1)
            ver = tuple(int(x) for x in re.split(r"[.\-]", m.group(2)) if x.isdigit())
        else:
            for f in ("deepseek", "grok", "glm", "kimi", "codex"):
                if mid.startswith(f):
                    fam = f
                    mv = re.search(r"(\d+(?:[.\-]\d+)*)", mid)
                    if mv:
                        ver = tuple(int(x) for x in re.split(r"[.\-]", mv.group(1)) if x.isdigit())
                    break

    tiers = _GPT_TIERS if fam == "gpt" else (_CLAUDE_TIERS if fam == "claude" else {})
    tier_rank = tiers.get(tier, len(tiers) + 1 if tiers else 0)
    v3 = (tuple(ver[:3]) + (0, 0, 0))[:3]
    return (1, _FAMILY_ORDER.get(fam, 99), tier_rank, tuple(-x for x in v3), 0)


def save_models(models):
    """原子写回，先备份一份带时间戳；6.3astra→6.2sol→6.1terra 置顶，其余老版本在后。"""
    models = sorted(models, key=_model_front_rank)
    bak = MODELS + ".bak." + datetime.now().strftime("%Y%m%d_%H%M%S")
    shutil.copy2(MODELS, bak)
    tmp = MODELS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(models, f, ensure_ascii=False, indent=2)
    os.replace(tmp, MODELS)
    return os.path.basename(bak)


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def norm(s):
    return re.sub(r"[\s\-_（）()《》【】\[\]·/、,，.]+", "", str(s or "")).lower()


def build_success_index(data):
    """把监控 data 里的 rate_matrix 汇成 {(平台,分组,模型): 成功率}。只读。"""
    idx = {}
    for _site, result in (data.get("sites") or {}).items():
        for row in result.get("rate_matrix") or []:
            key = (norm(row.get("platform")), norm(row.get("group_name")), norm(row.get("model")))
            s = row.get("success")
            if s is None:
                continue
            s = float(s)
            # 同名键取更差的成功率，保守判定
            if key not in idx or s < idx[key]:
                idx[key] = s
    return idx


def success_of(idx, platform, group, model):
    """精确查；查不到则尝试仅按分组取该组最差值（模型名对不上时的兜底）。"""
    k = (norm(platform), norm(group), norm(model))
    if k in idx:
        return idx[k]
    group_vals = [v for (p, g, _m), v in idx.items() if p == norm(platform) and g == norm(group)]
    return min(group_vals) if group_vals else None


# 单价字段中文标签（与 channel_check.fetch_group_info 同源，来自 /keys 的 group 定价字段）
PRICE_LABELS = {
    "image_price_1k": "图片1k", "image_price_2k": "图片2k", "image_price_4k": "图片4k",
    "video_price_480p": "视频480p", "video_price_720p": "视频720p", "video_price_1080p": "视频1080p",
    "web_search_price_per_call": "搜索每次", "search_price_per_1k": "搜索每1k",
    "audio_realtime_price_per_min": "音频实时每分钟",
    "audio_tts_price_per_million_chars": "音频TTS每百万字",
    "audio_stt_price_per_hour": "音频STT每小时",
}


def load_fee_table(data):
    """从监控 data 里的 groups[].fee（接口 /api/v1/keys 实时数据）构建费率表。

    channel_check.get_my_key_groups() 每轮已登录并读取 /keys，把分组的 rate_multiplier
    与各单价字段放进 fee；这里直接消费，不再读 channel-groups-fees.md 静态快照。
    返回 {规范组名: {rate, prices, fee_text}}；无 data/字段时返回空表（回退 route_config 的 rate）。
    """
    out = {}
    for site_key, result in (data.get("sites") or {}).items():
        for g in result.get("groups") or []:
            fee = g.get("fee") or {}
            rate = fee.get("rate", g.get("rate"))
            if rate in (None, ""):
                continue
            try:
                rate = float(rate)
            except (ValueError, TypeError):
                continue
            name = g.get("name") or "-"
            prices = {label: fee[pk] for pk, label in PRICE_LABELS.items() if pk in fee}
            out[norm(name)] = {
                "group": name, "platform": g.get("platform"), "site": site_key,
                "rate": rate, "prices": prices,
                "fee_text": "；".join("{}={}".format(l, v) for l, v in prices.items()) or "按倍率计费",
            }
    return out


def fee_factor(fee_row, prices=None):
    """费用因子：供 单价×倍率 比较。

    图片、视频都是单独计费项，全部剔除，不参与文本路由的成本比较。
    剩余单价（搜索/音频等，当前费率表未出现）取最大值；无则返回 1.0，
    即成本只由倍率决定。
    """
    src = prices if prices is not None else (fee_row or {}).get("prices") or {}
    vals = [v for name, v in src.items()
            if isinstance(v, (int, float))
            and "图片" not in str(name) and "视频" not in str(name)]
    return max(vals) if vals else 1.0


def load_live_failures():
    """读实测调用测试结果，返回失败集合 {(规范组名, 规范模型): 错误摘要}。

    只认 ok=false 的条目；ok=true / 无记录都视为"没有否决证据"，按监控走。
    日志大多空缺时本集合为空，不影响原有监控决策。文件缺失返回空集合。
    """
    out = {}
    try:
        with open(LIVE_TEST, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return out
    for r in d.get("results") or []:
        if r.get("ok") is False:
            out[(norm(r.get("group")), norm(r.get("model")))] = str(
                r.get("error") or ("HTTP {}".format(r.get("status")) if r.get("status") else "实测失败"))[:120]
    return out


def live_failure(failures, group, model):
    k = (norm(group), norm(model))
    return failures.get(k)


def platform_of(key, cfg):
    return cfg.get("key_platform", {}).get(key)


def ladder_of(platform, cfg):
    return sorted(cfg.get("platforms", {}).get(platform, []), key=lambda x: x["rate"])


def find_tier_idx(ladder, key):
    for i, t in enumerate(ladder):
        if t["key"] == key:
            return i
    return None


def decide(models, data, cfg, idx, fee_table=None, failures=None):
    """产出变更计划列表，不改入参。

    三路信号，优先级：实测失败 > 监控成功率 > 费率表成本。
      - 实测失败(live_test_results.json ok=false)：最高优先，否决该档，触发切换，
        且候选档若也有实测失败一律排除。日志空缺时不影响判断。
      - 监控成功率：无实测失败时按最近一次成功率判断（低切高回）。
      - 费率表成本：候选/地板档按"单价×倍率"从低到高比较（动态读接口 /keys 的 group 定价字段）。
    usage 实际调用日志只进报告展示，不参与决策。
    """
    plans = []
    sw = float(cfg["switch_below"])
    stable = float(cfg["stable_at"])
    rec = float(cfg["recover_at"])
    locked = set(cfg.get("locked_keys", []))
    pinned = set(cfg.get("pinned_model_ids", []))
    fee_table = fee_table or {}
    failures = failures or {}

    for m in models:
        if m.get("id") in pinned:
            continue  # 人工静态指定的模型，监控不自动改档
        key = m.get("apiKey")
        if key in locked:
            continue
        platform = platform_of(key, cfg)
        if not platform:
            continue
        ladder = ladder_of(platform, cfg)
        cur = find_tier_idx(ladder, key)
        if cur is None:
            continue
        model_id = m.get("id")
        cur_tier = ladder[cur]
        s_cur = success_of(idx, platform, cur_tier["group"], model_id)
        live_cur = live_failure(failures, cur_tier["group"], model_id)

        # 综合成本 = 费率表单价 × 倍率；费率表无该组时用 route_config 的 rate，因子=1
        def cost_of(t):
            fr = fee_table.get(norm(t["group"]))
            rate = fr["rate"] if fr else t["rate"]
            return fee_factor(fr) * rate

        # 地板档（成本最低）：同倍率里先排除实测失败，再按成功率、成本排序
        floor_rate = ladder[0]["rate"]
        same_floor = [t for t in ladder if t["rate"] == floor_rate]
        def floor_score(t):
            bad = live_failure(failures, t["group"], model_id) is not None
            s = success_of(idx, platform, t["group"], model_id)
            return (0 if bad else 1, -999 if s is None else s, -cost_of(t))
        floor_tier = max(same_floor, key=floor_score)

        target = None
        reason = ""
        # 升档候选：实测失败否决；达标用监控；同档按综合成本从低到高
        def pick_ups():
            ups = [t for t in ladder if t["rate"] > cur_tier["rate"]]
            cands = []
            for t in ups:
                if live_failure(failures, t["group"], model_id):
                    continue
                s = success_of(idx, platform, t["group"], model_id)
                if s is None or s < stable:
                    continue
                cands.append((cost_of(t), t, s))
            cands.sort(key=lambda x: x[0])
            return cands

        if live_cur:
            # 实测失败优先于监控：无论监控成功率多少，当前档必须切走
            cands = pick_ups()
            if cands:
                target = cands[0][1]
                reason = "实测失败({}) → 忽略监控，升到 {}(综合成本{:.4f}，监控{:.0%})".format(
                    live_cur, target["label"], cands[0][0], cands[0][2])
            else:
                reason = "实测失败({})，但无可用更贵档（实测未失败且监控≥{:.0%}），保持待人工处理".format(
                    live_cur, stable)
        elif s_cur is not None and s_cur < sw:
            cands = pick_ups()
            if cands:
                target = cands[0][1]
                reason = "最近监控成功率 {:.0%}<{:.0%} → 升到 {}(综合成本{:.4f}，监控{:.0%})".format(
                    s_cur, sw, target["label"], cands[0][0], cands[0][2])
            else:
                reason = "最近监控成功率 {:.0%}<{:.0%}，但无更贵且达标({:.0%})且实测未失败的档，保持".format(
                    s_cur, sw, stable)
        elif s_cur is not None and s_cur >= rec and cur_tier["key"] != floor_tier["key"]:
            s_floor = success_of(idx, platform, floor_tier["group"], model_id)
            floor_bad = live_failure(failures, floor_tier["group"], model_id)
            if s_floor is not None and s_floor >= sw and not floor_bad:
                target = floor_tier
                reason = "最近监控成功率恢复到 {:.0%} → 切回地板档 {}(监控{:.0%}，综合成本{:.4f})".format(
                    s_cur, target["label"], s_floor, cost_of(target))
            else:
                why = "实测失败({})".format(floor_bad) if floor_bad else (
                    "成功率 {} 不足".format("未知" if s_floor is None else "{:.0%}".format(s_floor)))
                reason = "当前 {:.0%} 正常，但地板档 {}，暂不切回".format(s_cur, why)
        else:
            reason = "当前 {}({}) 成功率 {}，保持".format(
                cur_tier["label"], "地板" if cur_tier["key"] == floor_tier["key"] else "非地板",
                "未知" if s_cur is None else "{:.0%}".format(s_cur))

        if target and target["key"] != key:
            plans.append({
                "name": m.get("name"), "id": model_id, "platform": platform,
                "from_key": key, "to_key": target["key"],
                "from_url": m.get("url"), "to_url": target["url"],
                "from_label": cur_tier["label"], "to_label": target["label"],
                "reason": reason,
            })
    return plans


def apply(models, plans):
    """按名字定位条目并改 key/url/name 里的倍率标注。返回备份文件名。"""
    by_name = {m.get("name"): m for m in models}
    changed = []
    for p in plans:
        m = by_name.get(p["name"])
        if not m:
            continue
        # 统一把末尾括号标注换成新档 label（现有 name 格式各异，不能靠固定字符串替换）
        new_label = p["to_label"]
        new_name = re.sub(r"（[^（）]*）\s*$", "（{}）".format(new_label), m["name"])
        if new_name == m["name"]:  # 原本无括号标注则追加
            new_name = "{}（{}）".format(m["name"], new_label)
        m["apiKey"] = p["to_key"]
        m["url"] = p["to_url"]
        m["name"] = new_name
        changed.append(p)
    if not changed:
        return None
    return save_models(models)


def run(data, dry_run=False):
    """主入口：读监控 data → 决策 → 写回。dry_run=True 只决策不写。"""
    cfg = load_config()
    models = load_models()
    idx = build_success_index(data)
    fee_table = load_fee_table(data)
    failures = load_live_failures()
    plans = decide(models, data, cfg, idx, fee_table, failures)

    if not plans:
        rlog("路由检查完成：无需调整（监控覆盖 {} 项，费率表 {} 组，实测失败 {} 条）".format(
            len(idx), len(fee_table), len(failures)))
        return []

    for p in plans:
        mk = lambda k: k[:8] + "…" + k[-4:] if k else "-"
        rlog("[{}] {} | {} → {} | key {} → {} | {}".format(
            "DRY" if dry_run else "切换", p["id"], p["from_label"], p["to_label"],
            mk(p["from_key"]), mk(p["to_key"]), p["reason"]))

    if dry_run:
        return plans

    bak = apply(models, plans)
    st = load_state()
    st["last_apply_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    st["last_backup"] = bak
    st["last_plans"] = [{k: v for k, v in p.items() if k != "to_key"} for p in plans]
    save_state(st)
    rlog("已写回 models.json，备份 {}".format(bak))
    return plans
