#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立模块：大模型指纹检验 / 对比（基于开源项目 relaycheck + Dubias）。

开源依据
--------
A. relaycheck：https://github.com/YanYunCY/relaycheck  (MIT, v0.2.2)
   方法：24 有限选项探针 × 24 采样 + 置换卡方 / Cauchy 组合，另查协议/计费/上下文。
   参考库：gpt-6-astra、gpt-6.1-sol、gpt-6.1-terra、gpt-6-luna、gpt-5.3-codex。
B. Dubias：https://github.com/Ikaleio/dubias  (MIT, lmfpd 0.4.0)
   方法：36 道固定整数题（1~355）+ 分词器探测，与统一参考库比对排名并给置信度。
   参考库含 gpt-6.3-astra、gpt-6.2-sol、gpt-6.2-astra、gpt-6.1-terra、
         gpt-6-astra、gpt-5.6-luna、claude-opus-5.6 等（见 data/unified_bank.json）。

为什么两套：relaycheck 的参考指纹没有 6.2 / 6.3 系，也没有 Claude；
gpt-6.3-astra 必须用 Dubias 才有现成参考可比。本模块按模型自动选引擎，
不自己实现探针或统计算法，只做封装、参考指纹管理、报告对比。

关键纪律
--------
- API key 只从环境变量（默认 RELAY_KEY）读取，不进命令行、不写指纹文件、不落盘。
- 模块本身绝不主动发起任何外部请求；只有用户显式执行 check / fingerprint 时才调用上游 CLI。
- 指纹检验是统计证据，不是铁证；库外模型无法证真，只做事伪与相似度对比。

用法示例
--------
  python fingerprint_check.py refs
  python fingerprint_check.py tiers
  python fingerprint_check.py setup
  # 默认：Dubias CLI，3 题一轮 + 分词器探针 + effort=low（约 ¥0.05/次），--tier 自动从本地配置读 key
  python fingerprint_check.py check --tier "lottery/codex专用" --model gpt-6.3-astra
  python fingerprint_check.py check --tier "lottery/codex专用" --model gpt-6.1-terra --lang zh
  python fingerprint_check.py check --base-url https://relay.example.com/v1 --model gpt-6.1-sol --probes identity
  python fingerprint_check.py fingerprint --base-url https://api.openai.com/v1 --model gpt-6.1-terra --out refs/gpt-6.1-terra.json
  python fingerprint_check.py compare private/fp_a.json private/fp_b.json
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
PRIVATE = HERE / "private"
UPSTREAM = "https://github.com/YanYunCY/relaycheck"
DUBIAS = "https://github.com/Ikaleio/dubias"
UPSTREAM_LICENSE = "MIT"

# Dubias unified_bank.json 中与本项目直接相关的模型（已核验存在）
DUBIAS_REFS = (
    "gpt-6.3-astra",
    "gpt-6.2-sol",
    "gpt-6.2-astra",
    "gpt-6.1-terra",
    "gpt-6-astra",
    "gpt-5.6-luna",
    "claude-opus-5.6",
)


def engine_for(model: str) -> str:
    """按声称模型自动选择有对应参考指纹的开源引擎。"""
    m = model.lower()
    if m in BUILTIN_REFS or m.startswith("gpt-6.1-") or m.startswith("gpt-6-luna") or m.startswith("gpt-5.3-codex"):
        return "relaycheck"
    return "dubias"  # 6.2 / 6.3 / Claude / 其他新模型：relaycheck 无参考，用 Dubias 库

# relaycheck refs/ 内置参考指纹（2026-10-31 校准，探针集 v2）
BUILTIN_REFS: Dict[str, Dict[str, Any]] = {
    "gpt-6-luna": {"api": "responses / chat", "note": "官方基线；另含 @openai 协议变体"},
    "gpt-6.1-sol": {"api": "responses / chat", "note": "官方基线；另含 @openai 协议变体"},
    "gpt-6.1-terra": {"api": "responses / chat", "note": "官方基线；另含 @openai 协议变体"},
    "gpt-6-astra": {"api": "responses", "note": "官方基线；与 gpt-6.1-sol 分布接近，单靠采样探针对该对不敏感"},
    "gpt-5.3-codex": {"api": "responses", "note": "官方基线"},
}

