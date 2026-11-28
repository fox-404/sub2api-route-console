#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地一键拉取：两站 /keys 里我的分组 + 倍率 + 费用信息。

每次运行都重新登录、重新读取，不读旧表格快照。
费用取自分组自身的定价字段（图片/视频/搜索/音频单价、额度上限、峰值倍率），
密钥里的 usage_* / quota_* 是限额计数，不是消费金额，不作为费用展示。

用法：
  python fetch_group_info.py                    # 拉取两站，刷新本地 CSV/MD，并打印
  python fetch_group_info.py --site checkin     # 只拉一站
  python fetch_group_info.py --no-write         # 只打印，不覆盖表格
"""
import argparse
import csv
import os
import sys
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import channel_check as cc

CSV_PATH = os.path.join(BASE_DIR, "channel-groups-fees.csv")
MD_PATH = os.path.join(BASE_DIR, "channel-groups-fees.md")
SITE_BY_KEY = {s["key"]: s for s in cc.SITES}

PRICE_FIELDS = [
    ("图片1k", "image_price_1k"), ("图片2k", "image_price_2k"), ("图片4k", "image_price_4k"),
    ("视频480p", "video_price_480p"), ("视频720p", "video_price_720p"), ("视频1080p", "video_price_1080p"),
    ("搜索每次", "web_search_price_per_call"), ("搜索每1k", "search_price_per_1k"),
    ("音频实时每分钟", "audio_realtime_price_per_min"),
    ("音频TTS每百万字", "audio_tts_price_per_million_chars"),
    ("音频STT每小时", "audio_stt_price_per_hour"),
]
LIMIT_FIELDS = [("日", "daily_limit_usd"), ("周", "weekly_limit_usd"), ("月", "monthly_limit_usd")]

FULL_HEADER = [
    "站点", "平台", "分组名", "分组ID", "倍率", "费用说明",
    "图片1k", "图片2k", "图片4k", "视频480p", "视频720p", "视频1080p",
    "搜索每次", "搜索每1k", "音频实时每分钟", "音频TTS每百万字", "音频STT每小时",
    "日限额USD", "周限额USD", "月限额USD", "峰值倍率",
    "密钥数", "绑定密钥", "密钥状态", "最近使用", "拉取时间",
]
BRIEF_HEADER = ["站点", "平台", "分组名", "分组ID", "倍率", "费用说明", "绑定密钥", "最近使用"]


def fmt(v):
    if v is None or v == "":
        return "-"
    if isinstance(v, (int, float)):
        return "{:g}".format(v)
    return str(v)


def fee_description(g):
    parts = []
    for label, key in PRICE_FIELDS:
        if g.get(key) not in (None, ""):
            parts.append("{}={}".format(label, fmt(g[key])))
    lim = ["{}{}".format(label, fmt(g[key])) for label, key in LIMIT_FIELDS if g.get(key) not in (None, "")]
    if lim:
        parts.append("上限USD(" + "/".join(lim) + ")")
    if g.get("peak_rate_enabled"):
        parts.append("峰值×" + fmt(g.get("peak_rate_multiplier")))
    if g.get("image_rate_independent"):
        parts.append("图片独立计费")
    if g.get("video_rate_independent"):
        parts.append("视频独立计费")
    return "；".join(parts) if parts else "按倍率计费"


def fetch_rows(only=None):
    accounts = cc.load_accounts()
    fetched = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = []
    for site in cc.SITES:
        if only and site["key"] != only:
            continue
        cfg = accounts[site["key"]]
        token = cc.login(cfg, 30)
        # 直接读完整 key 对象，避免摘要丢掉定价字段。
        items = []
        page = 1
        while True:
            d = cc.api_get(cfg["base_url"], token, "/keys", {"page": page, "page_size": 100}, 30)
            batch = d.get("items") or []
            items.extend(batch)
            pages = d.get("pages") or 1
            if page >= pages or not batch:
                break
            page += 1
        merged = {}
        for k in items:
            gid = str(k.get("group_id") or (k.get("group") or {}).get("id"))
            if not gid or gid == "None":
                continue
            row = merged.setdefault(gid, {
                "group": k.get("group") or {}, "keys": [],
            })
            row["keys"].append(k)
        for gid, row in merged.items():
            g = row["group"]
            keys = row["keys"]
            rows.append({
                "站点": site["name"], "平台": g.get("platform") or "-",
                "分组名": g.get("name") or "-", "分组ID": gid,
                "倍率": fmt(g.get("rate_multiplier")), "费用说明": fee_description(g),
                "图片1k": fmt(g.get("image_price_1k")), "图片2k": fmt(g.get("image_price_2k")),
                "图片4k": fmt(g.get("image_price_4k")), "视频480p": fmt(g.get("video_price_480p")),
                "视频720p": fmt(g.get("video_price_720p")), "视频1080p": fmt(g.get("video_price_1080p")),
                "搜索每次": fmt(g.get("web_search_price_per_call")), "搜索每1k": fmt(g.get("search_price_per_1k")),
                "音频实时每分钟": fmt(g.get("audio_realtime_price_per_min")),
                "音频TTS每百万字": fmt(g.get("audio_tts_price_per_million_chars")),
                "音频STT每小时": fmt(g.get("audio_stt_price_per_hour")),
                "日限额USD": fmt(g.get("daily_limit_usd")), "周限额USD": fmt(g.get("weekly_limit_usd")),
                "月限额USD": fmt(g.get("monthly_limit_usd")),
                "峰值倍率": fmt(g.get("peak_rate_multiplier")) if g.get("peak_rate_enabled") else "-",
                "密钥数": len(keys),
                "绑定密钥": "、".join(str(k.get("name") or "-") for k in keys),
                "密钥状态": "/".join(sorted({str(k.get("status") or "-") for k in keys})),
                "最近使用": "/".join(cc.short_time(k.get("last_used_at")) for k in keys),
                "拉取时间": fetched,
            })
    return rows, fetched


def write_csv(rows, path):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FULL_HEADER)
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def write_md(rows, fetched, path):
    lines = [
        "# 我的 API 密钥分组、倍率与费用",
        "",
        "动态拉取时间：{}".format(fetched),
        "",
        "数据来源：两站 `/api/v1/keys` 中自己创建的密钥绑定分组。倍率取 `rate_multiplier`，",
        "费用取分组定价字段；密钥的 `usage_*`/`quota_*` 是限额计数，不作为消费金额。",
        "",
        "| " + " | ".join(BRIEF_HEADER) + " |",
        "|" + "|".join(["---"] * len(BRIEF_HEADER)) + "|",
    ]
    for r in rows:
        lines.append("| " + " | ".join(str(r[h]).replace("|", "/") for h in BRIEF_HEADER) + " |")
    lines += ["", "完整字段（各单价、额度、峰值倍率等）见同目录 CSV。", ""]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.replace(tmp, path)


def print_brief(rows, fetched):
    print("动态拉取完成：{}，共 {} 个分组\n".format(fetched, len(rows)))
    for r in rows:
        print("【{}】{} / {} (id={})  倍率 ×{}".format(
            r["站点"], r["平台"], r["分组名"], r["分组ID"], r["倍率"]))
        print("  费用：{}".format(r["费用说明"]))
        print("  密钥：{}  最近使用：{}\n".format(r["绑定密钥"], r["最近使用"]))


def main():
    ap = argparse.ArgumentParser(description="一键拉取两站密钥分组、倍率与费用")
    ap.add_argument("--site", choices=["checkin", "lottery"], help="只拉一站")
    ap.add_argument("--no-write", action="store_true", help="只打印，不覆盖本地表格")
    ap.add_argument("--csv", default=CSV_PATH, help="CSV 输出路径")
    ap.add_argument("--md", default=MD_PATH, help="Markdown 输出路径")
    args = ap.parse_args()

    rows, fetched = fetch_rows(only=args.site)
    if not rows:
        print("未读到任何分组")
        return 1
    print_brief(rows, fetched)
    if not args.no_write:
        write_csv(rows, args.csv)
        write_md(rows, fetched, args.md)
        print("已刷新：\n  {}\n  {}".format(args.csv, args.md))
    return 0


if __name__ == "__main__":
    sys.exit(main())
