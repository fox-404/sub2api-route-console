#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Model Route Console（GUI，无弹窗）。

运行后弹出一个控制界面，把"检测 → 分组 → 测真实请求 → 切换 API 源 → 推送 WorkBuddy"
串成一条线：

  1. 启动即后台检测两站渠道（复用 channel_check.check_all），按我的密钥分组匹配，
     异常只在本窗口内标色 + 写日志，不再弹 MessageBox。
  2. 模型列表读 ~/.workbuddy/models.json，按当前 apiKey 归属 o/ a/ ds 平台。
  3. 选目标档位（来自 route_config.json 的 ladder），可只切选中模型，
     也可把 o/ a/ ds 整组切到该档；变更先进"待推送"缓冲，不立即写盘。
  4. 一键对选中模型发真实 chat 请求（SDK UA + X-Request-ID，502 自动复测），
     结果写入 live_test_results.json 供路由消费；只有点按钮才发请求，启动/检测不实测。
  5. "推送到 WorkBuddy"按钮在界面内二次确认（不用 messagebox），走 route_router
     的备份 + 原子写回 models.json。
  6. "中转站源"页集中管理 API 地址 + Key（只写本地 private/api_sources.json，不上传）：
     默认源在刷新检测时只读探测 /models，所有源作为"模型与切换"页的候选档位。

用法：
  python channel_controller.py            # 弹界面（默认启动后自动检测一次）
  python channel_controller.py --no-auto  # 启动后不自动检测，手动点刷新