EXIT_CODES = {
    0: "一致（行为与参考指纹相符，无协议/计费/上下文异常）",
    1: "不一致（统计上不像声称的模型，或存在协议/计费异常）",
    2: "存疑 / 无法判定（缺参考指纹或信号不足）",
    3: "运行错误（网络 / 参数 / 环境问题）",
}

PROBE_GROUPS = ("identity", "protocol", "billing", "context")


# --------------------------------------------------------------------------- #
# 上游 CLI 定位
# --------------------------------------------------------------------------- #

def _node_bin_dirs() -> List[Path]:
    """列出本机可能的 Node/npx 安装目录（WorkBuddy 自带、系统安装、scoop、fnm）。"""
    home = Path.home()
    dirs: List[Path] = []
    wb = home / ".workbuddy" / "binaries" / "node" / "versions"
    if wb.is_dir():
        dirs.extend(sorted(wb.glob("*"), key=lambda p: p.name, reverse=True))
    for raw in (
        os.environ.get("ProgramFiles"),
        os.environ.get("ProgramFiles(x86)"),
        r"C:\Program Files\nodejs",
        r"C:\Program Files (x86)\nodejs",
    ):
        if raw:
            dirs.append(Path(raw) / "nodejs" if not str(raw).lower().endswith("nodejs") else Path(raw))
    dirs += [
        home / "AppData" / "Local" / "Programs" / "nodejs",
        home / "AppData" / "Roaming" / "npm",
        home / "scoop" / "shims",
        home / "scoop" / "apps" / "nodejs-lts" / "current",
    ]
    fnm = home / "AppData" / "Roaming" / "fnm" / "node-versions"
    if fnm.is_dir():
        dirs.extend(sorted((fnm.glob("*/installation")), reverse=True))
    return [d for d in dirs if d.is_dir()]


def _find_node_tool(name: str) -> str:
    """pythonw / GUI 的 PATH 常不含 Node，按绝对路径兜底定位 node / npx。"""
    found = shutil.which(name)
    if found:
        return found
    exts = (".cmd", ".exe", "") if os.name == "nt" else ("",)
    for d in _node_bin_dirs():
        for ext in exts:
            p = d / (name + ext)
            if p.is_file():
                return str(p)
    return name


def _node_env() -> Dict[str, str]:
    """把 Node 目录补进子进程 PATH，保证 npx 内部能调起 node。"""
    env = os.environ.copy()
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for d in _node_bin_dirs():
        s = str(d)
        if s not in parts:
            parts.append(s)
    env["PATH"] = os.pathsep.join(parts)
    return env


def relaycheck_cmd() -> List[str]:
    """返回调用上游 relaycheck 的命令前缀，支持本地构建或 npx 拉取。"""
    custom = os.environ.get("RELAYCHECK_BIN")
    if custom:
        parts = shlex.split(custom)
        if parts:
            return parts
    local_cli = HERE / "relaycheck" / "dist" / "cli.js"
    if local_cli.exists():
        return [_find_node_tool("node"), str(local_cli)]
    return [_find_node_tool("npx"), "-y", "relaycheck"]


def _run(cmd: List[str], timeout: float = 900.0) -> Dict[str, Any]:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
        env=_node_env(),
    )
    return {
        "cmd": cmd,
        "returncode": proc.returncode,
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
        "exit_meaning": EXIT_CODES.get(proc.returncode, "未知退出码"),
    }


# --------------------------------------------------------------------------- #
# 核心能力：验货 / 生成参考 / 报告对比
# --------------------------------------------------------------------------- #

def check_endpoint(
    base_url: str,
    model: str,
    *,
    key_env: str = "RELAY_KEY",
    api: Optional[str] = None,
    probes: str = "all",
    samples: Optional[int] = None,
    ref: Optional[str] = None,
    lang: str = "zh",
    json_out: Optional[str] = None,
    html_out: Optional[str] = None,
    card_out: Optional[str] = None,
    show_host: bool = False,
    timeout: float = 900.0,
) -> Dict[str, Any]:
    """调用开源 relaycheck 验货；key 只由上游从环境变量读取。"""
    if not os.environ.get(key_env):
        raise EnvironmentError(
            "环境变量 {} 未设置；relaycheck 只从环境变量读 key，不接收命令行明文".format(key_env)
        )
    cmd = relaycheck_cmd() + [base_url, "--model", model, "--key-env", key_env, "--lang", lang]
    if api:
        cmd += ["--api", api]
    if probes:
        cmd += ["--probes", probes]
    if samples:
        cmd += ["--samples", str(samples)]
    if ref:
        cmd += ["--ref", ref]
    if json_out:
        cmd += ["--json", json_out]
    if html_out:
        cmd += ["--html", html_out]
    if card_out:
        cmd += ["--card", card_out]
    if show_host:
        cmd += ["--show-host"]
    return _run(cmd, timeout=timeout)


def make_reference(
    base_url: str,
    model: str,
    out: str,
    *,
    key_env: str = "RELAY_KEY",
    api: Optional[str] = None,
    timeout: float = 900.0,
) -> Dict[str, Any]:
    """用可信官方端点生成参考指纹，供之后核对中转档位。"""
    if not os.environ.get(key_env):
        raise EnvironmentError("环境变量 {} 未设置".format(key_env))
    cmd = relaycheck_cmd() + ["fingerprint", base_url, "--model", model, "--key-env", key_env, "--out", out]
    if api:
        cmd += ["--api", api]
    return _run(cmd, timeout=timeout)


def detect_dubias(
    base_url: str,
    model: str,
    *,
    key_env: str = "RELAY_KEY",
    api: str = "responses",
    effort: str = "",
    count: int = 3,
    parallel: int = 3,
    timeout: float = 120.0,
) -> Dict[str, Any]:
    """调用 Dubias Python SDK (lmfpd) 做数字指纹对比；key 只从环境变量读。"""
    api_key = os.environ.get(key_env)
    if not api_key:
        raise EnvironmentError("环境变量 {} 未设置".format(key_env))
    try:
        import lmfpd
    except ImportError as exc:
        raise RuntimeError(
            "缺少 lmfpd（Dubias Python SDK）；执行 pip install lmfpd 后重试"
        ) from exc
    detector = lmfpd.load()
    result = detector.detect(
        base_url,
        api_key,
        model,
        api=api,
        effort=effort,
        count=count,
        parallel=parallel,
        timeout=timeout,
    )
    analysis = result.get("analysis") if isinstance(result, dict) else None
    return {
        "engine": "dubias",
        "built_at": getattr(detector, "built_at", None),
        "prediction": analysis.get("prediction") if isinstance(analysis, dict) else None,
        "error": result.get("error") if isinstance(result, dict) else None,
        "samples": result.get("samples") if isinstance(result, dict) else None,
        "raw": result,
    }


def dubias_cli_cmd() -> List[str]:
    """返回调用 Dubias 官方 Node CLI 的命令前缀（支持本地 lmfpd 覆盖）。"""
    custom = os.environ.get("LMFPD_BIN")
    if custom:
        return shlex.split(custom)
    return [_find_node_tool("npx"), "-y", "lmfpd@latest"]


API_MAP = {"responses": "responses", "openai": "chatcompletion", "anthropic": "message"}


def dubias_cli_check(
    base_url: str,
    model: str,
    *,
    key_env: str = "RELAY_KEY",
    effort: str = "low",
    count: int = 3,
    repeat: int = 1,
    tokenizer: bool = True,
    api: str = "responses",
    timeout: float = 120.0,
) -> Dict[str, Any]:
    """调用 Dubias CLI 做 3 题一轮检测 + 分词器探针；key 走环境变量 API_KEY。"""
    if not os.environ.get(key_env):
        raise EnvironmentError("环境变量 {} 未设置".format(key_env))
    env = _node_env()
    env["API_KEY"] = os.environ[key_env]
    env["FPD_NO_UPDATE_CHECK"] = "1"
    cmd = dubias_cli_cmd() + ["-b", base_url, "-m", model,
                              "-a", API_MAP.get(api, api),
                              "--json", "--count", str(count), "-n", str(repeat),
                              "--timeout", str(int(timeout))]
    if effort:
        cmd += ["-e", effort]
    if tokenizer:
        cmd += ["--tokenizer"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout * max(6, repeat * (count + 3)),
                          encoding="utf-8", errors="replace", env=env)
    return {
        "cmd": cmd,
        "returncode": proc.returncode,
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
        "exit_meaning": "0=产出排名（不代表一致）；详见分析字段",
    }