"""
import paths
import argparse
import json
import os
import queue
import re
import shutil
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from datetime import datetime

import tkinter as tk
from tkinter import messagebox, ttk

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import channel_check as cc
import route_router as rr
import model_price as mp
import model_recommend as mrec
import usage_cost as ucost
import model_cost_check as mcc
import api_sources as apis
import desktop_clients as dc
import benchlm as blm
import fingerprint_check as fp

MODELS = paths.models_path()
CFG = paths.cfg_path("route_config.json")
LIVE_TEST = paths.cfg_path("live_test_results.json")
LOG = paths.cfg_path("controller.log")

SDK_UA = "OpenAI/Python 1.55.3"
PING = "ping，只回复 ok 两个字。"
# 平台 / 分组 / 档位 / 模型名一律取自 route_config.json、models.json 原文，不在代码里另造别名。


# ------------------------------------------------------------------ 工具
def mask(key):
    if not key:
        return "(空)"
    return key[:8] + "…" + key[-4:] if len(key) > 12 else "***"


def write_log(line, level="INFO"):
    """写日志：统一 controller.log + 按日 controller-YYYYMMDD.log。
    level: INFO / OK / WARN / ERROR / TEST / PUSH，落盘带标签便于筛选。"""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    text = "[{}][{}] {}".format(stamp, level, line)
    daily = os.path.join(BASE_DIR, "controller-{}.log".format(datetime.now().strftime("%Y%m%d")))
    for path in (LOG, daily):
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(text + "\n")
        except OSError:
            pass
    return text


def atomic_json(path, doc):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def platform_of(model, cfg):
    """按 apiKey 归属平台；key 未登记时按模型 id 前缀兜底。"""
    key = model.get("apiKey")
    plat = (cfg.get("key_platform") or {}).get(key)
    if plat:
        return plat
    mid = str(model.get("id") or "").lower()
    if mid.startswith(("gpt", "codex", "o1", "o3", "o4")):
        return "openai"
    if mid.startswith("claude"):
        return "anthropic"
    return "deepseek"


def tier_of_key(cfg, key):
    """找到 key 对应的档位（group/label/rate），用于测试结果的 group 字段。"""
    plat = (cfg.get("key_platform") or {}).get(key)
    if not plat:
        return None
    for t in cfg.get("platforms", {}).get(plat, []):
        if t.get("key") == key:
            return t
    return None


def tier_custom_name(tier):
    """用户给档位/源自起的名字：route_config.platforms[].label（如 o/较低价 0.12x）
    或 api_sources.sources[].name（如 lottery/codex专用）。不存在时返回空串。"""
    if not tier:
        return ""
    group = str(tier.get("group") or "").strip()
    label = str(tier.get("label") or "").strip()
    if label and label != group:
        return label
    return str(tier.get("_source_name") or "").strip()


def tier_display(tier, empty="锁定/未登记"):
    """档位完整显示：用户设置的名字 ｜ 站点真实分组 ×倍率。
    自定名与分组重复时只显示一次，不编造名字。"""
    if not tier:
        return empty
    name = tier_custom_name(tier)
    group = str(tier.get("group") or "").strip()
    rate = tier.get("rate")
    rate_s = "×{}".format(rate) if rate not in (None, "") else "×?"
    group_part = "{} {}".format(group, rate_s) if group else rate_s
    if name and name not in group_part:
        return "{} ｜ {}".format(name, group_part)
    return group_part


def post_chat(base, key, model, timeout=30, content=PING, max_tokens=32):
    """真实 chat 请求。头必须与 live_call_test 一致，否则网关 502 误判。502 自动复测一次。"""
    import urllib.request as ur

    def one():
        body = {"model": model, "max_tokens": max_tokens,
                "messages": [{"role": "user", "content": content}]}
        headers = {"Authorization": "Bearer " + key, "User-Agent": SDK_UA,
                   "X-Request-ID": str(uuid.uuid4()), "Content-Type": "application/json"}
        req = ur.Request(base.rstrip("/") + "/chat/completions",
                         data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                         headers=headers)
        t0 = time.time()
        try:
            with ur.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
                txt = ""
                try:
                    txt = data.get("choices", [{}])[0].get("message", {}).get("content") or ""
                except Exception:
                    pass
                return {"status": r.status, "ok": bool(str(txt).strip()),
                        "sec": round(time.time() - t0, 2), "error": "",
                        "content": str(txt).replace("\n", " ")[:40]}
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                msg = str(json.loads(raw).get("error", {}).get("message", raw))
            except Exception:
                msg = raw
            return {"status": e.code, "ok": False, "sec": round(time.time() - t0, 2),
                    "error": msg[:120], "content": ""}
        except Exception as e:
            return {"status": 0, "ok": False, "sec": round(time.time() - t0, 2),
                    "error": str(e)[:120], "content": ""}

    r = one()
    tries = 1
    if r["status"] == 502:
        r2 = one()
        tries = 2
        if r2["ok"] or r2["status"] != 502:
            r = r2
    r["tries"] = tries
    return r


# ------------------------------------------------------------------ GUI
class App:
    def __init__(self, root, auto=True):
        self.root = root
        self.auto = auto
        self.cfg = load_json(CFG, {})
        self.models = load_json(MODELS, [])
        # 平台名直接用 route_config.json 里的 key 原文（openai / anthropic / deepseek）
        self.platforms = list((self.cfg.get("platforms") or {}).keys())
        self.data = None
        self.pending = {}          # model_id -> {"key":..., "url":..., "label":..., "tier":...}
        self.msgq = queue.Queue()
        self.auto_job = None
        # 价格表：模型广场官方价 × 用户分组倍率（每千 token）。启动只读缓存，不联网。
        self.price_rows = {}
        self.price_doc = mp.load_json(mp.CACHE, {})
        self._rebuild_price_rows()

        accounts = load_json(cc.ACCOUNTS, {})
        cc.SITE_URL = {k: accounts[k]["base_url"] for k in ("checkin", "lottery") if k in accounts}
        self.site_by_key = {s["key"]: s for s in cc.SITES}
        # 检测时从 /keys 读到的 key→真实分组索引，供「中转站源」按 key 生成档位
        self._key_index = {}

        root.title("Model Route Console  —  检测 / 实测 / 切换源 / 推送 WorkBuddy")
        root.geometry("1400x920")
        self._build_ui()
        self._render_models()
        self._render_prices()
        self._render_rate_changes()
        self._render_pending()
        self._render_recommend()
        self._render_usage_cost()
        self._render_sources()
        self._render_api_sources()
        self._refresh_dc_options()  # 桌面端切换：载入源/模型并生成默认配置
        self._refresh_fp_options()  # 指纹检验：载入中转源与模型候选
        self._autofit_all()  # 按内容自适应各表格列宽
        self._load_log_file()  # 载入历史日志到显示区
        self.root.after(200, self._draw_chart)  # 等 Canvas 有尺寸再画
        self._pump()
        if self.auto:
            self.root.after(400, self.refresh_channels)

    def _rebuild_price_rows(self):
        """用当前 price_doc + 当前 models/cfg 重算单价（切档后单价会跟着变）。"""
        prices = self.price_doc.get("prices") or {}
        rows = []
        for m in self.models:
            mid = m.get("id")
            rate, group = mp.rate_for(m, self.cfg)
            p = prices.get(mid) or {}
            inp = mp.per_k_token(p.get("input_price"), rate)
            out = mp.per_k_token(p.get("output_price"), rate)
            rows.append({"id": mid, "group": group, "rate": rate,
                         "input_text": mp.fmt_price(inp), "output_text": mp.fmt_price(out),
                         "found": bool(p)})
        self.price_rows = {r["id"]: r for r in rows}
        return rows

    # ------------------------------------------------------------ 布局
    def _build_ui(self):
        root = self.root
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        # ---- 顶部第一行：标题 + 状态 + 即时反馈
        top = ttk.Frame(root, padding=(8, 6, 8, 4))
        top.pack(fill="x")
        ttk.Label(top, text="Model Route Console", font=("Microsoft YaHei UI", 14, "bold")).pack(side="left")
        self.status_var = tk.StringVar(value="未检测")
        self.status_lbl = ttk.Label(top, textvariable=self.status_var, foreground="#555")
        self.status_lbl.pack(side="left", padx=14)
        self.action_var = tk.StringVar(value="就绪：勾选模型 → 选档位 → 暂存 → 测试 → 推送")
        self.action_lbl = ttk.Label(top, textvariable=self.action_var, foreground="#1a5490")
        self.action_lbl.pack(side="left", padx=6)

        # ---- 顶部第二行：所有按钮集中在这里（底部不放任何按钮，缩放不会丢）
        bar = ttk.Frame(root, padding=(8, 0, 8, 6))
        bar.pack(fill="x")
        ttk.Button(bar, text="刷新检测", command=self.refresh_channels).pack(side="left", padx=(0, 4))
        ttk.Button(bar, text="刷新价格", command=self.refresh_prices).pack(side="left", padx=4)
        self.auto_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text="自动刷新 20 分钟", variable=self.auto_var,
                        command=self._toggle_auto).pack(side="left", padx=6)
        ttk.Button(bar, text="打开日志", command=self._open_log).pack(side="left", padx=4)
        ttk.Button(bar, text="▶ 测试所有模型（弹窗结果）", command=self.test_all).pack(side="right", padx=(4, 0))
        ttk.Button(bar, text="▶ 测试真实请求（选中）", command=self.test_selected).pack(side="right", padx=(4, 0))
        self.push_btn = ttk.Button(bar, text="推送到 WorkBuddy", command=self.push)
        self.push_btn.pack(side="right", padx=4)
        ttk.Button(bar, text="还原 models.json", command=self.reload_models).pack(side="right", padx=4)
        self.hint_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.hint_var, foreground="#8e44ad").pack(side="right", padx=8)

        # ---- 多标签页
        nb = ttk.Notebook(root)
        self._notebook = nb
        nb.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        # ===== Tab 1：渠道状态（顶部倍率变动提醒 + 渠道表 + 价格表并排）
        tab1 = ttk.Frame(nb)
        nb.add(tab1, text="渠道状态")
        tab1.columnconfigure(0, weight=1)
        tab1.columnconfigure(1, weight=1)
        tab1.rowconfigure(1, weight=1)

        # 顶部：组倍率变动提醒（只标记站点调价，不动 severity）
        self.rate_lf = ttk.LabelFrame(tab1, text="组倍率变动提醒 · 站点调价（红=降价/降到最低，绿=涨价）", padding=4)
        rf = self.rate_lf
        rf.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        rcols = ("site", "group", "old", "new", "change", "flag")
        self.rate_tv = ttk.Treeview(rf, columns=rcols, show="headings", height=3)
        for c, t, w in zip(rcols, ("站点", "分组", "原倍率", "现倍率", "变动", "标记"),
                           (70, 260, 88, 88, 118, 110)):
            self.rate_tv.heading(c, text=t)
            self.rate_tv.column(c, width=w, anchor="w")
        self.rate_tv.pack(fill="x", side="left")
        rsb = ttk.Scrollbar(rf, orient="vertical", command=self.rate_tv.yview)
        rsb.pack(side="right", fill="y")
        self.rate_tv.configure(yscrollcommand=rsb.set)
        self.rate_tv.tag_configure("rate_low", foreground="#c0392b")
        self.rate_tv.tag_configure("rate_down", foreground="#b9770e")
        self.rate_tv.tag_configure("rate_up", foreground="#1a7a37")

        self.ch_lf = ttk.LabelFrame(tab1, text="渠道状态 · 已匹配我的密钥分组", padding=6)
        self.ch_lf.grid(row=1, column=0, sticky="nsew", padx=(0, 4))

        # 渠道筛选栏：按渠道下拉 / 关键词搜索 / 只看降级
        fbar = ttk.Frame(self.ch_lf)
        fbar.pack(fill="x", side="top", pady=(0, 4))
        ttk.Label(fbar, text="渠道：").pack(side="left")
        self.ch_filter_var = tk.StringVar(value="全部")
        self.ch_filter_cb = ttk.Combobox(fbar, textvariable=self.ch_filter_var,
                                         values=("全部", "只看我的"), state="readonly", width=17)
        self.ch_filter_cb.pack(side="left", padx=(0, 5))
        self.ch_filter_cb.bind("<<ComboboxSelected>>", lambda e: self._render_channels())
        ttk.Label(fbar, text="搜索：").pack(side="left")
        self.ch_search_var = tk.StringVar()
        chent = ttk.Entry(fbar, textvariable=self.ch_search_var, width=11)
        chent.pack(side="left", padx=(0, 5))
        chent.bind("<KeyRelease>", lambda e: self._render_channels())
        self.ch_only_degr_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(fbar, text="只看降级", variable=self.ch_only_degr_var,
                        command=self._render_channels).pack(side="left", padx=(0, 5))
        ttk.Button(fbar, text="清除", command=self._clear_channel_filter).pack(side="left")

        chbody = ttk.Frame(self.ch_lf)
        chbody.pack(fill="both", expand=True)
        cols = ("site", "mygroup", "platform", "model", "success", "health", "degrade")
        self.ch = ttk.Treeview(chbody, columns=cols, show="headings")
        for c, t, w in zip(cols, ("站点", "我的分组", "平台", "模型", "成功率", "健康", "降级提醒"),
                           (66, 150, 74, 150, 66, 52, 105)):
            self.ch.heading(c, text=t)
            self.ch.column(c, width=w, anchor="w")
        self.ch.pack(fill="both", expand=True, side="left")
        sb1 = ttk.Scrollbar(chbody, orient="vertical", command=self.ch.yview)
        sb1.pack(side="right", fill="y")
        self.ch.configure(yscrollcommand=sb1.set)
        self.ch.tag_configure("bad", foreground="#c0392b")
        self.ch.tag_configure("warn", foreground="#b9770e")
        self.ch.tag_configure("mine", foreground="#1a7a37")
        self.ch.tag_configure("degr_now", foreground="#c0392b")
        self.ch.tag_configure("degr_recent", foreground="#b9770e")

        pf = ttk.LabelFrame(tab1, text="每千 token 单价（模型广场官方价 × 你的分组倍率）", padding=6)
        pf.grid(row=1, column=1, sticky="nsew", padx=(4, 0))
        price_cols = ("id", "group", "rate", "in", "out")
        self.price_tv = ttk.Treeview(pf, columns=price_cols, show="headings")
        for c, t, w in zip(price_cols, ("模型 id", "你的分组", "倍率", "输入/1K", "输出/1K"),
                           (185, 175, 55, 150, 150)):
            self.price_tv.heading(c, text=t)
            self.price_tv.column(c, width=w, anchor="w")
        self.price_tv.pack(fill="both", expand=True, side="left")
        psb = ttk.Scrollbar(pf, orient="vertical", command=self.price_tv.yview)
        psb.pack(side="right", fill="y")
        self.price_tv.configure(yscrollcommand=psb.set)

        # ===== Tab 2：模型与切换
        tab2 = ttk.Frame(nb)
        nb.add(tab2, text="模型与切换")
        tab2.columnconfigure(0, weight=1)
        tab2.rowconfigure(1, weight=1)

        ops = ttk.LabelFrame(tab2, text="切换操作（全部在上方）", padding=6)
        ops.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        selrow = ttk.Frame(ops)
        selrow.pack(fill="x")
        for p in self.platforms:
            ttk.Button(selrow, text="全选 " + p,
                       command=lambda pp=p: self._select_platform(pp)).pack(side="left", padx=2)
        ttk.Button(selrow, text="清空选择", command=self._clear_selection).pack(side="left", padx=2)
        ttk.Label(selrow, text="平台：").pack(side="left", padx=(14, 0))
        self.plat_var = tk.StringVar(value=self.platforms[0] if self.platforms else "")
        self.plat_cb = ttk.Combobox(selrow, textvariable=self.plat_var, state="readonly", width=14,
                                    values=self.platforms)
        if self.platforms:
            self.plat_cb.current(0)
        self.plat_cb.pack(side="left", padx=4)
        ttk.Label(selrow, text="目标档位：").pack(side="left", padx=(10, 0))
        self.tier_var = tk.StringVar()
        self.tier_cb = ttk.Combobox(selrow, textvariable=self.tier_var, state="readonly", width=34)
        self.tier_cb.pack(side="left", padx=4)

        op2 = ttk.Frame(ops)
        op2.pack(fill="x", pady=(5, 0))
        self.apply_btn = ttk.Button(op2, text="应用档位到选中模型", command=self.apply_selected)
        self.apply_btn.pack(side="left", padx=2)
        self.group_btn = ttk.Button(op2, text="本平台整组切换", command=self.apply_group)
        self.group_btn.pack(side="left", padx=2)
        ttk.Button(op2, text="撤销全部待推送", command=self.undo_all).pack(side="left", padx=2)
        ttk.Label(op2, text="测试对象：").pack(side="left", padx=(16, 0))
        self.test_target_var = tk.StringVar(value="当前配置")
        ttk.Combobox(op2, textvariable=self.test_target_var, state="readonly", width=12,
                     values=("当前配置", "待推送目标")).pack(side="left", padx=4)
        self.write_evidence_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(op2, text="结果写入路由证据", variable=self.write_evidence_var).pack(side="left", padx=8)

        # 推送选项（默认关闭，不改变既有行为）：删除模式 / 只推送已接入的模型
        self.delete_mode_var = tk.BooleanVar(value=False)
        self.only_connected_var = tk.BooleanVar(value=False)
        opt2 = ttk.Frame(ops)
        opt2.pack(fill="x", pady=(3, 0))
        ttk.Checkbutton(opt2, text="删除模式（暂存=从 models.json 移除选中模型）",
                        variable=self.delete_mode_var, command=self._on_push_option_change).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(opt2, text="只推送已接入的模型（忽略未接入→新增）",
                        variable=self.only_connected_var,
                        command=self._on_push_option_change).pack(side="left")

        rf = ttk.LabelFrame(tab2, text="模型列表（可多选；key 已打码）", padding=6)
        self.model_lf = rf
        rf.grid(row=1, column=0, sticky="nsew")
        mcols = ("sel", "id", "plat", "status", "tier", "price", "diff", "key", "url")
        self.tv = ttk.Treeview(rf, columns=mcols, show="headings", selectmode="extended")
        for c, t, w in zip(mcols, ("✓", "模型 id", "平台", "状态", "当前档位（名字｜分组×倍率）", "输入/输出每1K", "目标差价/1K", "key", "url"),
                           (28, 185, 70, 72, 260, 165, 150, 110, 140)):
            self.tv.heading(c, text=t)
            self.tv.column(c, width=w, anchor="w")
        self.tv.column("sel", width=28, anchor="center")
        self.tv.pack(fill="both", expand=True, side="left")
        sb2 = ttk.Scrollbar(rf, orient="vertical", command=self.tv.yview)
        sb2.pack(side="right", fill="y")
        self.tv.configure(yscrollcommand=sb2.set)
        self.tv.tag_configure("pending", foreground="#8e44ad")
        self.tv.tag_configure("locked", foreground="#888")
        self.tv.tag_configure("offline", foreground="#999")   # 未接入
        self.tv.tag_configure("dear", foreground="#c0392b")   # 切过去更贵 → 红
        self.tv.tag_configure("cheap", foreground="#1a7a37")  # 切过去更便宜 → 绿
        self.tv.bind("<Button-1>", self._on_tv_click)

        pw = ttk.LabelFrame(tab2, text="待推送变更（切换后单价已按新倍率算好）", padding=6)
        pw.grid(row=2, column=0, sticky="ew", pady=(4, 0))
        pcols = ("id", "from", "to", "price", "note")
        self.pv = ttk.Treeview(pw, columns=pcols, show="headings", height=5)
        for c, t, w in zip(pcols, ("模型 id", "原档位", "目标档位", "切换后单价/1K", "说明"),
                           (200, 175, 175, 205, 320)):
            self.pv.heading(c, text=t)
            self.pv.column(c, width=w, anchor="w")
        self.pv.pack(fill="both", expand=True)

        self._refresh_tiers()
        self.plat_cb.bind("<<ComboboxSelected>>", self._on_platform_change)
        self.tier_cb.bind("<<ComboboxSelected>>", self._on_tier_change)

        # ===== Tab 3：日志 / 测试结果 + 自定义实测
        tab3 = ttk.Frame(nb)
        nb.add(tab3, text="日志 / 测试结果")
        tab3.columnconfigure(0, weight=1)
        tab3.rowconfigure(1, weight=1)
        # 自定义实测区：输入 URL/key/model，发真实请求（不写 models.json）
        fw = ttk.LabelFrame(tab3, text="自定义实测（粘贴任意 API 地址 + key + 模型，只读测试不写配置）", padding=6)
        fw.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.custom_url_var = tk.StringVar(value="https://lottery.example.com/v1")
        self.custom_key_var = tk.StringVar(value="")
        self.custom_model_var = tk.StringVar(value="gpt-6.1-terra")
        ttk.Label(fw, text="地址:").grid(row=0, column=0, sticky="w")
        ttk.Entry(fw, textvariable=self.custom_url_var, width=34).grid(row=0, column=1, sticky="ew", padx=(2, 8))
        ttk.Label(fw, text="模型:").grid(row=0, column=2, sticky="w")
        ttk.Entry(fw, textvariable=self.custom_model_var, width=26).grid(row=0, column=3, sticky="ew", padx=(2, 8))
        ttk.Label(fw, text="Key:").grid(row=1, column=0, sticky="w")
        self.custom_key_entry = ttk.Entry(fw, textvariable=self.custom_key_var, width=34, show="•")
        self.custom_key_entry.grid(row=1, column=1, sticky="ew", padx=(2, 8))
        ttk.Button(fw, text="▶ 测试这个", command=self.test_custom).grid(row=1, column=2, sticky="w", padx=(2, 8))
        ttk.Button(fw, text="显示/隐藏 Key", command=self._toggle_key_visible).grid(row=1, column=3, sticky="w")
        self.custom_result_var = tk.StringVar(value="输入 key 后点『测试这个』；结果只显示在这里和日志，不写入任何配置。")
        ttk.Label(fw, textvariable=self.custom_result_var, foreground="#8e44ad", wraplength=760,
                  justify="left").grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))
        fw.columnconfigure(1, weight=1)
        fw.columnconfigure(3, weight=1)
        lw = ttk.LabelFrame(tab3, text="日志（实时 + 本地文件）", padding=6)
        lw.grid(row=1, column=0, sticky="nsew")
        lw.columnconfigure(0, weight=1)
        lw.rowconfigure(1, weight=1)
        lbar = ttk.Frame(lw, padding=(0, 0, 0, 4))
        lbar.grid(row=0, column=0, columnspan=2, sticky="ew")
        ttk.Label(lbar, text="级别：").pack(side="left")
        self.log_level_var = tk.StringVar(value="全部")
        ttk.Combobox(lbar, textvariable=self.log_level_var, state="readonly", width=9,
                     values=("全部", "INFO", "OK", "WARN", "ERROR", "TEST", "PUSH")).pack(side="left", padx=2)
        ttk.Label(lbar, text="搜索：").pack(side="left", padx=(8, 0))
        self.log_search_var = tk.StringVar(value="")
        ttk.Entry(lbar, textvariable=self.log_search_var, width=20).pack(side="left", padx=2)
        ttk.Button(lbar, text="筛选", command=self._load_log_file).pack(side="left", padx=2)
        ttk.Button(lbar, text="打开文件", command=self._open_log).pack(side="left", padx=(8, 2))
        ttk.Button(lbar, text="导出 TXT", command=self._export_log).pack(side="left", padx=2)
        ttk.Button(lbar, text="清空显示", command=self._clear_log_view).pack(side="left", padx=2)
        self.log_count_var = tk.StringVar(value="")
        ttk.Label(lbar, textvariable=self.log_count_var, foreground="#8e44ad").pack(side="left", padx=10)
        self.logtxt = tk.Text(lw, wrap="none", font=("Consolas", 10))
        self.logtxt.grid(row=1, column=0, sticky="nsew")
        lsb = ttk.Scrollbar(lw, orient="vertical", command=self.logtxt.yview)
        lsb.grid(row=1, column=1, sticky="ns")
        self.logtxt.configure(yscrollcommand=lsb.set)

        # ===== Tab 4：模型推荐（每平台 性能/性价比/综合）
        tab4 = ttk.Frame(nb)
        nb.add(tab4, text="模型推荐")
        tab4.columnconfigure(0, weight=1)
        tab4.rowconfigure(0, weight=1)
        rw = ttk.LabelFrame(tab4, text="每组推荐三个（能力=BenchLM实时综合榜/AA/ECI/Ramp/任务偏好榜/agent；实时榜日更·CC BY-NC 非商用；口径见 recommend-rules.md）", padding=6)
        rw.grid(row=0, column=0, sticky="nsew")
        rcols = ("plat", "label", "model", "ability", "cost", "groups")
        self.rec_tv = ttk.Treeview(rw, columns=rcols, show="headings")
        for c, t, w in zip(rcols, ("平台", "推荐", "模型", "能力(位次)", "你的价/1K", "来源 / 可见分组"),
                           (90, 80, 230, 110, 110, 420)):
            self.rec_tv.heading(c, text=t)
            self.rec_tv.column(c, width=w, anchor="w")
        self.rec_tv.pack(fill="both", expand=True, side="left")
        rsb = ttk.Scrollbar(rw, orient="vertical", command=self.rec_tv.yview)
        rsb.pack(side="right", fill="y")
        self.rec_tv.configure(yscrollcommand=rsb.set)
        self.rec_tv.tag_configure("perf", foreground="#1a5490")
        self.rec_tv.tag_configure("value", foreground="#1a7a37")
        self.rec_tv.tag_configure("overall", foreground="#8e44ad")

        # ===== Tab 5：能力价格图（散点 + 每平台帕累托前沿线）
        tab5 = ttk.Frame(nb)
        nb.add(tab5, text="能力价格图")
        tab5.columnconfigure(0, weight=1)
        tab5.rowconfigure(1, weight=1)
        # 选榜栏：切换榜单重画（每个榜量纲不同，分开画不混排）
        bar5 = ttk.Frame(tab5, padding=(6, 4))
        bar5.grid(row=0, column=0, sticky="ew")
        ttk.Label(bar5, text="榜单：").pack(side="left")
        self.chart_board_var = tk.StringVar(value="eci")
        board_names = ["{}={}".format(k, v[0]) for k, v in mrec.BOARDS.items()]
        board_keys = list(mrec.BOARDS.keys())
        self._board_keys = board_keys
        cb = ttk.Combobox(bar5, textvariable=self.chart_board_var, state="readonly", width=24,
                          values=board_names)
        self.chart_board_combo = cb  # 保存时重建 options 用
        cb.current(0)
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", self._on_board_change)
        self.chart_board_info = tk.StringVar(value="")
        ttk.Label(bar5, textvariable=self.chart_board_info, foreground="#8e44ad").pack(side="left", padx=10)
        cw = ttk.LabelFrame(tab5, text="横轴=你实际付的价（对数），纵轴=所选榜内位次%；彩色线=各平台帕累托前沿。切换榜单只画该榜有分的模型。", padding=6)
        cw.grid(row=1, column=0, sticky="nsew")
        self.chart_canvas = tk.Canvas(cw, bg="white", highlightthickness=0)
        self.chart_canvas.pack(fill="both", expand=True)
        self.chart_canvas.bind("<Configure>", lambda e: self._draw_chart())
        self.chart_canvas.bind("<Motion>", self._chart_motion)
        self.chart_canvas.bind("<Leave>", lambda e: self._chart_clear_tip())
        self.chart_canvas.bind("<Button-1>", self._chart_click)

        # ===== Tab 6：实际计费比价（/usage 聚合真实单价）
        tab6 = ttk.Frame(nb)
        nb.add(tab6, text="实际计费比价")
        tab6.columnconfigure(0, weight=1)
        tab6.rowconfigure(2, weight=1)
        bar6 = ttk.Frame(tab6, padding=(6, 4))
        bar6.grid(row=0, column=0, sticky="ew")
        self.usage_days_var = tk.StringVar(value="全部")
        ttk.Label(bar6, text="范围：").pack(side="left")
        ttk.Combobox(bar6, textvariable=self.usage_days_var, state="readonly", width=8,
                     values=("全部", "近1天", "近7天", "近30天")).pack(side="left", padx=4)
        ttk.Button(bar6, text="重算", command=self._render_usage_cost).pack(side="left", padx=6)
        ttk.Button(bar6, text="抓取 /usage", command=self._fetch_usage).pack(side="left", padx=6)
        self.usage_cmp_var = tk.StringVar(value="")
        ttk.Label(bar6, textvariable=self.usage_cmp_var, foreground="#8e44ad").pack(side="left", padx=14)

        # 当前口径对比（排除促销，用默认组倍率）
        cur = ttk.LabelFrame(tab6, text="当前口径对比（默认组×倍率，排除 0.01 促销）", padding=6)
        cur.grid(row=1, column=0, sticky="ew", padx=6, pady=(0, 4))
        self.cur_cmp_var = tk.StringVar(value="")
        ttk.Label(cur, textvariable=self.cur_cmp_var, foreground="#1a5490",
                  font=("Microsoft YaHei UI", 10)).pack(side="left", padx=6)
        uc = ("model", "calls", "tokens", "actual", "listed", "cache", "rates")
        self.uc_tv = ttk.Treeview(tab6, columns=uc, show="headings")
        for c, t, w in zip(uc, ("模型", "次数", "token(M)", "实际$/1K", "计价$/1K", "cache%", "倍率"),
                           (240, 70, 100, 120, 120, 80, 150)):
            self.uc_tv.heading(c, text=t)
            self.uc_tv.column(c, width=w, anchor="w")
        self.uc_tv.grid(row=2, column=0, sticky="nsew", padx=6, pady=(0, 6))
        sb6 = ttk.Scrollbar(tab6, orient="vertical", command=self.uc_tv.yview)
        sb6.grid(row=2, column=1, sticky="ns", pady=(0, 6))
        self.uc_tv.configure(yscrollcommand=sb6.set)
        self.uc_tv.tag_configure("cheap", foreground="#1a7a37")
        self.uc_tv.tag_configure("dear", foreground="#c0392b")

        # ===== Tab 7：数据源设置（勾选启用 + 调优先级）
        tab7 = ttk.Frame(nb)
        nb.add(tab7, text="数据源设置")
        tab7.columnconfigure(0, weight=1)
        tab7.rowconfigure(2, weight=1)
        bar7 = ttk.Frame(tab7, padding=(6, 4))
        bar7.grid(row=0, column=0, sticky="ew")
        ttk.Label(bar7, text="勾选参与推荐/出图的榜单，顺序=优先级（越上越优先）。改动后点『保存并刷新』。",
                  foreground="#1a5490").pack(side="left")
        sf = ttk.LabelFrame(tab7, text="能力数据源", padding=6)
        sf.grid(row=2, column=0, sticky="nsew", padx=6, pady=(0, 6))
        dcols = ("on", "name", "unit", "src")
        self.src_tv = ttk.Treeview(sf, columns=dcols, show="headings", selectmode="browse")
        for c, t, w in zip(dcols, ("启用", "榜单", "量纲 / 说明", "取分文件"),
                           (55, 210, 380, 230)):
            self.src_tv.heading(c, text=t)
            self.src_tv.column(c, width=w, anchor="w")
        self.src_tv.pack(fill="both", expand=True, side="left")
        ssb = ttk.Scrollbar(sf, orient="vertical", command=self.src_tv.yview)
        ssb.pack(side="right", fill="y")
        self.src_tv.configure(yscrollcommand=ssb.set)
        self.src_tv.tag_configure("off", foreground="#999")
        self.src_tv.tag_configure("on", foreground="#1a7a37")
        self.src_tv.bind("<Double-1>", self._toggle_source_row)
        # 操作按钮栏：保存 + 上移 + 下移 + 全开/全关
        op7 = ttk.Frame(tab7, padding=(6, 4))
        op7.grid(row=1, column=0, sticky="ew")
        ttk.Button(op7, text="✔ 切换启用", command=self._toggle_source_row).pack(side="left", padx=2)
        ttk.Button(op7, text="↑ 上移", command=lambda: self._move_source(-1)).pack(side="left", padx=2)
        ttk.Button(op7, text="↓ 下移", command=lambda: self._move_source(1)).pack(side="left", padx=2)
        ttk.Button(op7, text="全部启用", command=lambda: self._all_sources(True)).pack(side="left", padx=2)
        ttk.Button(op7, text="全部禁用", command=lambda: self._all_sources(False)).pack(side="left", padx=2)
        ttk.Button(op7, text="💾 保存并刷新", command=self._save_sources).pack(side="left", padx=(12, 2))
        ttk.Label(op7, text="新模型未上榜时每代加成分 (%)").pack(side="left", padx=(16, 2))
        self.bonus_var = tk.StringVar(value=str(mrec.load_options()["new_generation_bonus_pct"]))
        ttk.Spinbox(op7, from_=0, to=30, increment=1, width=5,
                    textvariable=self.bonus_var).pack(side="left", padx=2)
        self.src_status_var = tk.StringVar(value="")
        ttk.Label(op7, textvariable=self.src_status_var, foreground="#8e44ad").pack(side="left", padx=10)

        # ===== Tab 8：API 中转站源（本地保存，供实测/检测/切换档位）
        tab8 = ttk.Frame(nb)
        nb.add(tab8, text="中转站源")
        tab8.columnconfigure(0, weight=1)
        tab8.rowconfigure(1, weight=1)
        ttk.Label(tab8, text="管理 API 中转站地址 + Key（凭据只存本地 private/，不上传）。默认源用于渠道检测探测与切换档位候选。",
                  foreground="#1a5490").grid(row=0, column=0, sticky="w", padx=6, pady=(6, 2))
        sf8 = ttk.LabelFrame(tab8, text="已保存的源（双击可编辑）", padding=6)
        sf8.grid(row=1, column=0, sticky="nsew", padx=6, pady=(0, 4))
        scols = ("default", "name", "platform", "url", "key", "rate")
        self.api_src_tv = ttk.Treeview(sf8, columns=scols, show="headings", selectmode="browse")
        for c, t, w in zip(scols, ("默认", "名称", "平台", "地址", "Key(脱敏)", "倍率"),
                           (48, 170, 76, 230, 150, 60)):
            self.api_src_tv.heading(c, text=t)
            self.api_src_tv.column(c, width=w, anchor="w")
        self.api_src_tv.pack(fill="both", expand=True, side="left")
        asb = ttk.Scrollbar(sf8, orient="vertical", command=self.api_src_tv.yview)
        asb.pack(side="right", fill="y")
        self.api_src_tv.configure(yscrollcommand=asb.set)
        self.api_src_tv.tag_configure("is_default", foreground="#1a7a37")
        self.api_src_tv.bind("<Double-1>", self._fill_api_src_form_from_sel)

        op8 = ttk.Frame(tab8, padding=(6, 2))
        op8.grid(row=2, column=0, sticky="ew")
        ttk.Button(op8, text="↻ 登录读取全部 Key", command=self._import_keys_from_sites).pack(side="left", padx=2)
        ttk.Button(op8, text="★ 设为默认", command=self._set_default_api_source).pack(side="left", padx=2)
        ttk.Button(op8, text="删除", command=self._delete_api_source).pack(side="left", padx=2)
        ttk.Button(op8, text="填入自定义实测", command=self._fill_custom_from_api_source).pack(side="left", padx=2)
        ttk.Button(op8, text="🔍 探测选中源", command=self._probe_selected_api_source).pack(side="left", padx=2)
        self.api_src_status_var = tk.StringVar(value="")
        ttk.Label(op8, textvariable=self.api_src_status_var, foreground="#8e44ad").pack(side="left", padx=10)

        ef8 = ttk.LabelFrame(tab8, text="新增 / 编辑源", padding=6)
        ef8.grid(row=3, column=0, sticky="ew", padx=6, pady=(0, 6))
        self.api_name_var = tk.StringVar()
        self.api_platform_var = tk.StringVar(value="openai")
        self.api_url_var = tk.StringVar()
        self.api_key_var = tk.StringVar()
        self.api_rate_var = tk.StringVar()
        ttk.Label(ef8, text="名称:").grid(row=0, column=0, sticky="w")
        ttk.Entry(ef8, textvariable=self.api_name_var, width=22).grid(row=0, column=1, sticky="ew", padx=(2, 8))
        ttk.Label(ef8, text="平台:").grid(row=0, column=2, sticky="w")
        ttk.Combobox(ef8, textvariable=self.api_platform_var, values=apis.PLATFORMS,
                     state="readonly", width=11).grid(row=0, column=3, sticky="w", padx=(2, 8))
        ttk.Label(ef8, text="倍率:").grid(row=0, column=4, sticky="w")
        ttk.Entry(ef8, textvariable=self.api_rate_var, width=8).grid(row=0, column=5, sticky="w")
        ttk.Label(ef8, text="地址:").grid(row=1, column=0, sticky="w")
        ttk.Entry(ef8, textvariable=self.api_url_var, width=44).grid(row=1, column=1, columnspan=4, sticky="ew", padx=(2, 8))
        ttk.Label(ef8, text="Key:").grid(row=2, column=0, sticky="w")
        self.api_key_entry = ttk.Entry(ef8, textvariable=self.api_key_var, width=44, show="•")
        self.api_key_entry.grid(row=2, column=1, columnspan=4, sticky="ew", padx=(2, 8))
        ttk.Button(ef8, text="显示/隐藏", command=self._toggle_api_key_visible).grid(row=2, column=5, sticky="w", padx=(2, 4))
        ttk.Button(ef8, text="💾 保存源", command=self._save_api_source).grid(row=2, column=6, sticky="w")
        ef8.columnconfigure(1, weight=1)

        # ===== Tab 9：桌面端切换（按源 key + 模型一键写入客户端；Codex 支持落盘，其余生成配置供复制）
        tab9 = ttk.Frame(nb)
        nb.add(tab9, text="桌面端切换")
        tab9.columnconfigure(0, weight=1)
        tab9.rowconfigure(2, weight=1)
        ttk.Label(tab9, text="选中转站源(Key) + 模型 → 点『一键切换』直接写入 Codex 配置与环境变量（自动备份，重启客户端生效）；其他客户端生成配置供复制。",
                  foreground="#1a5490").grid(row=0, column=0, sticky="w", padx=6, pady=(6, 2))

        sel9 = ttk.LabelFrame(tab9, text="选择：客户端 / 源 / 模型", padding=6)
        sel9.grid(row=1, column=0, sticky="ew", padx=6, pady=(0, 4))
        sel9.columnconfigure(1, weight=1)
        self.dc_client_var = tk.StringVar()
        self.dc_source_var = tk.StringVar()
        self.dc_model_var = tk.StringVar()
        self.dc_client_combo = ttk.Combobox(sel9, textvariable=self.dc_client_var, state="readonly", width=18)
        client_labels = ["{}｜{}".format(c[1], c[3]) for c in dc.CLIENTS]
        self.dc_client_combo["values"] = client_labels
        self.dc_client_combo.current(0)
        self.dc_client_combo.bind("<<ComboboxSelected>>", lambda e: self._gen_desktop_config())
        ttk.Label(sel9, text="客户端:").grid(row=0, column=0, sticky="w")
        self.dc_client_combo.grid(row=0, column=1, sticky="ew", padx=(2, 8))
        ttk.Label(sel9, text="接口根地址:").grid(row=1, column=0, sticky="w")
        self.dc_base_var = tk.StringVar(value=dc.DEFAULT_BASE)
        ttk.Entry(sel9, textvariable=self.dc_base_var, width=34).grid(row=1, column=1, sticky="ew", padx=(2, 8))
        ttk.Label(sel9, text="源(Key):").grid(row=2, column=0, sticky="w")
        self.dc_source_combo = ttk.Combobox(sel9, textvariable=self.dc_source_var, state="readonly")
        self.dc_source_combo.grid(row=2, column=1, sticky="ew", padx=(2, 8))
        ttk.Label(sel9, text="模型 ID:").grid(row=3, column=0, sticky="w")
        self.dc_model_combo = ttk.Combobox(sel9, textvariable=self.dc_model_var)
        self.dc_model_combo.grid(row=3, column=1, sticky="ew", padx=(2, 8))
        ttk.Button(sel9, text="↻ 刷新源/模型", command=self._refresh_dc_options).grid(row=0, column=2, padx=(2, 2))
        ttk.Button(sel9, text="⚙ 生成配置", command=self._gen_desktop_config).grid(row=2, column=2, padx=(2, 2))

        out9 = ttk.Frame(tab9)
        out9.grid(row=2, column=0, sticky="nsew", padx=6, pady=(0, 6))
        out9.columnconfigure(0, weight=1); out9.rowconfigure(1, weight=1)
        out9.columnconfigure(1, weight=1)

        cfgf = ttk.LabelFrame(out9, text="生成的配置 / 命令（复制后粘到客户端）", padding=6)
        cfgf.grid(row=0, column=0, sticky="nsew", padx=(0, 4))
        cfgf.columnconfigure(0, weight=1); cfgf.rowconfigure(0, weight=1)
        self.dc_config_text = tk.Text(cfgf, height=14, wrap="none", font=("Consolas", 10))
        self.dc_config_text.grid(row=0, column=0, sticky="nsew")
        dcsb = ttk.Scrollbar(cfgf, orient="vertical", command=self.dc_config_text.yview)
        dcsb.grid(row=0, column=1, sticky="ns")
        self.dc_config_text.configure(yscrollcommand=dcsb.set)

        info9 = ttk.LabelFrame(out9, text="填写字段 / 操作步骤", padding=6)
        info9.grid(row=0, column=1, sticky="nsew", padx=(4, 0))
        info9.columnconfigure(0, weight=1); info9.rowconfigure(0, weight=1)
        self.dc_info_text = tk.Text(info9, height=14, wrap="word")
        self.dc_info_text.grid(row=0, column=0, sticky="nsew")
        isb = ttk.Scrollbar(info9, orient="vertical", command=self.dc_info_text.yview)
        isb.grid(row=0, column=1, sticky="ns")
        self.dc_info_text.configure(yscrollcommand=isb.set)

        op9 = ttk.Frame(tab9, padding=(6, 2))
        op9.grid(row=3, column=0, sticky="ew")
        ttk.Button(op9, text="⚡ 一键切换（写入客户端）", command=self._one_click_apply).pack(side="left", padx=2)
        ttk.Button(op9, text="📋 复制配置", command=self._copy_dc_config).pack(side="left", padx=2)
        ttk.Button(op9, text="🔑 复制 Key", command=self._copy_dc_key).pack(side="left", padx=2)
        ttk.Button(op9, text="📖 打开教程", command=self._open_dc_doc).pack(side="left", padx=2)
        self.dc_status_var = tk.StringVar(value="")
        ttk.Label(op9, textvariable=self.dc_status_var, foreground="#8e44ad").pack(side="left", padx=10)

        # ===== Tab 10：大模型指纹检验（开源 Dubias / relaycheck，默认 3 题 + 分词器探针）
        tab10 = ttk.Frame(nb)
        nb.add(tab10, text="指纹检验")
        tab10.columnconfigure(0, weight=1)
        tab10.rowconfigure(2, weight=1)
        ttk.Label(tab10, text="开源大模型指纹验货（Dubias / relaycheck）：选中转源 + 声称模型 → 默认 3 题 + 分词器探针（约 ¥0.05/次）。仅点『开始检验』才发请求，Key 从本地私有配置读内存、不进命令行、不写报告。",
                  foreground="#1a5490").grid(row=0, column=0, sticky="w", padx=6, pady=(6, 2))

        sel10 = ttk.LabelFrame(tab10, text="检验对象 / 参数", padding=6)
        sel10.grid(row=1, column=0, sticky="ew", padx=6, pady=(0, 4))
        sel10.columnconfigure(1, weight=1)
        self.fp_source_var = tk.StringVar()
        self.fp_model_var = tk.StringVar(value="gpt-6.3-astra")
        self.fp_engine_var = tk.StringVar(value="引擎：自动")
        self.fp_effort_var = tk.StringVar(value="low")
        self.fp_repeat_var = tk.StringVar(value="1")
        self.fp_count_var = tk.StringVar(value="3")
        self.fp_tokenizer_var = tk.BooleanVar(value=True)
        self.fp_status_var = tk.StringVar(value="")

        ttk.Label(sel10, text="中转源(Key):").grid(row=0, column=0, sticky="w")
        self.fp_source_combo = ttk.Combobox(sel10, textvariable=self.fp_source_var, state="readonly")
        self.fp_source_combo.grid(row=0, column=1, sticky="ew", padx=(2, 8))
        ttk.Button(sel10, text="↻ 刷新源", command=self._refresh_fp_options).grid(row=0, column=2, padx=(2, 2))
        ttk.Label(sel10, textvariable=self.fp_engine_var, foreground="#8e44ad",
                  width=34).grid(row=0, column=3, sticky="w")

        ttk.Label(sel10, text="声称模型:").grid(row=1, column=0, sticky="w")
        self.fp_model_combo = ttk.Combobox(sel10, textvariable=self.fp_model_var, width=26)
        self.fp_model_combo.grid(row=1, column=1, sticky="w", padx=(2, 8))
        self.fp_model_combo.bind("<<ComboboxSelected>>", lambda e: self._fp_on_model_change())
        ttk.Label(sel10, text="effort:").grid(row=1, column=2, sticky="e")
        ttk.Entry(sel10, textvariable=self.fp_effort_var, width=8).grid(row=1, column=3, sticky="w", padx=(2, 4))
        ttk.Label(sel10, text="轮数:").grid(row=2, column=0, sticky="w")
        ttk.Spinbox(sel10, from_=1, to=10, width=5, textvariable=self.fp_repeat_var).grid(row=2, column=1, sticky="w", padx=(2, 8))
        ttk.Label(sel10, text="题数:").grid(row=2, column=2, sticky="e")
        ttk.Spinbox(sel10, from_=1, to=3, width=5, textvariable=self.fp_count_var).grid(row=2, column=3, sticky="w", padx=(2, 4))
        ttk.Checkbutton(sel10, text="分词器探针（独立硬证据，排除跨厂商冒充）",
                        variable=self.fp_tokenizer_var).grid(row=3, column=0, columnspan=3, sticky="w", pady=(2, 0))

        op10 = ttk.Frame(sel10)
        op10.grid(row=3, column=3, sticky="e")
        self.fp_run_btn = ttk.Button(op10, text="▶ 开始检验", command=self._fp_run)
        self.fp_run_btn.pack(side="left", padx=2)
        ttk.Button(op10, text="📋 复制结果", command=self._fp_copy_result).pack(side="left", padx=2)
        ttk.Button(op10, text="📖 口径说明", command=self._fp_explain).pack(side="left", padx=2)
        ttk.Label(sel10, textvariable=self.fp_status_var, foreground="#1a7a37").grid(
            row=4, column=0, columnspan=4, sticky="w", pady=(4, 0))

        res10 = ttk.Frame(tab10)
        res10.grid(row=2, column=0, sticky="nsew", padx=6, pady=(0, 6))
        res10.columnconfigure(0, weight=1)
        res10.rowconfigure(0, weight=1)
        res10.rowconfigure(1, weight=1)

        f10a = ttk.LabelFrame(res10, text="各轮判定（Dubias 闭集排名 / relaycheck 统计结论）", padding=6)
        f10a.grid(row=0, column=0, sticky="nsew", pady=(0, 4))
        f10a.columnconfigure(0, weight=1); f10a.rowconfigure(0, weight=1)
        fcols = ("round", "engine", "prediction", "probability", "top3", "tokenizer")
        self.fp_tv = ttk.Treeview(f10a, columns=fcols, show="headings", height=8)
        for c, t, w in zip(fcols, ("轮次", "引擎", "判定模型", "闭集置信度", "Top3 排名", "分词器"),
                           (56, 90, 170, 96, 300, 190)):
            self.fp_tv.heading(c, text=t)
            self.fp_tv.column(c, width=w, anchor="w")
        self.fp_tv.tag_configure("ok", foreground="#1e8449")
        self.fp_tv.tag_configure("warn", foreground="#b9770e")
        self.fp_tv.tag_configure("err", foreground="#c0392b")
        f10sb = ttk.Scrollbar(f10a, orient="vertical", command=self.fp_tv.yview)
        self.fp_tv.configure(yscrollcommand=f10sb.set)
        self.fp_tv.grid(row=0, column=0, sticky="nsew")
        f10sb.grid(row=0, column=1, sticky="ns")

        f10b = ttk.LabelFrame(res10, text="详细结果 / 分词器探针结论", padding=6)
        f10b.grid(row=1, column=0, sticky="nsew")
        f10b.columnconfigure(0, weight=1); f10b.rowconfigure(0, weight=1)
        self.fp_detail_text = tk.Text(f10b, height=10, wrap="word", font=("Consolas", 10))
        self.fp_detail_text.grid(row=0, column=0, sticky="nsew")
        f10dsb = ttk.Scrollbar(f10b, orient="vertical", command=self.fp_detail_text.yview)
        f10dsb.grid(row=0, column=1, sticky="ns")
        self.fp_detail_text.configure(yscrollcommand=f10dsb.set)

    # ------------------------------------------------------------ 日志/队列
    def log(self, msg, level="INFO"):
        text = write_log(msg, level)
        self.msgq.put(("log", text))

    def feedback(self, msg, level="info"):
        """每次用户操作都同时给顶栏即时回应 + 日志，保证点了有反应。"""
        self.action_var.set(msg)
        color = {"info": "#1a5490", "ok": "#1a7a37", "warn": "#b9770e", "err": "#c0392b"}.get(level, "#1a5490")
        self.action_lbl.configure(foreground=color)
        lv = {"info": "INFO", "ok": "OK", "warn": "WARN", "err": "ERROR"}.get(level, "INFO")
        self.log(msg, lv)

    def _autofit_tree(self, tree, min_w=52, max_w=320, sample_limit=400):
        """按表头+当前行内容自适应列宽（中文按 2 字符宽算）。
        只调列宽、不改数据；数值列能看全，超长内容截到 max_w 防止撑爆界面。"""
        if tree is None:
            return
        cols = list(tree["columns"])
        if not cols:
            return
        heads = {c: str(tree.heading(c, "text") or "") for c in cols}
        widths = {c: len(heads[c]) * 12 + 20 for c in cols}  # 表头（含中文）
        kids = tree.get_children()
        step = max(1, len(kids) // sample_limit) if len(kids) > sample_limit else 1
        for i in range(0, len(kids), step):
            vals = tree.item(kids[i], "values") or ()
            for c, v in zip(cols, vals):
                s = str(v if v is not None else "")
                # 中文/全角按 2 个西文字符宽估算
                w = sum(2 if ord(ch) > 127 else 1 for ch in s)
                widths[c] = max(widths[c], w * 8 + 16)
        for c in cols:
            tree.column(c, width=max(min_w, min(max_w, widths[c])))

    def _autofit_all(self):
        for name in ("rate_tv", "ch", "price_tv", "tv", "pv", "rec_tv",
                     "uc_tv", "src_tv", "api_src_tv", "fp_tv"):
            self._autofit_tree(getattr(self, name, None))

    def _pump(self):
        """后台线程只往队列塞结果，UI 更新统一在主线程做。"""
        try:
            while True:
                kind, payload = self.msgq.get_nowait()
                if kind == "log":
                    if self._log_matches_filter(payload):
                        self.logtxt.insert("end", payload + "\n")
                        self.logtxt.see("end")
                elif kind == "channels":
                    self.data = payload
                    self._render_channels()
                    self._render_rate_changes(payload.get("rate_changes") or [])
                    self._autofit_all()
                    self.log("渠道检测完成：总体 {}".format(payload.get("severity")))
                elif kind == "price":
                    self.feedback("模型广场价格已自动刷新：{} 个模型".format(payload.get("count", 0)), "ok")
                elif kind == "usage":
                    self._render_usage_cost()
                    self._autofit_tree(self.uc_tv)
                    self.feedback("/usage 已自动抓取 {} 条，实际计费比价已刷新".format(
                        payload.get("count", 0)), "ok")
                elif kind == "test":
                    for line in payload:
                        self.logtxt.insert("end", line + "\n")
                    self.logtxt.see("end")
                elif kind == "status":
                    self.status_var.set(payload)
                elif kind == "bg_done":
                    cb, payload = payload
                    cb(payload)
        except queue.Empty:
            pass
        self.root.after(150, self._pump)

    def _open_log(self):
        try:
            os.startfile(LOG)  # noqa: S606  Windows 打开文本，非外部执行命令
        except OSError:
            self.feedback("日志文件尚未生成", "warn")

    def _log_matches_filter(self, ln):
        """一行日志是否匹配当前级别/关键词筛选。"""
        if not hasattr(self, "log_level_var"):
            return True
        lvl = self.log_level_var.get()
        kw = self.log_search_var.get().strip().lower()
        if lvl != "全部":
            tag = "INFO"
            if ln.startswith("[") and "]" in ln:
                rest = ln.split("]", 1)[1]
                if rest.startswith("["):
                    tag = rest[1:].split("]", 1)[0]
            if tag != lvl:
                return False
        if kw and kw not in ln.lower():
            return False
        return True

    def _filtered_log_lines(self):
        """从 controller.log 读全部行，按级别 + 关键词筛选。"""
        try:
            with open(LOG, encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            return []
        return [ln for ln in lines if self._log_matches_filter(ln)]

    def _load_log_file(self):
        """按当前筛选条件把文件日志载入显示区。"""
        lines = self._filtered_log_lines()
        self.logtxt.delete("1.0", "end")
        if lines:
            self.logtxt.insert("end", "\n".join(lines) + "\n")
        self.logtxt.see("end")
        self.log_count_var.set("{} 行".format(len(lines)))
        self.feedback("日志筛选完成：{} 行（级别 {}）".format(len(lines), self.log_level_var.get()))

    def _export_log(self):
        """把当前筛选结果导出为 TXT（另存到软件目录）。"""
        lines = self._filtered_log_lines()
        if not lines:
            self.feedback("没有可导出的日志", "warn")
            return
        name = "controller-export-{}.txt".format(datetime.now().strftime("%Y%m%d_%H%M%S"))
        path = os.path.join(BASE_DIR, name)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            self.feedback("日志已导出：{}（{} 行）".format(name, len(lines)), "ok")
        except OSError as exc:
            self.feedback("导出失败：{}".format(exc), "err")

    def _clear_log_view(self):
        """只清空显示区，不删磁盘日志文件（避免误删历史）。"""
        self.logtxt.delete("1.0", "end")
        self.log_count_var.set("显示已清空（文件保留）")
        self.feedback("已清空日志显示区，磁盘文件未删除", "warn")

    # ------------------------------------------------------------ 自动刷新
    def _toggle_auto(self):
        if self.auto_var.get():
            self.feedback("已开启自动检测（每 20 分钟）", "ok")
            self.auto_job = self.root.after(1200000, self._auto_tick)
        else:
            if self.auto_job:
                self.root.after_cancel(self.auto_job)
                self.auto_job = None
            self.feedback("已关闭自动检测", "warn")

    def _auto_tick(self):
        if self.auto_var.get():
            self.refresh_channels()
            self.auto_job = self.root.after(1200000, self._auto_tick)

    # ------------------------------------------------------------ 价格刷新
    def auto_refresh_prices_if_stale(self):
        """价格缓存超过 24h 自动抓两站模型广场；24h 内直接跳过。"""
        try:
            doc = mp.load_json(mp.CACHE, {})
            fetched = doc.get("fetched_at")
            if fetched:
                from datetime import datetime as _dt
                age = (_dt.now() - _dt.strptime(fetched, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600
                if age < mp.CACHE_TTL_HOURS:
                    return {"status": "skip", "count": len(doc.get("prices") or {})}
            new = mp.fetch()
            return {"status": "ok", "count": len(new.get("prices") or {}), "doc": new}
        except Exception as exc:
            return {"status": "error", "error": str(exc)[:200]}

    def auto_refresh_benchlm_if_stale(self):
        """BenchLM 实时能力榜缓存超过 24h 自动抓；失败保留旧缓存，不影响检测。"""
        try:
            old = blm.load_json(blm.CACHE, {})
            if not blm.is_stale(old):
                return {"status": "skip", "count": old.get("count") or len(old.get("models") or {})}
            doc, status = blm.refresh(force=False)
            if status == "error":
                return {"status": "error", "error": status.split(":", 1)[-1]}
            return {"status": "ok", "count": doc.get("count") or len(doc.get("models") or {}),
                    "source_updated": doc.get("source_updated")}
        except Exception as exc:
            return {"status": "error", "error": str(exc)[:200]}

    def _apply_price_doc(self, doc):
        self.price_doc = doc
        self._rebuild_price_rows()
        self._render_prices()
        self._render_models()
        self._render_recommend()
        self._draw_chart()

    def refresh_prices(self):
        """手动强制抓两站模型广场官方价，后台执行，不卡界面。"""
        self.feedback("价格刷新中：登录两站抓模型广场官方价…")

        def job():
            doc = mp.fetch()
            bdoc, bstat = blm.refresh(force=True)
            return doc, bdoc, bstat

        def done(result):
            doc, bdoc, bstat = result
            self._apply_price_doc(doc)
            n = len(doc.get("prices") or {})
            extra = ""
            if bstat in ("ok", "forced"):
                self._render_recommend()
                self._draw_chart()
                extra = "，BenchLM 实时榜已更新 {} 个模型".format(
                    bdoc.get("count") or len(bdoc.get("models") or {}))
            elif str(bstat).startswith("error"):
                extra = "，BenchLM 榜刷新失败（保留旧缓存）"
            self.feedback("价格已刷新：{} 个模型官方价，按你的分组倍率折算每千 token{}".format(n, extra), "ok")

        self._run_bg(job, done, "价格刷新失败")

    # ------------------------------------------------------------ 渠道检测
    def refresh_channels(self):
        self.status_var.set("检测中…")
        self.feedback("检测中：登录两站读渠道与分组（只读，不发 chat 请求）…")

        def job():
            accounts = load_json(cc.ACCOUNTS, {})
            cc.SITE_URL = {k: accounts[k]["base_url"] for k in ("checkin", "lottery") if k in accounts}
            try:
                data = cc.check_all()
                # 模型广场价格缓存超过 24h 自动刷新；失败不影响渠道检测
                data["_price_fetch"] = self.auto_refresh_prices_if_stale()
                # BenchLM 实时能力榜超过 24h 自动刷新；失败保留旧缓存，不影响渠道检测
                data["_benchlm_fetch"] = self.auto_refresh_benchlm_if_stale()
                # /usage 明细缓存过期时自动抓取，供「实际计费比价」页使用；失败不影响渠道检测
                data["_usage_fetch"] = self.auto_fetch_usage_if_stale()
                # 默认中转站源只读探测（GET /models），结果给「中转站源」页显示
                data["_api_source"] = self.probe_default_source()
                return ("ok", data)
            except Exception as exc:
                err = str(exc)
                if "auth/login" in err or "登录失败" in err or "401" in err or "403" in err:
                    return ("login_error", {"error": err, "accounts": accounts})
                raise

        def done(result):
            kind, payload = result
            if kind == "login_error":
                self.status_var.set("登录失败")
                self.feedback("站点登录失败：请在弹窗中修改网站/邮箱/密码后重试", "err")
                self._show_login_editor(payload["error"], payload.get("accounts") or {})
                return
            data = payload
            sev = data.get("severity")
            color = {"OK": "#1a7a37", "WARNING": "#b9770e", "CRITICAL": "#c0392b"}.get(sev, "#555")
            self.status_var.set("总体 {}".format(sev))
            self.status_lbl.configure(foreground=color)
            self.msgq.put(("channels", data))
            # 更新 key→分组索引并重刷档位下拉，让「中转站源」按 key 显示真实分组
            self._key_index = data.get("key_index") or {}
            self._refresh_tiers()
            synced = data.get("ladder_synced") or []
            if synced:
                self._reload_cfg_after_sync(synced)
            if data.get("ladder_sync_error"):
                self.msgq.put(("log", "[{}] 切换档位倍率同步失败：{}".format(
                    datetime.now().strftime("%H:%M:%S"), data["ladder_sync_error"])))
            pf = data.get("_price_fetch") or {}
            if pf.get("status") == "ok":
                self._apply_price_doc(pf["doc"])
                self.msgq.put(("price", pf))
            elif pf.get("status") == "error":
                self.msgq.put(("log", "[{}] 价格自动刷新失败：{}".format(
                    datetime.now().strftime("%H:%M:%S"), pf.get("error"))))
            bf = data.get("_benchlm_fetch") or {}
            if bf.get("status") == "ok":
                self._render_recommend()
                self._draw_chart()
                self.msgq.put(("log", "[{}] BenchLM 实时榜已更新：{} 个模型（来源 {}）".format(
                    datetime.now().strftime("%H:%M:%S"), bf.get("count"),
                    bf.get("source_updated") or "-")))
            elif bf.get("status") == "error":
                self.msgq.put(("log", "[{}] BenchLM 实时榜刷新失败（保留旧缓存）：{}".format(
                    datetime.now().strftime("%H:%M:%S"), bf.get("error"))))
            uf = data.get("_usage_fetch") or {}
            if uf.get("status") == "ok":
                self.msgq.put(("usage", uf))
            elif uf.get("status") == "error":
                self.msgq.put(("log", "[{}] /usage 自动抓取失败：{}".format(
                    datetime.now().strftime("%H:%M:%S"), uf.get("error"))))
            probe = data.get("_api_source") or {}
            if hasattr(self, "api_src_status_var"):
                if probe.get("name"):
                    text = ("OK  HTTP {}  {} 个模型".format(probe.get("status"), probe.get("models"))
                            if probe.get("ok") else "FAIL  HTTP {}  {}".format(
                                probe.get("status"), str(probe.get("error"))[:50]))
                    self.api_src_status_var.set("默认源「{}」探测：{}".format(probe["name"], text))
                else:
                    self.api_src_status_var.set("默认源：未设置（可在『中转站源』页添加）")
            self.feedback("检测完成：总体 {}（渠道表已刷新{}{}）".format(
                sev, "，/usage 已更新" if uf.get("status") == "ok" else "",
                "，默认源{}".format("OK" if probe.get("ok") else "FAIL") if probe.get("name") else ""),
                "ok" if sev == "OK" else "warn")

        self._run_bg(job, done, "渠道检测失败")

    def _show_login_editor(self, error, accounts):
        """登录失败时在界面内修改站点地址/邮箱/密码；保存后备份配置并重试检测。"""
        failed_keys = []
        for key in ("checkin", "lottery"):
            cfg = accounts.get(key) or {}
            base = str(cfg.get("base_url") or "")
            if base and base in str(error):
                failed_keys.append(key)
        if not failed_keys:
            failed_keys = [k for k in ("checkin", "lottery") if isinstance(accounts.get(k), dict)]
        if not failed_keys:
            self.feedback("accounts.json 中没有可用站点配置，无法弹出修改窗口", "err")
            return

        win = tk.Toplevel(self.root)
        win.title("登录失败 - 修改站点配置")
        win.transient(self.root)
        win.resizable(False, False)
        win.grab_set()

        head = "站点登录失败，请核对网站地址和账号密码：\n" + str(error)[:240]
        ttk.Label(win, text=head, foreground="#c0392b", wraplength=600,
                  justify="left").pack(fill="x", padx=14, pady=(12, 6))

        entries = {}
        for key in failed_keys:
            cfg = accounts.get(key) or {}
            name = cfg.get("name") or ("签到站" if key == "checkin" else "抽奖站")
            box = ttk.LabelFrame(win, text=name)
            box.pack(fill="x", padx=14, pady=6)

            row = ttk.Frame(box)
            row.pack(fill="x", padx=8, pady=4)
            ttk.Label(row, text="网站地址", width=10).pack(side="left")
            ent = ttk.Entry(row)
            ent.insert(0, cfg.get("base_url") or "")
            ent.pack(side="left", fill="x", expand=True)
            entries[(key, "base_url")] = ent

            row = ttk.Frame(box)
            row.pack(fill="x", padx=8, pady=4)
            ttk.Label(row, text="邮箱", width=10).pack(side="left")
            ent = ttk.Entry(row)
            ent.insert(0, cfg.get("email") or "")
            ent.pack(side="left", fill="x", expand=True)
            entries[(key, "email")] = ent

            row = ttk.Frame(box)
            row.pack(fill="x", padx=8, pady=4)
            ttk.Label(row, text="密码", width=10).pack(side="left")
            pwd = ttk.Entry(row, show="*")
            pwd.insert(0, cfg.get("password") or "")
            pwd.pack(side="left", fill="x", expand=True)
            ttk.Button(row, text="显示/隐藏", width=10,
                       command=lambda p=pwd: p.configure(show="" if p.cget("show") == "*" else "*")
                       ).pack(side="left", padx=6)
            entries[(key, "password")] = pwd

        def save():
            doc = load_json(cc.ACCOUNTS, {})
            for key in failed_keys:
                base = entries[(key, "base_url")].get().strip().rstrip("/")
                email = entries[(key, "email")].get().strip()
                password = entries[(key, "password")].get()
                if not base or not email or not password:
                    self.feedback("网站地址、邮箱、密码都不能为空", "err")
                    return
                slot = doc.setdefault(key, {})
                slot["base_url"] = base
                slot["email"] = email
                slot["password"] = password
            backup = cc.ACCOUNTS + ".bak." + datetime.now().strftime("%Y%m%d_%H%M%S")
            try:
                shutil.copy2(cc.ACCOUNTS, backup)
                atomic_json(cc.ACCOUNTS, doc)
            except OSError as exc:
                self.feedback("保存站点配置失败：{}".format(exc), "err")
                return
            self.feedback("站点配置已保存（备份 {}），正在重新检测".format(os.path.basename(backup)), "ok")
            win.destroy()
            self.refresh_channels()

        def cancel():
            self.feedback("已取消修改站点配置", "warn")
            win.destroy()

        bar = ttk.Frame(win)
        bar.pack(fill="x", padx=14, pady=(6, 14))
        ttk.Button(bar, text="保存并重试", command=save).pack(side="right", padx=6)
        ttk.Button(bar, text="取消", command=cancel).pack(side="right")

        win.update_idletasks()
        w, h = win.winfo_width(), win.winfo_height()
        x = self.root.winfo_x() + max(0, (self.root.winfo_width() - w) // 2)
        y = self.root.winfo_y() + max(0, (self.root.winfo_height() - h) // 2)
        win.geometry("+{}+{}".format(x, y))

    def _render_channels(self):
        self.ch.delete(*self.ch.get_children())
        if not self.data:
            if hasattr(self, "ch_lf"):
                self.ch_lf.configure(text="渠道状态 · 已匹配我的密钥分组")
            return
        degr_mine = 0
        degr_all = 0
        # "在用"= 已配置进 models.json 的模型；渠道行按模型 id 判定，排在列表前面
        in_use_ids = {str(m.get("id") or "") for m in (getattr(self, "models", None) or [])}
        rows = []
        for key, result in (self.data.get("sites") or {}).items():
            sname = self.site_by_key.get(key, {}).get("name", key)
            groups = result.get("groups") or []
            for row in result.get("rate_matrix") or []:
                g = cc.match_group(row.get("group_name") or "", groups, row.get("group_id"))
                mygroup = g["name"] if g else "-"
                label = mygroup if g else (row.get("group_name") or "-")
                health = row.get("health") or "-"
                tag = "mine" if g else ""
                if health in ("critical", "error"):
                    tag = "bad"
                elif health in ("warning", "degraded"):
                    tag = "warn"

                # 降级提醒：对齐站点 /monitor —— 当前 degraded 或近 24h timeline 出现过 degraded
                degr_now = bool(row.get("degraded_now"))
                degr_n = int(row.get("degraded_n") or 0)
                if degr_now or degr_n:
                    degr_all += 1
                    if g:
                        degr_mine += 1
                    degr_text = "当前降级" if degr_now else "近24h {} 次".format(degr_n)
                    # 追加 tag 覆盖行色（后一个 tag 生效）
                    tag = "degr_now" if degr_now else "degr_recent"
                else:
                    degr_text = "-"
                model = row.get("model") or "-"
                values = (
                    sname, mygroup, row.get("platform") or "-", model,
                    cc.pct(row.get("success")), cc.health_label(health), degr_text)
                blob = " ".join(str(x) for x in (
                    sname, mygroup, row.get("group_name") or "",
                    row.get("platform") or "", model)).lower()
                rows.append({"values": values, "tag": tag, "label": label,
                             "mine": bool(g), "degr": bool(degr_now or degr_n), "blob": blob,
                             "in_use": model in in_use_ids})

        # 下拉选项随检测结果更新；若原选中项已消失则回退到「全部」
        names = sorted({r["label"] for r in rows if r["label"] != "-"})
        choices = ("全部", "只看我的") + tuple(names)
        if hasattr(self, "ch_filter_cb"):
            cur = self.ch_filter_var.get()
            self.ch_filter_cb.configure(values=choices)
            if cur not in choices:
                self.ch_filter_var.set("全部")
        sel = self.ch_filter_var.get() if hasattr(self, "ch_filter_var") else "全部"
        kw = (self.ch_search_var.get() if hasattr(self, "ch_search_var") else "").strip().lower()
        only_degr = bool(self.ch_only_degr_var.get()) if hasattr(self, "ch_only_degr_var") else False

        # 排序：在用模型(models.json 已配置)优先 → 其中"我的分组"再优先 → 其余保持原顺序
        rows.sort(key=lambda r: (not r.get("in_use"), not r.get("mine")))

        shown = 0
        for r in rows:
            if sel == "只看我的" and not r["mine"]:
                continue
            if sel not in ("全部", "只看我的") and r["label"] != sel:
                continue
            if only_degr and not r["degr"]:
                continue
            if kw and kw not in r["blob"]:
                continue
            self.ch.insert("", "end", values=r["values"], tags=(r["tag"],))
            shown += 1
        if hasattr(self, "ch_lf"):
            n_use = sum(1 for r in rows if r.get("in_use"))
            self.ch_lf.configure(text="渠道状态(在用优先) · 显示 {}/{} · 在用 {} · 我的 {} · 降级提醒 我的 {} / 全部 {}".format(
                shown, len(rows), n_use, sum(1 for r in rows if r["mine"]), degr_mine, degr_all))
        self._autofit_tree(self.ch)

    def _clear_channel_filter(self):
        self.ch_filter_var.set("全部")
        self.ch_search_var.set("")
        self.ch_only_degr_var.set(False)
        self._render_channels()

    def _reload_cfg_after_sync(self, synced):
        """站点调价已写回 route_config.json：重载配置并重绘切换/价格/推荐页。"""
        self.cfg = load_json(CFG, {})
        self.platforms = list((self.cfg.get("platforms") or {}).keys())
        if hasattr(self, "plat_cb"):
            self.plat_cb.configure(values=self.platforms)
            if self.platforms and self.plat_var.get() not in self.platforms:
                self.plat_var.set(self.platforms[0])
                self.plat_cb.current(0)
        self._rebuild_price_rows()
        self._refresh_tiers()
        self._render_models()
        self._render_prices()
        self._render_recommend()
        if hasattr(self, "rate_lf"):
            self.rate_lf.configure(text="组倍率变动提醒 · 站点调价（红=降价/降到最低，绿=涨价）"
                                        + ("  |  已同步 {} 个档位到切换页".format(len(synced)) if synced else ""))
        names = "、".join("{} ×{}→×{}".format(s["group"], s["old"], s["new"]) for s in synced[:4])
        self.log("切换档位已按站点实时倍率同步 {} 项：{}{}".format(
            len(synced), names, "…" if len(synced) > 4 else ""))
        self.feedback("站点调价已同步到切换档位（{} 项），价格/差价已重算".format(len(synced)), "ok")

    def _last_ladder_sync(self):
        """读取最近一次「站点倍率→切换档位」同步清单。"""
        try:
            return cc.load_rate_history().get("last_ladder_sync") or []
        except Exception:
            return []

    def _render_rate_changes(self, changes=None):
        """顶部组倍率变动提醒条。changes=None 时从 rate_history 的 last_changes 读（启动即显示上次结果）。"""
        if not hasattr(self, "rate_tv"):
            return
        if hasattr(self, "rate_lf"):
            sync_n = len(self._last_ladder_sync())
            self.rate_lf.configure(text="组倍率变动提醒 · 站点调价（红=降价/降到最低，绿=涨价）"
                                        + ("  |  已同步 {} 个档位到切换页".format(sync_n) if sync_n else ""))
        self.rate_tv.delete(*self.rate_tv.get_children())
        if changes is None:
            changes = cc.load_rate_history().get("last_changes") or []
        if not changes:
            self.rate_tv.insert("", "end", values=(
                "—", "暂无变动记录：点『刷新检测』对比站点分组倍率", "-", "-", "-", "-"))
            return
        sname = {"checkin": "签到站", "lottery": "抽奖站"}
        for c in changes:
            old, new = c.get("old"), c.get("new")
            pct = c.get("pct") or 0
            change = "{}→{}  {:+.1f}%".format(old, new, pct)
            if c.get("to_lowest"):
                flag, tag = "★降到最低", "rate_low"
            elif c.get("direction") == "down":
                flag, tag = "↓降价", "rate_down"
            else:
                flag, tag = "↑涨价", "rate_up"
            self.rate_tv.insert("", "end", values=(
                sname.get(c.get("site"), c.get("site")), c.get("group") or "-",
                old, new, change, flag), tags=(tag,))
        self._autofit_tree(self.rate_tv)

    # ------------------------------------------------------------ 模型表
    def _render_models(self):
        self.tv.delete(*self.tv.get_children())
        cfg = self.cfg
        locked = set(cfg.get("locked_keys") or [])
        pinned = set(cfg.get("pinned_model_ids") or [])
        target = self._chosen_tier()
        target_plat = target.get("platform") if target else None
        target_rate = float(target.get("rate")) if target and target.get("rate") is not None else None
        prices = (self.price_doc.get("prices") or {})

        # 已接入模型（models.json）按 id 索引；未接入的用广场官方价 + 平台默认档展示
        connected = {m.get("id"): m for m in self.models}
        plat_order = list((cfg.get("platforms") or {}).keys())
        others_order = ["grok", "zhipu", "gemini", "deepseek"]
        order = {p: i for i, p in enumerate(plat_order + others_order)}

        def sort_key(mid):
            meta = prices.get(mid) or {}
            plat = meta.get("platform") or "-"
            return (order.get(plat, 99), mid.lower())  # 按平台聚在一起，再按名字排

        for mid in sorted(prices.keys(), key=sort_key):
            meta = prices.get(mid) or {}
            plat = meta.get("platform") or "-"
            official = meta

            m = connected.get(mid)
            if m:
                key = m.get("apiKey") or ""
                tier = tier_of_key(cfg, key)
                label = tier_display(tier)
                pr = self.price_rows.get(mid) or {}
                price_text = "{} / {}".format(pr.get("input_text", "-"), pr.get("output_text", "-"))
                status = "已接入"
                key_text, url_text = mask(key), m.get("url") or ""
                p = self.pending.get(mid)
                mark = "●" if p else "○"
                if p:
                    tags = ("pending",)
                elif key in locked or mid in pinned:
                    tags = ("locked",)
                else:
                    tags = ()
            else:
                # 未接入：按该平台最低倍率档给参考价，供比价
                label = "未接入"
                ladder = cfg.get("platforms", {}).get(plat, [])
                ref_rate = min((float(t.get("rate") or 0) for t in ladder), default=None) if ladder else None
                ref_in = mp.per_k_token(official.get("input_price"), ref_rate)
                ref_out = mp.per_k_token(official.get("output_price"), ref_rate)
                price_text = "{} / {}".format(
                    mp.fmt_price(ref_in) if ref_in is not None else "-",
                    mp.fmt_price(ref_out) if ref_out is not None else "-")
                status = "未接入"
                key_text = url_text = "-"
                mark = " "
                tags = ("offline",)

            # 目标差价（仅已接入 + 同平台 + 有当前档位）
            diff_text = "-"
            if m and target and target_plat == plat and target_rate is not None:
                cur_tier = tier_of_key(cfg, m.get("apiKey"))
                if cur_tier and cur_tier.get("rate") is not None:
                    cur_rate = float(cur_tier.get("rate") or 0)
                    if abs(target_rate - cur_rate) < 1e-9:
                        diff_text = "同倍率"
                    else:
                        d_in = mp.per_k_token(official.get("input_price"), target_rate - cur_rate)
                        d_out = mp.per_k_token(official.get("output_price"), target_rate - cur_rate)
                        d_in = d_in * mp.USD_TO_CNY if d_in is not None else None
                        d_out = d_out * mp.USD_TO_CNY if d_out is not None else None
                        if d_in is not None and d_out is not None:
                            diff_text = "{} / {}".format(
                                "¥{:+.5f}".format(d_in), "¥{:+.5f}".format(d_out))
                            tags = ("dear",) if d_in > 0 else ("cheap",)

            self.tv.insert("", "end", values=(
                mark, mid, plat, status, label, price_text, diff_text, key_text, url_text),
                tags=tags)
        self._autofit_tree(self.tv)

    # ------------------------------------------------------------ 数据源设置
    def _render_sources(self, keep=False):
        """数据源设置页：列出所有榜，勾选启用 + 顺序=优先级。
        keep=True 时用现有 _src_list 重绘（不重读磁盘，避免覆盖未保存的改动）。"""
        if not hasattr(self, "src_tv"):
            return
        self.src_tv.delete(*self.src_tv.get_children())
        if not keep or not getattr(self, "_src_list", None):
            srcs, _, _ = mrec.load_sources()
            self._src_list = [dict(s) for s in srcs]  # 工作副本，保存才写盘
        for s in self._src_list:
            src = mrec._ALL_BOARDS.get(s["key"], ("", "", ""))[2]
            self.src_tv.insert("", "end", values=(
                "✔" if s["enabled"] else "—", s["name"], s["unit"], src),
                tags=("on" if s["enabled"] else "off",))
        n_on = sum(1 for s in self._src_list if s["enabled"])
        self.src_status_var.set("已启用 {}/{} 个榜".format(n_on, len(self._src_list)))
        self._autofit_tree(self.src_tv)

    def _toggle_source_row(self, event=None):
        sel = self.src_tv.selection()
        if not sel:
            self.feedback("先选中一个数据源", "warn")
            return
        i = self.src_tv.index(sel[0])
        self._src_list[i]["enabled"] = not self._src_list[i]["enabled"]
        self._render_sources(keep=True)
        # 保持选中
        kids = self.src_tv.get_children()
        if i < len(kids):
            self.src_tv.selection_set(kids[i])

    def _move_source(self, delta):
        sel = self.src_tv.selection()
        if not sel:
            self.feedback("先选中一个数据源", "warn")
            return
        i = self.src_tv.index(sel[0])
        j = i + delta
        if j < 0 or j >= len(self._src_list):
            return
        self._src_list[i], self._src_list[j] = self._src_list[j], self._src_list[i]
        self._render_sources(keep=True)
        kids = self.src_tv.get_children()
        if j < len(kids):
            self.src_tv.selection_set(kids[j])

    def _all_sources(self, enabled):
        for s in self._src_list:
            s["enabled"] = enabled
        self._render_sources(keep=True)

    def _save_sources(self):
        n_on = sum(1 for s in self._src_list if s.get("enabled"))
        if n_on == 0:
            self.feedback("至少启用一个数据源", "warn")
            return
        try:
            bonus = float(self.bonus_var.get())
        except (ValueError, AttributeError, TypeError):
            bonus = mrec.DEFAULT_NEW_GEN_BONUS_PCT
        bonus = min(max(bonus, 0.0), 30.0)
        self.bonus_var.set("{:g}".format(bonus))
        mrec.save_sources(self._src_list, {"new_generation_bonus_pct": bonus})
        # 刷新模块级 BOARDS/KIND_RANK（图表下拉 + 推荐优先级）
        mrec.BOARDS = mrec.active_boards()
        mrec.KIND_RANK = mrec.load_sources()[2]
        self._render_sources()
        self._render_recommend()
        # 重建图表下拉选项（只列启用的榜）
        if hasattr(self, "chart_board_combo"):
            keys = list(mrec.BOARDS.keys())
            self._board_keys = keys
            names = ["{}={}".format(k, v[0]) for k, v in mrec.BOARDS.items()]
            self.chart_board_combo.configure(values=names)
            old = self.chart_board_var.get().split("=")[0]
            pick = old if old in keys else (keys[0] if keys else "")
            self.chart_board_var.set("{}={}".format(pick, mrec.BOARDS[pick][0]) if pick else "")
        self._draw_chart()
        self.feedback("数据源已保存：启用 {} 个榜，新代加成 +{:g}%/代，推荐/图表已刷新".format(
            n_on, bonus), "ok")
        self.src_status_var.set("已保存 ✔ 启用 {}/{} · 新代+{:g}%/代".format(
            n_on, len(self._src_list), bonus))

    # ------------------------------------------------------------ API 中转站源
    def _render_api_sources(self):
        if not hasattr(self, "api_src_tv"):
            return
        self.api_src_tv.delete(*self.api_src_tv.get_children())
        doc = apis.load_sources()
        self._api_src_doc = doc
        for src in doc["sources"]:
            is_def = src.get("name") == doc.get("default")
            self.api_src_tv.insert("", "end", values=(
                "★" if is_def else "", src.get("name") or "-", apis.guess_platform(src),
                src.get("url") or "-", apis.mask_key(src.get("key")), src.get("rate") or "-"),
                tags=("is_default",) if is_def else ())
        self.api_src_status_var.set("共 {} 个源 · 默认：{}".format(
            len(doc["sources"]), doc.get("default") or "未设置"))
        self._autofit_tree(self.api_src_tv)

    def _import_keys_from_sites(self):
        """登录 accounts 里所有站点，读 /keys 把每把 key 按真实分组自动加入/更新源配置。"""
        self.api_src_status_var.set("登录中，读取全部站点的 Key…")

        def work():
            try:
                r = apis.import_keys_from_accounts(cc.load_accounts(), timeout=30)
                def done():
                    self._render_api_sources()
                    self._refresh_tiers()
                    msg = "读取完成：新增 {} · 更新 {} · 共 {} 个源".format(
                        len(r["added"]), len(r["updated"]), r["total"])
                    if r["errors"]:
                        msg += " · 失败：{}".format("；".join(r["errors"])[:120])
                    self.api_src_status_var.set(msg)
                    self.feedback(msg, "warn" if r["errors"] else "ok")
                    self.log("[SOURCE] import keys: +{}~{} ={} errs={}".format(
                        len(r["added"]), len(r["updated"]), r["total"], len(r["errors"])))
                self.after(0, done)
            except Exception as exc:
                def fail():
                    self.api_src_status_var.set("读取失败：{}".format(str(exc)[:80]))
                    self.feedback("读取站点 Key 失败：{}".format(str(exc)[:120]), "err")
                self.after(0, fail)

        threading.Thread(target=work, daemon=True).start()

    def _selected_api_source(self):
        sel = self.api_src_tv.selection()
        if not sel:
            self.feedback("先选中一个中转站源", "warn")
            return None
        doc = getattr(self, "_api_src_doc", apis.load_sources())
        idx = self.api_src_tv.index(sel[0])
        sources = doc.get("sources") or []
        return sources[idx] if idx < len(sources) else None

    def _fill_api_src_form_from_sel(self, event=None):
        src = self._selected_api_source()
        if not src:
            return
        self.api_name_var.set(src.get("name") or "")
        self.api_platform_var.set(apis.guess_platform(src))
        self.api_url_var.set(src.get("url") or "")
        self.api_key_var.set(src.get("key") or "")
        self.api_rate_var.set(str(src.get("rate") or ""))
        self.feedback("已把「{}」填入编辑框，改完点『保存源』".format(src.get("name")))

    def _toggle_api_key_visible(self):
        cur = self.api_key_entry.cget("show")
        self.api_key_entry.configure(show="" if cur == "•" else "•")

    def _save_api_source(self):
        name = self.api_name_var.get().strip()
        url = self.api_url_var.get().strip().rstrip("/")
        key = self.api_key_var.get().strip()
        if not name or not url or not key:
            self.feedback("名称/地址/Key 都不能为空", "warn")
            return
        if not url.startswith("http"):
            self.feedback("地址必须以 http:// 或 https:// 开头", "warn")
            return
        rate_raw = self.api_rate_var.get().strip()
        rate = None
        if rate_raw:
            try:
                rate = float(rate_raw)
            except ValueError:
                self.feedback("倍率必须是数字，如 0.035", "warn")
                return
        doc = apis.load_sources()
        src = {"name": name, "platform": self.api_platform_var.get().strip() or "openai",
               "url": url, "key": key, "rate": rate}
        replaced = False
        for i, old in enumerate(doc["sources"]):
            if old.get("name") == name:
                doc["sources"][i] = src
                replaced = True
                break
        if not replaced:
            doc["sources"].append(src)
        if not doc.get("default"):
            doc["default"] = name
        try:
            apis.save_sources(doc)
        except Exception as exc:
            self.feedback("保存源失败：{}".format(str(exc)[:160]), "err")
            return
        self._render_api_sources()
        self._refresh_tiers()
        self.feedback("已{}源「{}」；切换档位候选已刷新".format("更新" if replaced else "保存", name), "ok")
        self.log("[SOURCE] saved {} @ {} key={}".format(name, url, apis.mask_key(key)))

    def _delete_api_source(self):
        src = self._selected_api_source()
        if not src:
            return
        doc = apis.load_sources()
        doc["sources"] = [s for s in doc["sources"] if s.get("name") != src.get("name")]
        if doc.get("default") == src.get("name"):
            doc["default"] = doc["sources"][0]["name"] if doc["sources"] else ""
        apis.save_sources(doc)
        self._render_api_sources()
        self._refresh_tiers()
        self.feedback("已删除源「{}」".format(src.get("name")), "warn")

    def _set_default_api_source(self):
        src = self._selected_api_source()
        if not src:
            return
        doc = apis.load_sources()
        doc["default"] = src.get("name")
        apis.save_sources(doc)
        self._render_api_sources()
        self.feedback("默认源已设为「{}」（下次检测会探测它）".format(src.get("name")), "ok")

    def _fill_custom_from_api_source(self):
        src = self._selected_api_source()
        if not src:
            return
        self.custom_url_var.set(src.get("url") or "")
        self.custom_key_var.set(src.get("key") or "")
        self.custom_result_var.set("已填入「{}」的地址与 Key；填模型后点『测试这个』。".format(src.get("name")))
        self.feedback("已把源「{}」填入自定义实测".format(src.get("name")))

    def _probe_selected_api_source(self):
        src = self._selected_api_source()
        if not src:
            return
        self.api_src_status_var.set("探测中…")

        def work():
            r = apis.probe_source(src)

            def done():
                text = ("OK  HTTP {}  {}s  {} 个模型".format(r["status"], r["sec"], r["models"])
                        if r["ok"] else
                        "FAIL  HTTP {}  {}s  {}".format(r["status"], r["sec"], r["error"][:60]))
                self.api_src_status_var.set("「{}」{}".format(src.get("name"), text))
                self.feedback("探测源「{}」{}".format(src.get("name"), "OK" if r["ok"] else "FAIL"),
                              "ok" if r["ok"] else "err")
            self.after(0, done)

        threading.Thread(target=work, daemon=True).start()

    def probe_default_source(self):
        """检测线程调用：探测默认源，结果写进检测数据；不弹窗、不发 chat 请求。"""
        src = apis.default_source()
        if not src:
            return {"name": "", "ok": False, "status": 0, "sec": 0, "models": 0,
                    "error": "未设置默认源"}
        r = apis.probe_source(src)
        r["name"] = src.get("name") or ""
        return r

    # ------------------------------------------------------------ 大模型指纹检验
    FP_MODEL_CHOICES = (
        "gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.2-astra",
        "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-astra",
        "gpt-5.6-luna", "claude-opus-5.6",
    )

    def _refresh_fp_options(self):
        """刷新指纹检验的中转源下拉与模型候选。"""
        doc = apis.load_sources()
        self._fp_sources = list(doc.get("sources") or [])
        labels = ["{}｜{}｜×{}｜{}".format(
            s.get("name") or "-",
            apis.guess_platform(s),
            s.get("rate") if s.get("rate") is not None else "-",
            apis.mask_key(s.get("key"))) for s in self._fp_sources]
        self.fp_source_combo["values"] = labels
        if labels:
            pick = 0
            for i, s in enumerate(self._fp_sources):
                if "codex" in str(s.get("name") or "").lower():
                    pick = i
                    break
            else:
                for i, s in enumerate(self._fp_sources):
                    if s.get("name") == doc.get("default"):
                        pick = i
                        break
            self.fp_source_combo.current(pick)
        self.fp_model_combo["values"] = list(self.FP_MODEL_CHOICES)
        if not self.fp_model_var.get().strip():
            self.fp_model_var.set(self.FP_MODEL_CHOICES[0])
        self._fp_on_model_change()
        self.fp_status_var.set("源 {} 个 · 模型候选 {} 个 · 未发起请求".format(
            len(labels), len(self.FP_MODEL_CHOICES)))

    def _fp_on_model_change(self):
        model = self.fp_model_var.get().strip()
        engine = fp.engine_for(model) if model else "dubias"
        self.fp_engine_var.set("引擎：{}".format(engine))

    def _fp_current_source(self):
        idx = self.fp_source_combo.current()
        if idx is None or idx < 0 or idx >= len(getattr(self, "_fp_sources", [])):
            return None
        return self._fp_sources[idx]

    @staticmethod
    def _fp_parse_json(text):
        """宽松解析 CLI 的 JSON 输出。"""
        s = (text or "").strip()
        try:
            return json.loads(s)
        except ValueError:
            a, b = s.find("{"), s.rfind("}")
            if a >= 0 and b > a:
                return json.loads(s[a:b + 1])
            raise

    def _fp_run(self):
        """后台跑一次指纹检验，结果写入本页表格与详细区（不弹窗）。"""
        src = self._fp_current_source()
        model = self.fp_model_var.get().strip()
        if not src or not src.get("key"):
            self.feedback("指纹检验：请先在『中转站源』导入或选择一把 Key", "warn")
            return
        if not model:
            self.feedback("指纹检验：请填写声称的模型 ID", "warn")
            return
        engine = fp.engine_for(model)
        effort = self.fp_effort_var.get().strip()
        try:
            repeat = max(1, min(10, int(self.fp_repeat_var.get() or 1)))
            count = max(1, min(3, int(self.fp_count_var.get() or 3)))
        except ValueError:
            self.feedback("指纹检验：轮数/题数必须是整数", "warn")
            return
        tokenizer = bool(self.fp_tokenizer_var.get())
        src_name = src.get("name") or "-"

        self.fp_run_btn.configure(state="disabled")
        self.fp_status_var.set("检验中：{} / {}（引擎 {}）…".format(src_name, model, engine))
        self.feedback("指纹检验已启动：{} / {}（{}，{} 轮 × {} 题{}）".format(
            src_name, model, engine, repeat, count, " + 分词器探针" if tokenizer else ""), "info")

        def work():
            old = os.environ.get("RELAY_KEY")
            os.environ["RELAY_KEY"] = src["key"]
            try:
                return self._fp_execute(src, model, engine, effort, repeat, count, tokenizer)
            except Exception as exc:
                return {"ok": False, "engine": engine, "rows": [], "tokenizer": {},
                        "detail": {"stderr": "{}: {}".format(type(exc).__name__, exc),
                                   "traceback": traceback.format_exc(limit=3)}}
            finally:
                if old is None:
                    os.environ.pop("RELAY_KEY", None)
                else:
                    os.environ["RELAY_KEY"] = old

        def done(r):
            self.fp_run_btn.configure(state="normal")
            self._fp_render_result(r, src_name, model, effort, repeat, count, tokenizer)

        self._run_bg(work, done, "指纹检验失败")

    def _fp_execute(self, src, model, engine, effort, repeat, count, tokenizer):
        """后台执行指纹检验本体；不碰任何 Tk 控件。"""
        if engine == "dubias":
            res = fp.dubias_cli_check(
                src.get("url") or "", model, effort=effort,
                count=count, repeat=repeat, tokenizer=tokenizer, timeout=180,
            )
            try:
                doc = self._fp_parse_json(res["stdout"])
            except Exception:
                doc = {}
            rounds = doc.get("rounds") or []
            if not rounds and doc.get("analysis"):
                rounds = [{"analysis": doc["analysis"]}]
            rows = []
            for i, rd in enumerate(rounds, 1):
                a = rd.get("analysis") or {}
                top3 = "、".join("{} {}".format(r.get("model"), round(r.get("score") or 0, 3))
                                for r in (a.get("results") or [])[:3])
                rows.append({
                    "round": i, "engine": "dubias",
                    "prediction": a.get("prediction") or "-",
                    "probability": a.get("probability"),
                    "top3": top3, "tokenizer": "",
                })
            tok = (doc.get("tokenizer") or {}).get("verdict") or {}
            tv = {
                "kind": tok.get("kind"),
                "top": (tok.get("top") or {}).get("id"),
                "status": (tok.get("claim") or {}).get("status"),
                "confidence": tok.get("confidence"),
                "exact": tok.get("exact"),
                "baseline_drift": (doc.get("tokenizer") or {}).get("baseline_drift"),
            }
            out = fp.PRIVATE / "fp_gui_latest.json"
            if doc:
                out.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return {
                "ok": bool(doc), "engine": engine, "rows": rows, "tokenizer": tv,
                "detail": {
                    "returncode": res["returncode"], "stderr": res["stderr"],
                    "stdout": res["stdout"] if not doc else "", "report": str(out),
                },
            }
        out = fp.PRIVATE / "fp_gui_relaycheck.json"
        res = fp.check_endpoint(src.get("url") or "", model, lang="zh",
                                json_out=str(out), timeout=600)
        doc = {}
        if out.exists():
            try:
                doc = json.loads(out.read_text(encoding="utf-8"))
            except ValueError:
                pass
        v = fp._extract_verdict(doc)
        rows = [{
            "round": 1, "engine": "relaycheck",
            "prediction": v.get("verdict") or "-",
            "probability": v.get("p_value"),
            "top3": json.dumps(v.get("groups") or {}, ensure_ascii=False),
            "tokenizer": "-",
        }]
        return {
            "ok": bool(doc), "engine": engine, "rows": rows, "tokenizer": {},
            "detail": {
                "returncode": res.get("returncode"), "stderr": res.get("stderr"),
                "stdout": res.get("stdout", "")[:1200], "report": str(out),
            },
        }

    def _fp_render_result(self, r, src_name, model, effort, repeat, count, tokenizer):
        self.fp_tv.delete(*self.fp_tv.get_children())
        t = r.get("tokenizer") or {}
        tok_txt = "top={} ({})".format(t.get("top"), t.get("status")) if t.get("top") else "-"
        for row in r.get("rows") or []:
            prob = row.get("probability")
            p_txt = "{:.4g}".format(float(prob)) if isinstance(prob, (int, float)) else (
                str(prob) if prob else "-")
            self.fp_tv.insert("", "end", values=(
                row.get("round"), row.get("engine"), row.get("prediction"), p_txt,
                row.get("top3") or "-", tok_txt if row.get("round") == 1 else ""),
                tags=("ok" if str(row.get("prediction")) == model else "warn",))
        self._autofit_tree(self.fp_tv)

        d = r.get("detail") or {}
        lines = [
            "[档位] {}　[声称模型] {}　[引擎] {}".format(src_name, model, r.get("engine")),
            "[参数] effort={} · {} 轮 × {} 题 · 分词器探针={}".format(
                effort or "(默认)", repeat, count, "开" if tokenizer else "关"),
        ]
        if r.get("engine") == "dubias":
            if t:
                lines.append("[分词器] kind={} top={} status={} confidence={} exact={} baseline_drift={}".format(
                    t.get("kind"), t.get("top"), t.get("status"), t.get("confidence"),
                    t.get("exact"), t.get("baseline_drift")))
            lines.append("[口径] Dubias 为闭集排名：只排参考库内模型，置信度不能单独证明真身；"
                         "建议结合多轮分布与分词器探针判断，或对照能力硬差异。")
        else:
            lines.append("[口径] relaycheck 给统计 p 值 + 协议/计费/上下文分组状态。")
        if d.get("stderr"):
            lines.append("[stderr] " + d["stderr"][:600])
        if d.get("traceback"):
            lines.append("[traceback] " + d["traceback"][:600])
        if d.get("stdout"):
            lines.append("[stdout] " + d["stdout"][:600])
        if d.get("report"):
            lines.append("[报告] " + d["report"])
        self.fp_detail_text.delete("1.0", "end")
        self.fp_detail_text.insert("end", "\n".join(lines) + "\n")
        self.fp_status_var.set("完成：{} 轮判定 · 详见下表（约 ¥0.05/轮）".format(len(r.get("rows") or [])))
        self.feedback("指纹检验完成：{} / {} → {} 轮判定".format(
            src_name, model, len(r.get("rows") or [])), "ok" if r.get("ok") else "warn")

    def _fp_copy_result(self):
        txt = self.fp_detail_text.get("1.0", "end").strip()
        rows = []
        for kid in self.fp_tv.get_children():
            rows.append(" | ".join(str(x) for x in (self.fp_tv.item(kid, "values") or ())))
        if rows:
            txt = txt + "\n\n" + "\n".join(rows)
        if not txt:
            self.feedback("指纹检验：暂无结果可复制", "warn")
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(txt)
            self.feedback("已复制指纹检验结果到剪贴板", "ok")
        except Exception as exc:
            self.feedback("复制失败：{}".format(exc), "err")

    def _fp_explain(self):
        text = (
            "开源引擎（不自己实现探针算法）：\n"
            "1) Dubias (Ikaleio/dubias, MIT, lmfpd 0.4.0)：36 道固定整数题 + 分词器探针，"
            "参考库含 gpt-6.3-astra / 6.2-sol / 6.2-astra / 6.1-terra / gpt-5.6-luna / claude-opus-5.6；"
            "默认 effort=low 与官方 6.3-astra 采样口径一致。\n"
            "2) relaycheck (YanYunCY/relaycheck, MIT, v0.2.2)：统计探针 + 置换卡方，"
            "查协议保真、计费注入、长上下文截断；参考库为 gpt-6.1 系及更早。\n"
            "自动选型：6.2 / 6.3 / Claude → Dubias；6.1 系 → relaycheck。\n\n"
            "分词器探针：同厂商不同型号共用 o200k_base，只能排除跨厂商冒充（如拿 GLM/DeepSeek 冒充 GPT），"
            "无法区分 6.3-astra 与 5.6-luna。需确认同厂商降智时看多轮指纹分布或能力硬差异。\n\n"
            "成本：3 题一轮约 ¥0.041，带分词器探针约 ¥0.05；分词器探针单请求约 ¥0.0004。\n"
            "安全：Key 只从本地 private/api_sources.json 读入内存环境变量，不进命令行、不写报告。\n"
            "边界：指纹是统计证据，不是铁证；库外模型会被闭集硬排到某个名字上。\n"
        )
        self.fp_detail_text.delete("1.0", "end")
        self.fp_detail_text.insert("end", text)
        self.fp_status_var.set("口径说明已显示在下框；点击『开始检验』才会发请求")

    # ------------------------------------------------------------ 桌面端切换
    def _refresh_dc_options(self):
        """刷新源下拉（11 把 key）与模型下拉（models.json 全部 ID）。"""
        doc = apis.load_sources()
        self._dc_sources = list(doc.get("sources") or [])
        src_labels = ["{}｜{}｜×{}｜{}".format(
            s.get("name") or "-",
            apis.guess_platform(s),
            s.get("rate") if s.get("rate") is not None else "-",
            apis.mask_key(s.get("key"))) for s in self._dc_sources]
        self.dc_source_combo["values"] = src_labels
        if src_labels and (self.dc_source_combo.current() or -1) < 0:
            # 优先默认源，其次第一个
            pick = 0
            for i, s in enumerate(self._dc_sources):
                if s.get("name") == doc.get("default"):
                    pick = i
                    break
            self.dc_source_combo.current(pick)
        model_ids = dc.all_models(lambda: load_json(MODELS, []))
        self.dc_model_combo["values"] = model_ids
        if model_ids and not self.dc_model_var.get().strip():
            self.dc_model_var.set(model_ids[0])
        self.dc_status_var.set("源 {} 个 · 模型 {} 个".format(len(src_labels), len(model_ids)))
        self._gen_desktop_config()

    def _dc_current_source(self):
        idx = self.dc_source_combo.current()
        if idx is None or idx < 0 or idx >= len(getattr(self, "_dc_sources", [])):
            return None
        return self._dc_sources[idx]

    def _gen_desktop_config(self):
        src = self._dc_current_source()
        if not src:
            self._set_dc_text(self.dc_config_text,
                              "请先在『中转站源』页点『登录读取全部 Key』，或用『刷新源/模型』载入。\n")
            self.dc_status_var.set("没有可用源")
            return
        # 客户端下拉当前是「名称｜说明」，按前缀匹配 CLIENTS 名称
        label = self.dc_client_var.get()
        client = dc.CLIENTS[0]
        for c in dc.CLIENTS:
            if label.startswith(c[1]):
                client = c
                break
        key = str(src.get("key") or "")
        model = self.dc_model_var.get().strip()
        result = dc.build(client[0], key, model, self.dc_base_var.get().strip(),
                          src.get("name") or "")
        self._dc_result = result

        # 配置文本（密钥用占位，完整 key 只走「复制 Key」按钮）
        cfg = result["config"]
        self._set_dc_text(self.dc_config_text, cfg)

        # 字段 + 步骤 + 注意事项
        lines = ["【{}｜{}】".format(result["name"], result["protocol"]),
                 "接口地址：{}".format(result["endpoint"]), ""]
        lines.append("— 需要填写的字段 —")
        for name, value, note in result["fields"]:
            lines.append("• {}\n    {}".format(name, value))
            if note:
                lines.append("    （{}）".format(note))
        lines.append("")
        lines.append("— 操作步骤 —")
        for i, step in enumerate(result["steps"], 1):
            lines.append("{}. {}".format(i, step))
        if result["notes"]:
            lines.append("")
            lines.append("— 注意 —")
            for note in result["notes"]:
                lines.append("• " + note)
        self._set_dc_text(self.dc_info_text, "\n".join(lines))
        self.dc_status_var.set("已生成「{}」配置（源：{}）".format(
            result["name"], src.get("name") or "-"))
        self.log("[DESKTOP] generated {} config for source {} key={}".format(
            client[0], src.get("name") or "-", apis.mask_key(key)))

    def _set_dc_text(self, widget, text):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text or "")
        widget.configure(state="disabled")

    def _copy_dc_config(self):
        text = self.dc_config_text.get("1.0", "end").strip()
        if not text:
            self.feedback("还没有生成配置", "warn")
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self.feedback("配置已复制到剪贴板", "ok")

    def _copy_dc_key(self):
        src = self._dc_current_source()
        if not src or not src.get("key"):
            self.feedback("没有可复制的 Key", "warn")
            return
        self.clipboard_clear()
        self.clipboard_append(str(src["key"]))
        self.feedback("Key 已复制（只粘到本机客户端，勿外传/提交）", "warn")

    def _one_click_apply(self):
        """一键切换：Codex 真正写入 config.toml + 用户环境变量（自动备份；重启客户端生效）。"""
        src = self._dc_current_source()
        if not src or not src.get("key"):
            self.feedback("请先在『源(Key)』下拉选一个中转站源", "warn")
            return
        label = self.dc_client_var.get()
        client = dc.CLIENTS[0]
        for c in dc.CLIENTS:
            if label.startswith(c[1]):
                client = c
                break
        cid = client[0]
        if cid not in ("codex_cli", "codex_desktop"):
            self.feedback("『{}』无可靠的本机一键写入路径，请用『复制配置』+『复制 Key』手动填写".format(client[1]), "warn")
            return
        model = self.dc_model_var.get().strip()
        if not model:
            self.feedback("请先填模型 ID", "warn")
            return
        key = str(src.get("key") or "")
        cfg_path = dc.codex_config_path()
        preview = "\n".join([
            "客户端：{}".format(client[1]),
            "配置文件：{}".format(cfg_path),
            "模型：{}".format(model),
            "接口地址：{}".format(dc.endpoints(self.dc_base_var.get().strip())["openai"]),
            "环境变量：{} = {}（完整 Key，写入用户级）".format(dc.ENV_KEY_NAME, dc.mask_key(key)),
            "源：{}".format(src.get("name") or "-"),
        ])
        if os.path.exists(cfg_path):
            preview += "\n\n写入前自动备份原 config.toml（带时间戳）。"
        else:
            preview += "\n\n未找到 config.toml，将新建一份。"
        preview += "\n写入后需完全退出并重启 Codex 才生效。"
        ok = messagebox.askyesno(
            "一键切换 Codex",
            "即将把选中的源 + 模型真正写入本机 Codex：\n\n{}\n\n确认写入？".format(preview),
            parent=self.root)
        if not ok:
            self.feedback("已取消一键切换（未写盘）", "warn")
            return
        try:
            result = dc.apply_codex(model, key, self.dc_base_var.get().strip(), config_path=cfg_path)
        except Exception as exc:
            self.feedback("一键切换异常：{}".format(str(exc)[:120]), "err")
            self.log("[DESKTOP] one-click failed: {}".format(exc), "ERR")
            return
        if result.get("error"):
            self.feedback("一键切换失败：{}".format(result["error"][:120]), "err")
            self.log("[DESKTOP] one-click failed: {}".format(result["error"]), "ERR")
            return
        env = result.get("env") or {}
        env_part = "；环境变量已写入" if env.get("ok") else "；环境变量写入失败（{}）".format(env.get("msg"))
        bak_part = "；备份 {}".format(os.path.basename(result["backup"])) if result.get("backup") else ""
        self.feedback("已切换：model={}{}{}。重启 Codex 后生效。".format(
            model, env_part, bak_part), "ok" if result.get("ok") else "warn")
        self.dc_status_var.set("已一键切换 → {}（源：{}）".format(model, src.get("name") or "-"))
        self.log("[DESKTOP] ONE-CLICK {} -> {} | cfg={} | env={} | backup={} | key={}".format(
            client[0], model, cfg_path, env.get("ok"),
            result.get("backup"), dc.mask_key(key)), "PUSH")

    def _open_dc_doc(self):
        result = getattr(self, "_dc_result", None)
        url = result.get("doc") if result else dc.CLIENTS[0][4]
        try:
            import webbrowser
            webbrowser.open(url)
            self.feedback("已打开官方教程：{}".format(result["name"] if result else "Codex CLI"))
        except Exception as exc:
            self.feedback("打开浏览器失败：{}".format(str(exc)[:100]), "err")

    def _render_recommend(self):
        """模型推荐页：每平台 性能/性价比/综合 三个。"""
        if not hasattr(self, "rec_tv"):
            return
        self.rec_tv.delete(*self.rec_tv.get_children())
        rows = mrec.load_rows()
        if not rows:
            self.rec_tv.insert("", "end", values=(
                "-", "-", "无数据：点『刷新检测』自动抓模型广场", "-", "-", "-"))
            return
        cfg = load_json(CFG, {})
        rec = mrec.recommend(mrec.build(rows, cfg))
        tag_of = {"性能优先": "perf", "性价比": "value", "综合": "overall"}
        for plat in mrec.PLAT_ORDER:
            for p in rec.get(plat, []):
                gs = sorted({g["name"] for g in p["groups"]})
                rate = "" if p.get("rate") is None else " ×{}".format(p["rate"])
                obj = "" if p.get("objective") is None else " 旧客观{:.1f}".format(p["objective"])
                tag = {"benchlm": "BenchLM", "aa_intelligence_v5": "AA", "eci": "ECI",
                       "ramp_swe_v2": "Ramp", "webdev_arena": "WebDev", "design_arena": "Design",
                       "image2html_arena": "I2H", "agent": "agent", "arena": "偏好"}.get(p.get("ability_kind"), "能力")
                inh = " ←{}(+{}%估算)".format(
                    p["inherited_from"], p.get("bonus_pct", 0)) if p.get("inherited_from") else ""
                detail = "{}{:.1f}{}{} | {}{}".format(tag, p["ability"], obj, inh, "、".join(gs[:4]), rate)
                self.rec_tv.insert("", "end", values=(
                    plat, p["label"], p["model"], "位次{:.0f}".format(p["relative"]),
                    "${:.5f}".format(p["actual_k"]), detail),
                    tags=(tag_of.get(p["label"], ""),))
        self._autofit_tree(self.rec_tv)

    def _on_board_change(self, event=None):
        s = self.chart_board_var.get()
        key = s.split("=")[0] if "=" in s else s
        if key in self._board_keys:
            self.chart_board_info.set("已切换：{}（{}）".format(
                mrec.BOARDS[key][0], mrec.BOARDS[key][1]))
            self._draw_chart()

    def _draw_chart(self):
        """能力价格图：散点 + 每平台帕累托前沿线 + 推荐点标注。按选定榜画，不跨榜混排。"""
        if not hasattr(self, "chart_canvas"):
            return
        c = self.chart_canvas
        c.delete("all")
        self.chart_tip = None
        self._chart_hits = []  # (x, y, s) 供鼠标命中
        W, H = c.winfo_width(), c.winfo_height()
        if W < 100 or H < 100:
            return
        import math
        rows = mrec.load_rows()
        if not rows:
            c.create_text(W // 2, H // 2, text="无数据：点『刷新检测』自动抓模型广场", fill="#888")
            return
        # 倍率数据不完整时不出图——不用官方价冒充"你的价"误导
        if not any(r.get("rate") is not None for r in rows):
            c.create_text(W // 2, H // 2 - 10,
                          text="等待分组倍率数据…", fill="#8e44ad",
                          font=("Microsoft YaHei UI", 12, "bold"))
            c.create_text(W // 2, H // 2 + 16,
                          text="点『刷新检测』自动抓两站模型广场，拿到倍率后再画图",
                          fill="#888", font=("Microsoft YaHei UI", 10))
            return
        board_sel = self.chart_board_var.get().split("=")[0] if hasattr(self, "chart_board_var") else "eci"
        if board_sel not in mrec.BOARDS:
            board_sel = "eci"
        scored = mrec.build(rows, load_json(CFG, {}), board=board_sel)
        if not scored:
            c.create_text(W // 2, H // 2,
                          text="『{}』榜无匹配模型：换一个榜或点『刷新检测』".format(mrec.BOARDS[board_sel][0]),
                          fill="#888")
            return
        rec = mrec.recommend(scored)

        color = {"openai": "#185FA5", "anthropic": "#534AB7", "grok": "#993C1D",
                 "deepseek": "#0F6E56", "zhipu": "#BA7517", "gemini": "#993556"}
        rcolor = {"性能优先": "#A32D2D", "性价比": "#1A7A37", "综合": "#7F77DD"}
        # 三种能力榜量纲不同，分榜分层画：形状区分，各榜独立前沿线
        kind_shape = {"eci": "oval", "ramp": "rect", "agent": "triangle"}
        kind_label = {"eci": "ECI(难度分)", "ramp": "Ramp(代码pass@1)", "agent": "agent(任务成功率)"}
        L, R, T, B = 78, 30, 34, 56
        pw, ph = W - L - R, H - T - B
        xs = [math.log10(max(s["actual_k"], 1e-9)) for s in scored]
        lo, hi = min(xs), max(xs)
        if hi == lo:
            hi = lo + 1
        ylo, yhi = -5, 105  # 平台内能力百分位 0-100
        def X(v):
            return L + (math.log10(max(v, 1e-9)) - lo) / (hi - lo) * pw
        def Y(v):
            return T + (yhi - v) / (yhi - ylo) * ph

        # 网格 + 轴
        for gy in range(0, 101, 20):
            c.create_line(L, Y(gy), W - R, Y(gy), fill="#ECECEC")
            c.create_text(L - 6, Y(gy), text=str(gy), anchor="e", fill="#666", font=("Consolas", 9))
        c.create_line(L, T, L, H - B, fill="#999")
        c.create_line(L, H - B, W - R, H - B, fill="#999")
        c.create_text(W // 2, H - 12, text="你实际付的价（美元 / 1K token，对数刻度 → 越左越便宜）", fill="#444", font=("Microsoft YaHei UI", 10))
        c.create_text(14, T - 12, text="本榜内位次%", anchor="w", fill="#444", font=("Microsoft YaHei UI", 10))
        # x 刻度
        step = (hi - lo) / 6
        for i in range(7):
            lx = lo + step * i
            price = 10 ** lx
            c.create_text(X(price), H - B + 14, text="${:.5f}".format(price), anchor="n", fill="#666", font=("Consolas", 8))

        plat_of = {}
        def marker(x, y, kind, col, r=3, outline=""):
            """按榜形状画点：ECI圆 / Ramp方 / agent三角。"""
            sh = kind_shape.get(kind, "oval")
            if sh == "rect":
                return c.create_rectangle(x-r, y-r, x+r, y+r, fill=col if not outline else "", outline=outline or col, width=1 if outline else 0)
            if sh == "triangle":
                return c.create_polygon(x, y-r, x-r, y+r, x+r, y+r,
                                        fill=col if not outline else "", outline=outline or col)
            return c.create_oval(x-r, y-r, x+r, y+r, fill=col if not outline else "", outline=outline or col)

        # 散点：按榜形状，颜色按平台
        for s in scored:
            plat_of[s["model"]] = s["platform"]
            col = color.get(s["platform"], "#888")
            x, y = X(s["actual_k"]), Y(s["relative"])
            marker(x, y, s.get("ability_kind"), col, r=3)
            self._chart_hits.append((x, y, s))

        # 帕累托前沿线：按 (平台, 榜) 分组，同榜内价格升序取每次刷新最高分
        # 绝不能跨榜连线——量纲不同，跨榜"前沿"是假的
        fgroups = {}
        for s in scored:
            fgroups.setdefault((s["platform"], s.get("ability_kind", "agent")), []).append(s)
        for (plat, kind), pts0 in fgroups.items():
            pts = sorted(pts0, key=lambda s: s["actual_k"])
            front, best = [], -1
            for s in pts:
                if s["relative"] > best:
                    front.append(s)
                    best = s["relative"]
            if len(front) >= 2:
                coords = []
                for s in front:
                    coords += [X(s["actual_k"]), Y(s["relative"])]
                c.create_line(coords, fill=color.get(plat, "#888"), width=2, smooth=False, dash=(4, 2) if kind != "eci" else None)
            for s in front:
                x, y = X(s["actual_k"]), Y(s["relative"])
                marker(x, y, kind, color.get(plat, "#888"), r=5, outline=color.get(plat, "#888"))

        # 推荐点：大圈 + 标签
        seen = set()
        for plat in mrec.PLAT_ORDER:
            for r in rec.get(plat, []):
                key = (plat, r["model"])
                if key in seen:
                    continue
                seen.add(key)
                x, y = X(r["actual_k"]), Y(r["relative"])
                rc = rcolor.get(r["label"], "#333")
                c.create_oval(x - 7, y - 7, x + 7, y + 7, fill="white", outline=rc, width=2)
                short = r["model"].replace("gpt-", "g").replace("claude-", "c").replace("gemini-", "gm")
                c.create_text(x + 9, y - 8, text=short[:14], anchor="w", fill=rc, font=("Consolas", 8))

        # 图例：单榜模式——顶部显示当前榜，下半=推荐标记颜色
        lx, ly = W - R - 165, T + 6
        c.create_text(lx, ly + 4, text="榜：{}".format(mrec.BOARDS[board_sel][0]),
                      anchor="w", fill="#333", font=("Microsoft YaHei UI", 9, "bold"))
        c.create_text(lx, ly + 19, text=mrec.BOARDS[board_sel][1],
                      anchor="w", fill="#666", font=("Microsoft YaHei UI", 8))
        c.create_text(lx, ly + 34, text="颜色=平台；虚线=前沿", anchor="w",
                      fill="#666", font=("Microsoft YaHei UI", 8))
        for i, (lab, col) in enumerate(rcolor.items()):
            yy = ly + 52 + i * 15
            c.create_oval(lx, yy, lx + 9, yy + 9, outline=col, width=2)
            c.create_text(lx + 14, yy + 4, text=lab, anchor="w", fill="#444", font=("Microsoft YaHei UI", 8))

    def _chart_hit_at(self, mx, my):
        """找鼠标附近的点（≤12px），返回 (x, y, s) 或 None。"""
        hits = getattr(self, "_chart_hits", [])
        if not hits:
            return None
        best, bd = None, 13 * 13
        for h in hits:
            d = (h[0] - mx) ** 2 + (h[1] - my) ** 2
            if d < bd:
                best, bd = h, d
        return best

    def _chart_clear_tip(self):
        c = getattr(self, "chart_canvas", None)
        if c and getattr(self, "chart_tip", None):
            c.delete(self.chart_tip)
            self.chart_tip = None

    def _chart_motion(self, event):
        """鼠标悬停显示该模型属于哪些分组（带倍率），供决定切换。"""
        if not hasattr(self, "chart_tip"):
            self.chart_tip = None
        hit = self._chart_hit_at(event.x, event.y)
        c = self.chart_canvas
        if self.chart_tip:
            c.delete(self.chart_tip)
            self.chart_tip = None
        c.configure(cursor="")
        if not hit:
            return
        c.configure(cursor="hand2")
        s = hit[2]
        connected = any(m.get("id") == s["model"] for m in self.models)
        gs = sorted({(g.get("name") or "?", g.get("rate")) for g in s.get("groups") or []},
                    key=lambda x: (x[1] is None, x[1] or 0))
        obj = "" if s.get("objective") is None else " | 旧客观 {:.1f}".format(s["objective"])
        tag = {"aa_intelligence_v5": "AA", "eci": "ECI", "ramp_swe_v2": "Ramp",
               "webdev_arena": "WebDev", "design_arena": "Design",
               "image2html_arena": "I2H", "agent": "agent", "arena": "偏好"}.get(s.get("ability_kind"), "能力")
        lines = ["{} · {}".format(s["platform"], s["model"]),
                 "{} {:.1f}（位次{:.0f}%）{} | 你的价 ${:.5f}/1K".format(
                     tag, s["ability"], s.get("relative", 0), obj, s["actual_k"]),
                 "来源：{}".format(s.get("source", "")),
                 "状态：{}".format("已接入 models.json" if connected else "未接入，仅供比价"),
                 "可见分组（{} 个）：".format(len(gs))]
        for name, rate in gs[:8]:
            lines.append("  · {}  ×{}".format(name, "" if rate is None else rate))
        if len(gs) > 8:
            lines.append("  … 另有 {} 个".format(len(gs) - 8))
        if connected:
            lines.append("[单击] 跳到「模型与切换」并选中")
        x = min(max(hit[0] + 14, 8), c.winfo_width() - 300)
        y = min(max(hit[1] - 12, 8), c.winfo_height() - (18 * len(lines) + 16))
        self.chart_tip = c.create_text(
            x, y, anchor="nw", text="\n".join(lines), justify="left",
            fill="#222", font=("Microsoft YaHei UI", 9),
            tags=("tip",))

    def _chart_click(self, event):
        """单击散点：切到「模型与切换」页并选中该模型（仅已接入）。"""
        hit = self._chart_hit_at(event.x, event.y)
        if not hit:
            return
        mid = hit[2]["model"]
        if not any(m.get("id") == mid for m in self.models):
            self.feedback("{} 未接入 models.json，不能切换".format(mid), "warn")
            return
        nb = getattr(self, "_notebook", None)
        if nb:
            for i in range(nb.index("end")):
                if nb.tab(i, "text") == "模型与切换":
                    nb.select(i)
                    break
        self.tv.selection_remove(self.tv.selection())
        for iid in self.tv.get_children():
            v = self.tv.item(iid, "values")
            if len(v) > 1 and v[1] == mid:
                self.tv.selection_set(iid)
                self.tv.see(iid)
                break
        self.feedback("已选中 {}：选目标档位 → 暂存 → 推送".format(mid), "ok")

    def auto_fetch_usage_if_stale(self):
        """缓存里最新记录不是今天的，就抓全量 /usage 明细落盘（后台调用）。"""
        try:
            items = ucost.load()
            dates = [str(i.get("created_at") or "")[:10] for i in items if i.get("created_at")]
            latest = max(dates) if dates else ""
            today = datetime.now().strftime("%Y-%m-%d")
            if latest and latest >= today:
                return {"status": "skip", "count": len(items), "latest": latest}
            fetched = mcc.fetch_usage()
            return {"status": "ok", "count": len(fetched), "latest": today}
        except Exception as exc:
            return {"status": "error", "error": str(exc)[:200]}

    def _fetch_usage(self):
        """手动强制抓取 /usage 明细，不依赖刷新检测。"""
        self.feedback("抓取 /usage 明细中…")

        def job():
            fetched = mcc.fetch_usage()
            return {"status": "ok", "count": len(fetched)}

        def done(res):
            self.msgq.put(("usage", res))

        self._run_bg(job, done, "/usage 抓取失败")

    def _render_usage_cost(self):
        """Tab6：从 /usage 聚合"你实际付的单价"，并与 GPT/DS 比价。"""
        if not hasattr(self, "uc_tv"):
            return
        self.uc_tv.delete(*self.uc_tv.get_children())
        days = self.usage_days_var.get()
        n = {"全部": None, "近1天": 1, "近7天": 7, "近30天": 30}.get(days)
        items = ucost.load(days=n)
        # 当前口径对比：默认组倍率，排除促销
        g = ucost.cost_at('gpt-6.1-terra', '福利全模型不降智商', 0.045, items)
        d = ucost.cost_at('deepseek-v4.1-flash', 'Deepseek《常规》', 0.055, items)
        if g and d:
            ratio = d['per_k'] / g['per_k'] if g['per_k'] else 0
            self.cur_cmp_var.set(
                "gpt-6.1-terra(×0.045) ${:.7f}/1K  vs  ds-v4.1-flash(×0.055) ${:.7f}/1K"
                "  →  GPT 便宜 {:.1f}x（cache {:.0f}% vs {:.0f}%）".format(
                    g['per_k'], d['per_k'], ratio, g['cache_ratio'], d['cache_ratio']))
        else:
            self.cur_cmp_var.set("当前口径对比：缺广场价或 /usage 数据")
        rows = ucost.aggregate(items)
        if not rows:
            self.uc_tv.insert("", "end", values=(
                "该范围无 /usage 记录：可切『全部』或点『抓取 /usage』", "-", "-", "-", "-", "-", "-"))
            self.usage_cmp_var.set("")
            return
        # 找出最低价，给最便宜的模型标绿、最贵标红
        lo = rows[0]["actual_per_k"]
        hi = rows[-1]["actual_per_k"]
        for r in rows:
            tag = "cheap" if r["actual_per_k"] <= lo * 1.5 else (
                "dear" if r["actual_per_k"] >= hi * 0.7 else ())
            self.uc_tv.insert("", "end", values=(
                r["model"], r["calls"], "{:.1f}".format(r["tokens"] / 1e6),
                "${:.7f}".format(r["actual_per_k"]),
                "${:.7f}".format(r["listed_per_k"]),
                "{:.0f}%".format(r["cache_ratio"]),
                ",".join("×{}".format(x) for x in r["rates"]) or "-"), tags=(tag,))
        c = ucost.compare(rows)
        if c.get("ratio") is not None:
            if c["ratio"] < 1:
                verdict = "GPT最便宜比DS便宜{:.1f}倍".format(1 / c["ratio"])
            else:
                verdict = "DS最便宜比GPT便宜{:.1f}倍".format(c["ratio"])
            self.usage_cmp_var.set("{} | 实际 ${:.7f} vs ${:.7f}/1K".format(
                verdict, c.get("gpt_min", 0), c.get("ds_min", 0)))
        self._autofit_tree(self.uc_tv)

    def _render_prices(self):
        """刷新价格表 + 模型表里的价格列（两处口径一致）。"""
        if not hasattr(self, "price_tv"):
            return
        rows = self._rebuild_price_rows()
        self.price_tv.delete(*self.price_tv.get_children())
        for r in rows:
            self.price_tv.insert("", "end", values=(
                r["id"], r["group"] or "锁定/未登记",
                "" if r["rate"] is None else "×{}".format(r["rate"]),
                r["input_text"], r["output_text"]))
        self._autofit_tree(self.price_tv)
        # 模型表的价格列同步重绘（不动选择状态）
        self._redraw_models_keep_selection()

    def _on_tv_click(self, event):
        """点第一列（✓）切换勾选，避免只能靠拖拽多选。"""
        if self.tv.identify_column(event.x) != "#1":
            return
        row = self.tv.identify_row(event.y)
        if not row:
            return
        # 未接入模型也可勾选：推送时会按目标档位新增写入 models.json（接入）
        cur = set(self.tv.selection())
        if row in cur:
            cur.discard(row)
        else:
            cur.add(row)
        self.tv.selection_set(tuple(cur))
        self.feedback("已选 {} 个模型".format(len(cur)))
        return "break"

    def _clear_selection(self):
        self.tv.selection_remove(self.tv.selection())
        self.feedback("已清空选择")

    def _selected_ids(self):
        """已接入 + 未接入都返回：未接入的走『接入写入』，已接入的走『切换』。"""
        ids = []
        for iid in self.tv.selection():
            v = self.tv.item(iid, "values")
            if len(v) >= 2:
                ids.append(v[1])
        return ids

    def _select_platform(self, plat):
        to_sel = []
        new_cnt = 0
        for iid in self.tv.get_children():
            v = self.tv.item(iid, "values")
            if v[2] == plat:
                to_sel.append(iid)
                if len(v) > 3 and v[3] == "未接入":
                    new_cnt += 1
        self.tv.selection_set(tuple(to_sel))
        msg = "全选 {}：已选 {} 个模型".format(plat, len(to_sel))
        if new_cnt:
            msg += "（其中 {} 个未接入，推送时按目标档位新增写入）".format(new_cnt)
        self.feedback(msg)

    def _current_platform(self):
        return self.plat_var.get() or (self.platforms[0] if self.platforms else "")

    def _redraw_models_keep_selection(self):
        selected = {self.tv.item(i, "values")[1] for i in self.tv.selection()}
        self._render_models()
        for i in self.tv.get_children():
            if self.tv.item(i, "values")[1] in selected:
                self.tv.selection_add(i)

    def _on_platform_change(self, event=None):
        plat = self._current_platform()
        self._refresh_tiers()
        self._redraw_models_keep_selection()
        n = len(self._tiers_cache)
        counts = getattr(self, "_tier_counts", {})
        summary = " / ".join("{} {}".format(p, c) for p, c in counts.items())
        self.feedback("平台 {}：{} 个档位可选（全部 {} 个：{}；差价列已按此平台目标档更新）".format(
            plat, n, sum(counts.values()), summary))

    def _on_tier_change(self, event=None):
        tier = self._chosen_tier()
        self._redraw_models_keep_selection()
        if tier:
            # 找一个已接入同平台模型，把它的差价直接报出来，让"更新了"看得见
            sample = ""
            plat = tier.get("platform")
            for m in self.models:
                if platform_of(m, self.cfg) != plat:
                    continue
                cur = tier_of_key(self.cfg, m.get("apiKey"))
                if not cur or cur.get("rate") is None or tier.get("rate") is None:
                    continue
                d = float(tier["rate"]) - float(cur["rate"])
                if abs(d) < 1e-9:
                    continue
                official = (self.price_doc.get("prices") or {}).get(m.get("id")) or {}
                delta = mp.per_k_token(official.get("input_price"), d)
                if delta is not None:
                    sample = " | 例 {} 输入 {}".format(m.get("id"), "¥{:+.5f}/1K".format(delta * mp.USD_TO_CNY))
                    break
            self.feedback("目标档位：{}　红=更贵 绿=更便宜{}".format(
                tier_display(tier), sample))

    def _tier_ladder(self, plat):
        """某平台的候选档位：route_config 手工档位 + 本地保存的中转站源，按 key 去重。

        档位清单以本地 route_config.json / api_sources.json 为准，一列不少：这是用户
        手工维护或导入的切换目标。实时 /keys 数据只用于「按 key 反查真实信息」
        （见 apis.to_tier）和温和提醒，绝不拿 key 在不在索引里当档位存废判据。
        """
        ladder = sorted(self.cfg.get("platforms", {}).get(plat, []), key=lambda x: x["rate"])
        known_keys = {str(t.get("key") or "") for t in ladder if t.get("key")}
        for src in (apis.load_sources().get("sources") or []):
            tier = apis.to_tier(src, self.cfg, getattr(self, "_key_index", None))
            if tier["platform"] != plat:
                continue
            # 同一把 key 若 route_config 已有档位，不再重复列一遍
            if tier.get("key") and tier["key"] in known_keys:
                continue
            ladder.append(tier)
            if tier.get("key"):
                known_keys.add(tier["key"])
        return ladder

    def _refresh_tiers(self):
        plat = self._current_platform()
        ladder = self._tier_ladder(plat)
        # 只温和提醒：/keys 的 key 可能脱敏/分页缺失/改绑，查不到不代表组被删
        key_index = getattr(self, "_key_index", None) or {}
        if key_index:
            live_groups = set()
            for rec in key_index.values():
                if isinstance(rec, dict):
                    gname = str(rec.get("group") or "").strip()
                    if gname:
                        live_groups.add(gname)
            missing = [t for t in ladder
                       if str(t.get("group") or "").strip()
                       and str(t.get("group") or "").strip() not in live_groups]
            sig = "|".join("{}:{}".format(plat, str(t.get("group") or t.get("label") or ""))
                           for t in missing)
            if missing and sig != getattr(self, "_stale_tier_sig", ""):
                names = "、".join(tier_display(t) for t in missing[:6])
                self.log("提醒：{} 个档位的站点分组当前未读到（{}），档位仍保留，可到站点核对".format(
                    len(missing), names), "WARN")
            self._stale_tier_sig = sig
        labels = [tier_display(t) for t in ladder]
        self.tier_cb.configure(values=labels)
        if labels:
            # 默认选一个与该平台当前在用档位「不同倍率」的档，避免打开全是"同倍率"看不到效果
            in_use = set()
            for m in self.models:
                if platform_of(m, self.cfg) == plat:
                    t = tier_of_key(self.cfg, m.get("apiKey"))
                    if t and t.get("rate") is not None:
                        in_use.add(float(t["rate"]))
            pick = 0
            for i, t in enumerate(ladder):
                if t.get("rate") is not None and float(t["rate"]) not in in_use:
                    pick = i
                    break
            self.tier_cb.current(pick)
        else:
            self.tier_var.set("")
        self._tiers_cache = ladder
        # 显示全平台档位总数，避免「目标档位」按平台筛选后看起来像漏了分组
        self._tier_counts = {p: len(self._tier_ladder(p)) for p in self.platforms}
        if hasattr(self, "model_lf"):
            summary = " / ".join("{} {}".format(p, n) for p, n in self._tier_counts.items())
            self.model_lf.configure(text="模型列表（可多选；key 已打码）　档位共 {}：{}".format(
                sum(self._tier_counts.values()), summary))

    def _chosen_tier(self):
        idx = self.tier_cb.current()
        ladder = getattr(self, "_tiers_cache", [])
        if idx is None or idx < 0 or idx >= len(ladder):
            return None
        plat = self._current_platform()
        t = dict(ladder[idx])
        t["platform"] = plat
        return t

    # ------------------------------------------------------------ 待推送
    def _on_push_option_change(self):
        """推送选项切换：同步按钮文字并即时反馈当前模式，避免误操作。"""
        del_m = self.delete_mode_var.get()
        only = self.only_connected_var.get()
        self.apply_btn.configure(text="暂存删除选中模型" if del_m else "应用档位到选中模型")
        self.group_btn.configure(text="整组暂存删除" if del_m else "本平台整组切换")
        if del_m and only:
            self.feedback("删除模式 + 只推送已接入：仅移除已接入模型，不处理任何新接入", "warn")
        elif del_m:
            self.feedback("删除模式已开：暂存=移除选中模型，推送时从 models.json 删除（二次确认、自动备份）", "warn")
        elif only:
            self.feedback("只推送已接入已开：忽略未接入→新增项，仅处理已在 models.json 的模型", "ok")
        else:
            self.feedback("推送选项已复位：已接入→切换，未接入→新增写入", "ok")

    def _is_connected(self, mid):
        return any(x.get("id") == mid for x in self.models)

    def apply_selected(self):
        ids = self._selected_ids()
        if not ids:
            self.log("请先在模型列表里选中至少一个模型")
            return

        # 删除模式：选中的已接入模型暂存为「从 models.json 移除」
        if self.delete_mode_var.get():
            n = 0
            skip_new = 0
            skip_locked = 0
            locked = set(self.cfg.get("locked_keys") or [])
            for mid in ids:
                m = next((x for x in self.models if x.get("id") == mid), None)
                if not m:
                    skip_new += 1
                    continue
                if (m.get("apiKey") or "") in locked:
                    skip_locked += 1
                    continue
                self.pending[mid] = {
                    "is_delete": True,
                    "from_label": "已接入", "from_group": "已接入",
                    "from_key": m.get("apiKey") or "",
                    "note": "删除（推送时从 models.json 移除）",
                }
                n += 1
            self._render_models()
            self._render_pending()
            msg = "删除模式：已暂存 {} 个待移除".format(n)
            if skip_new:
                msg += "；未接入 {} 个已跳过".format(skip_new)
            if skip_locked:
                msg += "；锁定 key {} 个已跳过".format(skip_locked)
            self.feedback(msg, "ok" if n else "warn")
            return

        tier = self._chosen_tier()
        if not tier:
            self.log("没有可选的目标档位")
            return
        n = 0
        skip_new = 0
        for mid in ids:
            # 只推送已接入：跳过未接入模型的「新增写入」
            if self.only_connected_var.get() and not self._is_connected(mid):
                skip_new += 1
                continue
            if self._stage(mid, tier):
                n += 1
        self._render_models()
        self._render_pending()
        msg = "已暂存 {} 个模型 → {}（尚未写盘，可点推送）".format(
            n, tier_display(tier))
        if skip_new:
            msg += "；未接入 {} 个已跳过".format(skip_new)
        self.feedback(msg, "ok" if n else "warn")

    def apply_group(self):
        plat = self._current_platform()
        locked = set(self.cfg.get("locked_keys") or [])
        n = 0
        skipped = 0

        if self.delete_mode_var.get():
            # 删除模式：整组暂存删除（当前平台的已接入模型）
            for m in self.models:
                if platform_of(m, self.cfg) != plat:
                    continue
                if (m.get("apiKey") or "") in locked:
                    skipped += 1
                    continue
                self.pending[m.get("id")] = {
                    "is_delete": True,
                    "from_label": "已接入", "from_group": "已接入",
                    "from_key": m.get("apiKey") or "",
                    "note": "删除（推送时从 models.json 移除）",
                }
                n += 1
            self._render_models()
            self._render_pending()
            self.feedback("删除模式：{} 整组暂存 {} 个待移除；锁定 key 跳过 {} 个".format(
                plat, n, skipped), "ok" if n else "warn")
            return

        tier = self._chosen_tier()
        if not tier:
            self.log("没有可选的目标档位")
            return
        plat = tier["platform"]
        for m in self.models:
            if platform_of(m, self.cfg) != plat:
                continue
            if (m.get("apiKey") or "") in locked:
                skipped += 1
                continue
            if self._stage(m.get("id"), tier):
                n += 1
        self._render_models()
        self._render_pending()
        self.feedback("{} 整组暂存 {} 个 → {}；锁定 key 跳过 {} 个".format(
            plat, n, tier_display(tier), skipped), "ok" if n else "warn")

    def _stage(self, mid, tier):
        """暂存一个模型的目标变更。已接入→切换 key/url；未接入→按目标档位新增写入。"""
        m = next((x for x in self.models if x.get("id") == mid), None)
        is_new = m is None
        if not is_new:
            if (m.get("apiKey") or "") == tier.get("key") and (m.get("url") or "") == tier.get("url"):
                self.pending.pop(mid, None)
                return False
        old = tier_of_key(self.cfg, m.get("apiKey")) if m else None
        p = {
            "key": tier["key"], "url": tier["url"], "label": tier.get("label"),
            "custom_name": tier_custom_name(tier),
            "group": tier.get("group") or tier.get("label"),
            "rate": tier.get("rate"),
            "from_label": (old or {}).get("label") or ("未接入" if is_new else "锁定/未登记"),
            "from_group": (old or {}).get("group") or (old or {}).get("label") or ("未接入" if is_new else "锁定/未登记"),
            "from_display": tier_display(old, "未接入" if is_new else "锁定/未登记"),
            "to_display": tier_display(tier),
            "from_key": (m or {}).get("apiKey") or "",
            "is_new": is_new,
        }
        if is_new:
            # 未接入：从价格缓存拿平台/官方价，推送时据此构造完整模型条目
            meta = (self.price_doc.get("prices") or {}).get(mid) or {}
            p["new_model"] = self._build_new_model(mid, tier, meta)
        self.pending[mid] = p
        return True

    def _build_new_model(self, mid, tier, meta):
        """为未接入模型构造一条完整 models.json 条目：优先复制同平台已有模型的
        能力字段（reasoning/contextWindow 等），再替换 id/key/url/name。"""
        tpl = None
        plat = tier.get("platform") or meta.get("platform")
        for m in self.models:
            if platform_of(m, self.cfg) == plat:
                tpl = m
                break
        if tpl:
            nm = json.loads(json.dumps(tpl))  # 深拷贝，继承能力字段
        else:
            nm = {
                "id": mid, "vendor": "Custom", "url": tier.get("url") or "",
                "apiKey": tier.get("key") or "", "supportsToolCall": True,
                "supportsImages": False, "supportsReasoning": False,
                "useCustomProtocol": False, "maxInputTokens": 1000000,
            }
        nm["id"] = mid
        nm["apiKey"] = tier.get("key") or ""
        nm["url"] = tier.get("url") or nm.get("url") or ""
        label = tier_custom_name(tier) or tier.get("label") or ""
        nm["name"] = "{}（{}）".format(mid, label) if label else mid
        return nm

    def undo_all(self):
        n = len(self.pending)
        self.pending.clear()
        self._render_models()
        self._render_pending()
        self.feedback("已撤销全部 {} 项待推送变更".format(n), "warn")

    def _render_pending(self):
        self.pv.delete(*self.pv.get_children())
        for mid, p in self.pending.items():
            if p.get("is_delete"):
                note = "删除（推送时从 models.json 移除，自动备份）"
                self.pv.insert("", "end", values=(
                    mid, p.get("from_group") or p.get("from_label") or "已接入",
                    "删除 / 移除", "-", note))
                continue
            note = ("新接入 key {}（写入 models.json）".format(mask(p.get("key")))
                    if p.get("is_new") else
                    "key {} → {}".format(mask(p.get("from_key") or ""), mask(p.get("key"))))
            # 目标单价：该模型官方价 × 目标档位倍率
            pr = (self.price_doc.get("prices") or {}).get(mid) or {}
            rate = p.get("rate")
            target_in = mp.per_k_token(pr.get("input_price"), rate)
            target_out = mp.per_k_token(pr.get("output_price"), rate)
            price_text = "{} / {}".format(mp.fmt_price(target_in), mp.fmt_price(target_out))
            self.pv.insert("", "end", values=(
                mid, p.get("from_display") or p.get("from_group") or p.get("from_label"),
                p.get("to_display") or p.get("group") or p.get("label"), price_text, note))
        self._autofit_tree(self.pv)
        cnt = len(self.pending)
        n_del = sum(1 for p in self.pending.values() if p.get("is_delete"))
        hint = "待推送 {} 项".format(cnt)
        if n_del:
            hint += "（含 {} 项删除）".format(n_del)
        self.hint_var.set(hint)

    # ------------------------------------------------------------ 自定义实测（任意 URL/key）
    def _toggle_key_visible(self):
        cur = self.custom_key_entry.cget("show")
        self.custom_key_entry.configure(show="" if cur == "•" else "•")

    def test_custom(self):
        """用界面输入的 URL/key/model 发一次真实 chat 请求。不写 models.json。"""
        url = self.custom_url_var.get().strip()
        key = self.custom_key_var.get().strip()
        model = self.custom_model_var.get().strip()
        if not url or not key or not model:
            self.custom_result_var.set("地址、Key、模型都不能为空")
            self.feedback("自定义实测：地址/Key/模型未填全", "warn")
            return
        if not url.startswith("http"):
            self.custom_result_var.set("地址必须以 http:// 或 https:// 开头")
            return
        self.custom_result_var.set("测试中（最多 2 次尝试）…")
        self.feedback("自定义实测：{} @ {}".format(model, url), "info")

        def work():
            r = post_chat(url, key, model)
            if r["ok"]:
                text = "OK  HTTP {}  {}s  回复：{}".format(r["status"], r["sec"], r["content"][:60])
                level = "ok"
            else:
                text = "FAIL  HTTP {}  {}s  错误：{}".format(r["status"], r["sec"], r["error"][:120])
                level = "err"
            def done():
                self.custom_result_var.set(text)
                self.feedback("自定义实测 {}：{}".format(model, "OK" if r["ok"] else "FAIL"), level)
                self.log("[CUSTOM] {} @ {} -> HTTP {} ok={} {}".format(
                    model, url, r["status"], r["ok"], r["error"][:100]))
            self.after(0, done)
        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ 测试真实请求
    def test_selected(self):
        ids = self._selected_ids()
        if not ids:
            self.log("请先选中要测试的模型")
            return
        target = self.test_target_var.get()
        jobs = []
        for mid in ids:
            m = next((x for x in self.models if x.get("id") == mid), None)
            if not m:
                continue
            p = self.pending.get(mid)
            if target == "待推送目标" and p:
                key, url = p["key"], p["url"]
                group = p.get("group") or p.get("label") or ""
            else:
                key, url = m.get("apiKey"), m.get("url")
                t = tier_of_key(self.cfg, key)
                group = (t or {}).get("group") or (t or {}).get("label") or ""
            if not key or not url:
                self.log("{} 缺少 key/url，跳过".format(mid))
                continue
            jobs.append((mid, key, url, group or mid))

        self.feedback("实测中：{} 个模型（{}），请稍候…".format(len(jobs), target))

        def work():
            lines = []
            rows = []
            for mid, key, url, group in jobs:
                r = post_chat(url, key, mid)
                rows.append((group, mid, r))
                flag = "OK " if r["ok"] else "FAIL"
                lines.append("[TEST] {} {:<26} HTTP={:<4} {}s tries={} {}".format(
                    flag, mid, r["status"], r["sec"], r["tries"],
                    r["content"] or r["error"][:60]))
            ok = sum(1 for _g, _m, r in rows if r["ok"])
            lines.append("[TEST] 可用 {}/{}".format(ok, len(rows)))
            if self.write_evidence_var.get() and rows:
                doc = load_json(LIVE_TEST, {"results": []})
                index = {(str(x.get("group")), str(x.get("model"))): x for x in doc.get("results", [])}
                now = datetime.now().astimezone().isoformat(timespec="seconds")
                for group, mid, r in rows:
                    index[(str(group), str(mid))] = {
                        "group": group, "model": mid, "ok": r["ok"], "status": r["status"],
                        "sec": r["sec"], "error": r.get("error") or "", "tested_at": now}
                doc["results"] = list(index.values())
                doc["updated_at"] = now
                try:
                    atomic_json(LIVE_TEST, doc)
                    lines.append("[TEST] 结果已写入 {}".format(os.path.basename(LIVE_TEST)))
                except OSError as exc:
                    lines.append("[TEST] 写结果文件失败：{}".format(exc))
            return lines

        def done(lines):
            self.msgq.put(("test", lines))
            summary = next((x for x in reversed(lines) if "可用" in x), "实测完成")
            self.feedback(summary.replace("[TEST] ", ""))

        self._run_bg(work, done, "实测失败")

    # ------------------------------------------------------------ 测试所有模型（结果弹窗）
    def test_all(self):
        """一次测试 models.json 里全部模型（按测试对象取当前配置或待推送目标），完成后弹窗显示所有结果。"""
        target = self.test_target_var.get()
        jobs = []
        for m in self.models:
            mid = m.get("id")
            if not mid:
                continue
            p = self.pending.get(mid)
            if target == "待推送目标" and p:
                key, url = p["key"], p["url"]
                group = p.get("group") or p.get("label") or ""
            else:
                key, url = m.get("apiKey"), m.get("url")
                t = tier_of_key(self.cfg, key)
                group = (t or {}).get("group") or (t or {}).get("label") or ""
            if not key or not url:
                continue
            jobs.append((mid, key, url, group or mid))

        if not jobs:
            self.feedback("没有可测试的模型（缺少 key/url）", "warn")
            return

        self.feedback("批量实测中：全部 {} 个模型（{}），完成后弹窗显示结果…".format(len(jobs), target))

        def work():
            rows = []
            for mid, key, url, group in jobs:
                r = post_chat(url, key, mid)
                rows.append((group, mid, r))
            return rows

        def done(rows):
            ok = sum(1 for _g, _m, r in rows if r["ok"])
            lines = []
            for group, mid, r in rows:
                flag = "OK " if r["ok"] else "FAIL"
                lines.append("[TEST] {} {:<26} HTTP={:<4} {}s tries={} {}".format(
                    flag, mid, r["status"], r["sec"], r["tries"],
                    r["content"] or r["error"][:60]))
            lines.append("[TEST] 可用 {}/{}（全部模型）".format(ok, len(rows)))
            self.msgq.put(("test", lines))
            if self.write_evidence_var.get() and rows:
                doc = load_json(LIVE_TEST, {"results": []})
                index = {(str(x.get("group")), str(x.get("model"))): x for x in doc.get("results", [])}
                now = datetime.now().astimezone().isoformat(timespec="seconds")
                for group, mid, r in rows:
                    index[(str(group), str(mid))] = {
                        "group": group, "model": mid, "ok": r["ok"], "status": r["status"],
                        "sec": r["sec"], "error": r.get("error") or "", "tested_at": now}
                doc["results"] = list(index.values())
                doc["updated_at"] = now
                try:
                    atomic_json(LIVE_TEST, doc)
                    lines.append("[TEST] 结果已写入 {}".format(os.path.basename(LIVE_TEST)))
                except OSError as exc:
                    self.log("[TEST] 写结果文件失败：{}".format(exc))
            self.feedback("全部实测完成：可用 {}/{}，结果见弹窗".format(ok, len(rows)),
                          "ok" if ok == len(rows) else "warn")
            self._show_test_popup(rows, ok, target)

        self._run_bg(work, done, "批量实测失败")

    def _show_test_popup(self, rows, ok, target):
        """结果弹窗：表格列出全部模型的实测结果，可复制。"""
        win = tk.Toplevel(self.root)
        win.title("测试所有模型 - 结果（可用 {}/{}）".format(ok, len(rows)))
        win.transient(self.root)
        win.geometry("1040x620")

        top = ttk.Frame(win, padding=(10, 8))
        top.pack(fill="x")
        ttk.Label(top, text="测试对象：{}    模型总数：{}    可用：{}    失败：{}".format(
            target, len(rows), ok, len(rows) - ok),
            foreground="#1e8449" if ok == len(rows) else "#c0392b").pack(side="left")

        cols = ("group", "model", "state", "http", "sec", "tries", "detail")
        frame = ttk.Frame(win, padding=(10, 0))
        frame.pack(fill="both", expand=True)
        tv = ttk.Treeview(frame, columns=cols, show="headings", height=22)
        heads = (("group", "分组", 130), ("model", "模型", 220), ("state", "结果", 60),
                 ("http", "HTTP", 60), ("sec", "耗时", 65), ("tries", "次数", 55),
                 ("detail", "回复 / 错误", 400))
        for key, text, width in heads:
            tv.heading(key, text=text)
            tv.column(key, width=width, anchor="w")
        tv.tag_configure("ok", foreground="#1e8449")
        tv.tag_configure("fail", foreground="#c0392b")
        vsb = ttk.Scrollbar(frame, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=vsb.set)
        tv.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        for group, mid, r in rows:
            detail = r["content"] or r["error"][:100]
            tv.insert("", "end", values=(
                group, mid, "OK" if r["ok"] else "FAIL", r["status"], r["sec"],
                r["tries"], detail), tags=("ok" if r["ok"] else "fail",))
        self._autofit_tree(tv)

        foot = ttk.Frame(win, padding=(10, 8))
        foot.pack(fill="x")
        def copy_all():
            txt = "\n".join("{}  {}  {}  HTTP{}  {}s  {}".format(
                g, m, "OK" if r["ok"] else "FAIL", r["status"], r["sec"],
                r["content"] or r["error"][:100]) for g, m, r in rows)
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(txt)
                self.feedback("已复制全部 {} 条结果到剪贴板".format(len(rows)), "ok")
            except Exception as exc:
                self.feedback("复制失败：{}".format(exc), "err")
        ttk.Button(foot, text="复制全部结果", command=copy_all).pack(side="left")
        ttk.Button(foot, text="关闭", command=win.destroy).pack(side="right")

    # ------------------------------------------------------------ 推送
    def push(self):
        if not self.pending:
            self.log("没有待推送变更")
            return

        only_connected = bool(getattr(self, "only_connected_var", None) and self.only_connected_var.get())

        # 「只推送已接入」：把未接入→新增项从本次推送中剔除（保留在 pending 仅作展示，不写盘）
        eff_pending = dict(self.pending)
        skipped_new = []
        if only_connected:
            for mid, p in list(eff_pending.items()):
                if p.get("is_new") and not p.get("is_delete"):
                    skipped_new.append(mid)
                    eff_pending.pop(mid, None)

        if not eff_pending:
            self.feedback("只推送已接入：{} 个未接入新增项已全部忽略，无变更可写盘".format(
                len(skipped_new)), "warn")
            return

        # 主动点击才弹确认框（区别于旧的异常提醒弹窗）：确认即写盘
        def preview_line(mid, p):
            if p.get("is_delete"):
                return "  {}：删除（从 models.json 移除）".format(mid)
            return "  {}：{}{} → {}".format(
                mid, "新接入" if p.get("is_new") else (p.get("from_display") or p.get("from_group") or p.get("from_label")),
                "（未接入→接入）" if p.get("is_new") else "",
                p.get("to_display") or p.get("group") or p.get("label"))

        preview = "\n".join(preview_line(mid, p) for mid, p in list(eff_pending.items())[:15])
        if len(eff_pending) > 15:
            preview += "\n  … 另有 {} 项".format(len(eff_pending) - 15)
        n_add = sum(1 for p in eff_pending.values() if p.get("is_new"))
        n_del = sum(1 for p in eff_pending.values() if p.get("is_delete"))
        detail = "写回前自动备份原文件；新接入 {} 个，删除 {} 个".format(n_add, n_del)
        if skipped_new:
            detail += "；已忽略未接入新增 {} 个".format(len(skipped_new))
        ok = messagebox.askyesno(
            "确认推送到 WorkBuddy",
            "即将处理 {} 个模型（{}）：\n\n{}\n\n确认继续？".format(
                len(eff_pending), detail, preview), parent=self.root)
        if not ok:
            self.feedback("已取消推送（未写盘）", "warn")
            return

        new_models = json.loads(json.dumps(self.models))  # 深拷贝
        changed = []
        added = []
        deleted = []
        by_id = {m.get("id"): m for m in new_models}
        for mid, p in list(eff_pending.items()):
            if p.get("is_delete"):
                # 删除模式：从待写回列表移除该模型
                if mid in by_id:
                    new_models = [m for m in new_models if m.get("id") != mid]
                    by_id.pop(mid, None)
                    deleted.append(mid)
                continue
            if p.get("is_new"):
                # 未接入：按目标档位新增一条完整模型配置（接入）
                nm = p.get("new_model") or self._build_new_model(mid, p, {})
                if mid not in by_id:
                    new_models.append(nm)
                    by_id[mid] = nm
                    added.append(mid)
                continue
            m = by_id.get(mid)
            if not m:
                continue
            m["apiKey"] = p["key"]
            m["url"] = p["url"]
            name_suffix = p.get("custom_name") or p["label"]
            new_name = re.sub(r"（[^（）]*）\s*$", "（{}）".format(name_suffix), m.get("name") or "")
            if new_name == m.get("name"):
                new_name = "{}（{}）".format(m.get("name") or m.get("id"), name_suffix)
            m["name"] = new_name
            changed.append(mid)

        try:
            # route_router.save_models 内部先备份带时间戳、再原子写回，这里不重复备份
            bak = rr.save_models(new_models)
            self.models = new_models
            # 写盘后逐条记明细：模型 / 旧组→新组 / key尾号 / 备份路径（排障最关键）
            for mid in changed:
                p = self.pending.get(mid)
                if p:
                    self.log("PUSH {} : {} → {} | key {}→{} | url {}".format(
                        mid, p.get("from_display") or p.get("from_group") or p.get("from_label"),
                        p.get("to_display") or p.get("group") or p.get("label"),
                        mask(p.get("from_key")), mask(p.get("key")), p.get("url")),
                        "PUSH")
            for mid in added:
                p = self.pending.get(mid) or {}
                self.log("ADD  {} : 未接入 → {} | key {} | url {}".format(
                    mid, p.get("to_display") or p.get("group") or p.get("label"),
                    mask(p.get("key")), p.get("url")), "PUSH")
            for mid in deleted:
                self.log("DEL  {} : 从 models.json 移除".format(mid), "PUSH")
            self.log("PUSH 备份文件：{}".format(bak), "PUSH")
            self.pending.clear()
            self._render_prices()  # 倍率变了，价格表单价跟着重算
            self._render_models()
            self._render_pending()
            self._refresh_dc_options()  # 桌面端切换的源/模型下拉同步新接入项
            msg = "已写回 models.json：切换 {} / 新接入 {} / 删除 {}".format(
                len(changed), len(added), len(deleted))
            if added:
                msg += "（新接入：{}）".format("、".join(added[:4]))
            if deleted:
                msg += "（删除：{}）".format("、".join(deleted[:4]))
            if skipped_new:
                msg += "；忽略未接入新增 {} 个".format(len(skipped_new))
            self.feedback("{}（备份 {}）".format(msg, bak), "ok")
        except Exception as exc:
            self.feedback("推送失败：{}".format(exc), "err")
            self.log(traceback.format_exc(limit=2), "ERROR")

    def reload_models(self):
        self.models = load_json(MODELS, [])
        self.pending.clear()
        self._render_models()
        self._render_pending()
        self.feedback("已从 models.json 重新载入（放弃未推送的变更）", "warn")

    # ------------------------------------------------------------ 后台线程
    def _run_bg(self, fn, done, err_prefix):
        """后台线程只做计算；回调统一经 msgq 交给主线程 _pump 执行，避免跨线程碰 Tk。"""
        def worker():
            try:
                result = fn()
                self.msgq.put(("bg_done", (done, result)))
            except Exception as exc:
                msg = "{}：{}".format(err_prefix, exc)
                write_log(msg)
                self.msgq.put(("log", "[{}] {}".format(datetime.now().strftime("%H:%M:%S"), msg)))
                self.msgq.put(("status", "出错"))
        threading.Thread(target=worker, daemon=True).start()


def main():
    ap = argparse.ArgumentParser(description="Model Route Console（GUI，无弹窗）")
    ap.add_argument("--no-auto", action="store_true", help="启动后不自动检测")
    args = ap.parse_args()
    root = tk.Tk()
    App(root, auto=not args.no_auto)
    root.mainloop()


if __name__ == "__main__":
    main()