def dubias_bank_models() -> List[str]:
    """列出 Dubias 参考库中的全部模型名（需已安装 lmfpd 并首次下载参考数据）。"""
    try:
        import lmfpd
    except ImportError as exc:
        raise RuntimeError("缺少 lmfpd；执行 pip install lmfpd") from exc
    detector = lmfpd.load()
    scorer = getattr(detector, "_scorer", None)
    rows = getattr(scorer, "models", None)
    if isinstance(rows, (list, tuple)) and rows:
        return sorted(str(r[0]) for r in rows if isinstance(r, (list, tuple)) and r)
    return list(DUBIAS_REFS)


def _extract_verdict(doc: Any) -> Dict[str, Any]:
    """宽松提取 relaycheck --json 报告里的结论、p 值与分组状态。"""
    if not isinstance(doc, dict):
        return {"verdict": None, "p_value": None, "groups": {}}
    verdict = (
        doc.get("verdict")
        or doc.get("conclusion")
        or doc.get("status")
        or (doc.get("summary") or {}).get("verdict")
    )
    pval = doc.get("p_value") or doc.get("pvalue") or doc.get("p")
    if pval is None and isinstance(doc.get("identity"), dict):
        pval = doc["identity"].get("p_value") or doc["identity"].get("p")
    groups: Dict[str, Any] = {}
    for g in PROBE_GROUPS:
        node = doc.get(g) or (doc.get("groups") or {}).get(g)
        if isinstance(node, dict):
            groups[g] = node.get("status") or node.get("verdict") or node.get("result")
        elif isinstance(node, str):
            groups[g] = node
    return {"verdict": verdict, "p_value": pval, "groups": groups, "raw_keys": sorted(doc.keys())}


def compare_reports(path_a: str, path_b: str) -> Dict[str, Any]:
    """离线对比两份 relaycheck --json 报告（两个档位 / 同一档位前后两次）。"""
    da = json.loads(Path(path_a).read_text(encoding="utf-8"))
    db = json.loads(Path(path_b).read_text(encoding="utf-8"))
    a, b = _extract_verdict(da), _extract_verdict(db)
    changed = []
    for g in sorted(set(a["groups"]) | set(b["groups"])):
        va, vb = a["groups"].get(g), b["groups"].get(g)
        if va != vb:
            changed.append({"group": g, "a": va, "b": vb})
    return {
        "a": {"path": path_a, **a},
        "b": {"path": path_b, **b},
        "verdict_same": a["verdict"] == b["verdict"],
        "group_changes": changed,
    }


# --------------------------------------------------------------------------- #
# 项目档位读取（复用 api_sources / channel_controller，不重复造轮子）
# --------------------------------------------------------------------------- #

def find_tier(name: str) -> Optional[Dict[str, str]]:
    """按档位名从 private/api_sources.json 取 url/key（仅内存，不打印、不落盘）。"""
    src = PRIVATE / "api_sources.json"
    if not src.exists():
        return None
    try:
        doc = json.loads(src.read_text(encoding="utf-8"))
        for s in (doc.get("sources") or []):
            if name.lower() in str(s.get("name") or "").lower():
                return {"name": s.get("name") or "", "url": s.get("url") or "", "key": s.get("key") or ""}
    except (OSError, ValueError):
        pass
    return None


def load_tiers() -> List[Dict[str, Any]]:
    """从 private/api_sources.json 读取可用档位（只取非敏感展示字段）。"""
    src = PRIVATE / "api_sources.json"
    if not src.exists():
        return []
    sys.path.insert(0, str(HERE))
    try:
        import api_sources as apis
        import channel_controller as cc

        cfg = cc.load_json(cc.CFG, {})
        key_index = getattr(cc, "_key_index", None)
        out = []
        for s in (apis.load_sources().get("sources") or []):
            t = apis.to_tier(s, cfg, key_index)
            out.append({
                "name": s.get("name") or "",
                "tier": cc.tier_display(t),
                "platform": t.get("platform"),
                "rate": t.get("rate"),
                "url": t.get("url") or "",
                "model_hint": s.get("model") or "",
            })
        return out
    except Exception as exc:
        print("读取档位失败：{}: {}".format(type(exc).__name__, exc), file=sys.stderr)
        return []


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="大模型指纹检验 / 对比（基于开源项目 relaycheck）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("refs", help="列出两套开源参考指纹及覆盖边界")
    sub.add_parser("bank", help="列出 Dubias 参考库中的全部模型名")
    sub.add_parser("tiers", help="列出本项目可用于检验的档位（不显示 key）")
    sub.add_parser("setup", help="打印上游安装与参考指纹同步说明")

    p_check = sub.add_parser("check", help="对档位/端点做大模型指纹验货")
    p_check.add_argument("--engine", choices=["auto", "relaycheck", "dubias"], default="auto",
                         help="auto 按模型自动选有参考指纹的引擎（6.3-astra/6.2-sol → dubias）")
    p_check.add_argument("--effort", default="low", help="Dubias 推理强度（默认 low，官方 6.3-astra 采样口径）")
    p_check.add_argument("--count", type=int, default=3, help="Dubias 每轮题数（1~3，默认 3）")
    p_check.add_argument("--parallel", type=int, default=3, help="Dubias SDK 并发数（默认 3）")
    p_check.add_argument("--repeat", type=int, default=1, help="Dubias 重复轮数（默认 1）")
    p_check.add_argument("--tokenizer", dest="tokenizer", action="store_true", default=True,
                         help="默认开启分词器探针（与 3 题检测一起跑，约 ¥0.05/次）")
    p_check.add_argument("--no-tokenizer", dest="tokenizer", action="store_false",
                         help="关闭分词器探针，只跑数字指纹（约 ¥0.041/次）")
    p_check.add_argument("--sdk", action="store_true", help="强制用 Python SDK 而非默认终端 CLI")
    p_check.add_argument("--base-url", help="OpenAI 兼容 / Anthropic 端点 base_url")
    p_check.add_argument("--tier", help="按项目档位名取 base_url（匹配 api_sources.json 的 name）")
    p_check.add_argument("--model", required=True, help="声称的模型名，如 gpt-6.1-terra")
    p_check.add_argument("--key-env", default="RELAY_KEY", help="key 所在环境变量名（默认 RELAY_KEY）")
    p_check.add_argument("--api", choices=["auto", "openai", "responses", "anthropic"], help="协议类型")
    p_check.add_argument("--probes", default="all", help="探针组：all 或 identity,protocol,billing,context")
    p_check.add_argument("--samples", type=int, help="每个探针采样次数（默认 24）")
    p_check.add_argument("--ref", help="指定参考指纹文件（默认按模型名自动匹配上游内置）")
    p_check.add_argument("--lang", default="zh", choices=["zh", "en"])
    p_check.add_argument("--json", dest="json_out", help="输出机器可读 JSON 报告路径")
    p_check.add_argument("--html", dest="html_out", help="输出完整 HTML 报告路径")
    p_check.add_argument("--card", dest="card_out", help="输出 SVG 分享卡路径")
    p_check.add_argument("--show-host", action="store_true", help="SVG 分享卡显示中转主机名")
    p_check.add_argument("--timeout", type=float, default=900.0)

    p_fp = sub.add_parser("fingerprint", help="从可信官方端点生成参考指纹")
    p_fp.add_argument("--base-url", required=True)
    p_fp.add_argument("--model", required=True)
    p_fp.add_argument("--out", required=True, help="输出 refs/<model>.json")
    p_fp.add_argument("--key-env", default="RELAY_KEY")
    p_fp.add_argument("--api", choices=["openai", "responses", "anthropic"])

    p_cmp = sub.add_parser("compare", help="离线对比两份 relaycheck --json 报告")
    p_cmp.add_argument("report_a")
    p_cmp.add_argument("report_b")
    p_cmp.add_argument("--json", dest="json_out", help="把对比结果写为 JSON")

    args = ap.parse_args(argv)

    if args.cmd == "refs":
        print("引擎 A：{} ({}) —— 统计探针集 v2".format(UPSTREAM, UPSTREAM_LICENSE))
        for name, info in BUILTIN_REFS.items():
            print("  {:<16} {:<20} {}".format(name, info["api"], info["note"]))
        print("\n引擎 B：{} ({}) —— 整数指纹库，含 6.2 / 6.3 / Claude".format(DUBIAS, UPSTREAM_LICENSE))
        for name in DUBIAS_REFS:
            print("  {}".format(name))
        print("\n自动选型：gpt-6.3-astra / 6.2-sol / 6.2-astra / Claude → dubias；")
        print("          6.1-terra / 6.1-sol / 6-astra / 6-luna / 5.3-codex → relaycheck。")
        print("边界：relaycheck 无 6.2/6.3 和 Claude 参考；gpt-6.1-sol 冒充 gpt-6-astra 未能区分；")
        print("      跨协议有偏移。两套都只做库内排名/统计证据，库外模型不能证真。")
        return 0

    if args.cmd == "bank":
        try:
            for name in dubias_bank_models():
                print(name)
        except Exception as exc:
            print("错误：{}".format(exc), file=sys.stderr)
            return 3
        return 0

    if args.cmd == "tiers":
        tiers = load_tiers()
        print("项目可用档位（共 {} 个，key 已隐藏）：".format(len(tiers)))
        for t in tiers:
            print("  {:<22} {:<58} {}".format(t["name"] or "(无名)", t["tier"], t["url"]))
        return 0

    if args.cmd == "setup":
        try:
            node_ver = subprocess.check_output(["node", "--version"], text=True, timeout=5).strip()
        except Exception:
            node_ver = "未检测到 node"
        print("1) 确认 Node >= 20（当前：{}）".format(node_ver))
        print("2) 直接运行（首次自动拉取）：npx -y relaycheck --help")
        print("3) 或固定版本：npm install -g relaycheck")
        print("4) 参考指纹在 {}/refs/；新增模型请用可信官方端点生成：".format(UPSTREAM))
        print("   RELAY_KEY=<官方key> npx -y relaycheck fingerprint https://api.openai.com/v1 --model <model> --out refs/<model>.json")
        print("5) 本模块可设 RELAYCHECK_BIN 指向本地 dist/cli.js，避免每次 npx 解析。")
        print("\n6.2/6.3/Claude 需 Dubias 参考库：pip install lmfpd（Python 3.10+，首次自动缓存约 7.5 MB 参考数据）")
        print("   python fingerprint_check.py bank   # 列出 Dubias 参考库全部模型")
        print("\n终端默认口径（Dubias 引擎）：3 题一轮 + 分词器探针 + effort=low，走官方 CLI；")
        print("   python fingerprint_check.py check --tier \"lottery/codex专用\" --model gpt-6.3-astra")
        print("   --no-tokenizer 可省掉探针；--repeat 2 多轮；--sdk 切回 Python SDK；")
        print("   --tier 时若未设 RELAY_KEY，自动从 private/api_sources.json 读入内存，不进命令行。")
        return 0

    try:
        if args.cmd == "check":
            base_url = args.base_url
            if args.tier:
                hit = find_tier(args.tier) or {}
                base_url = hit.get("url")
                if not base_url:
                    match = [t for t in load_tiers() if args.tier.lower() in (t["name"] or "").lower()]
                    base_url = match[0]["url"] if match else None
                if not base_url:
                    print("错误：找不到档位 '{}'".format(args.tier), file=sys.stderr)
                    return 2
                # 仅当用户未显式提供环境变量时，从本地私有配置读入内存；不打印、不写盘、不进命令行
                key_from_cfg = False
                if hit.get("key") and not os.environ.get(args.key_env):
                    os.environ[args.key_env] = hit["key"]
                    key_from_cfg = True
                print("[档位] {}{}".format(
                    hit.get("name") or args.tier,
                    "（key 已从本地配置读入内存）" if key_from_cfg else ""))
            if not base_url:
                print("错误：请用 --base-url 或 --tier 指定待测端点", file=sys.stderr)
                return 2
            engine = engine_for(args.model) if args.engine == "auto" else args.engine
            print("[引擎] {}（模型 {}）".format(engine, args.model))
            if engine == "dubias":
                if not args.sdk:
                    res = dubias_cli_check(
                        base_url, args.model, key_env=args.key_env, effort=args.effort,
                        count=args.count, repeat=args.repeat, tokenizer=args.tokenizer,
                        api=args.api or "responses", timeout=args.timeout,
                    )
                    noise = [l for l in res["stderr"].splitlines()
                             if l.strip() and not l.strip().startswith("npm notice")]
                    if noise:
                        print("\n".join(noise), file=sys.stderr)
                    try:
                        doc = json.loads(res["stdout"])
                        for i, rd in enumerate(doc.get("rounds") or []):
                            a = rd.get("analysis") or {}
                            print("[轮次 {}] prediction={} probability={} top3={}".format(
                                i + 1, a.get("prediction"), a.get("probability"),
                                [(r.get("model"), round(r.get("score") or 0, 3))
                                 for r in (a.get("results") or [])[:3]]))
                        tv = (doc.get("tokenizer") or {}).get("verdict") or {}
                        if tv:
                            print("[分词器] kind={} top={} status={} confidence={}".format(
                                tv.get("kind"), (tv.get("top") or {}).get("id"),
                                (tv.get("claim") or {}).get("status"), tv.get("confidence")))
                    except Exception:
                        print(res["stdout"])
                    if args.json_out:
                        Path(args.json_out).write_text(res["stdout"] + "\n", encoding="utf-8")
                    return 0 if res["returncode"] == 0 else 3
                res = detect_dubias(
                    base_url, args.model, key_env=args.key_env,
                    api=args.api or ("responses" if "gpt" in args.model.lower() else "messages"),
                    effort=args.effort, count=args.count, parallel=args.parallel, timeout=args.timeout,
                )
                if res["error"]:
                    print("错误：{}".format(res["error"]), file=sys.stderr)
                    return 3
                print(json.dumps(res["prediction"], ensure_ascii=False, indent=2))
                if args.json_out:
                    Path(args.json_out).write_text(
                        json.dumps(res["raw"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                return 0
            res = check_endpoint(
                base_url, args.model, key_env=args.key_env, api=args.api, probes=args.probes,
                samples=args.samples, ref=args.ref, lang=args.lang, json_out=args.json_out,
                html_out=args.html_out, card_out=args.card_out, show_host=args.show_host,
                timeout=args.timeout,
            )
            if res["stdout"]:
                print(res["stdout"])
            if res["stderr"]:
                print(res["stderr"], file=sys.stderr)
            print("[退出码 {}] {}".format(res["returncode"], res["exit_meaning"]))
            return res["returncode"]

        if args.cmd == "fingerprint":
            res = make_reference(args.base_url, args.model, args.out, key_env=args.key_env, api=args.api)
            if res["stdout"]:
                print(res["stdout"])
            if res["stderr"]:
                print(res["stderr"], file=sys.stderr)
            return res["returncode"]

        if args.cmd == "compare":
            out = compare_reports(args.report_a, args.report_b)
            print("A: {}  verdict={}  p={}".format(args.report_a, out["a"]["verdict"], out["a"]["p_value"]))
            print("B: {}  verdict={}  p={}".format(args.report_b, out["b"]["verdict"], out["b"]["p_value"]))
            print("结论一致：{}".format("是" if out["verdict_same"] else "否"))
            if out["group_changes"]:
                print("分组差异：")
                for c in out["group_changes"]:
                    print("  {:<10} A={}  B={}".format(c["group"], c["a"], c["b"]))
            else:
                print("分组状态无差异")
            if args.json_out:
                Path(args.json_out).write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            return 0
    except Exception as exc:
        print("错误：{}: {}".format(type(exc).__name__, exc), file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
