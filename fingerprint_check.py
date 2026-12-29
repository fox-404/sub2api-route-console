#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立模块：TLS/HTTP2 指纹对比检验。

开源依据
--------
上游项目：https://github.com/North-web-dev/fpcheck  (MIT, v0.2.0)
基线来源：https://github.com/North-web-dev/fpcheck/blob/main/internal/profiles/profiles.json
参考标准：FoxIO JA4+ (https://github.com/FoxIO-LLC/ja4, JA4 = BSD-3-Clause)

fpcheck 自身是 Go 程序，需要自托管并终止 TLS 才能从原始 ClientHello 读取
JA3/JA4/JA4H 与 Akamai HTTP/2 指纹；本模块不重复造测量轮子，而是：
  1) 内置并缓存 fpcheck 的浏览器基线 profile（--sync 可更新）；
  2) 实现与 fpcheck diff 一致的「分段感知」对比引擎（JA4 a/b/c + Akamai H2）；
  3) 若本机已部署 fpcheck 二进制或本地服务，可直接调用其 report/diff；
  4) 也可用现成的观测 JSON（fpcheck /api/all、tls.peet.ws/api/all、
     tls.browserleaks.com/json 等）离线对比，不主动发起任何外部请求。

用法示例
--------
  python fingerprint_check.py targets
  python fingerprint_check.py diff --json obs.json --target chrome131
  python fingerprint_check.py all   --json obs.json
  python fingerprint_check.py diff --url https://127.0.0.1:8443/api/all --target chrome142
  python fingerprint_check.py diff --fpcheck-bin ./fpcheck --url https://127.0.0.1:8443/api/all --target chrome131
  python fingerprint_check.py sync
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
CACHE_PATH = HERE / "private" / "fp_profiles.json"
UPSTREAM_PROFILES_URL = (
    "https://raw.githubusercontent.com/North-web-dev/fpcheck/main/internal/profiles/profiles.json"
)
UPSTREAM_REPO = "https://github.com/North-web-dev/fpcheck"
UPSTREAM_LICENSE = "MIT"

# fpcheck v0.2.0 internal/profiles/profiles.json 的离线副本
BUILTIN_PROFILES: Dict[str, Any] = {
    "version": 1,
    "source": UPSTREAM_PROFILES_URL,
    "license": UPSTREAM_LICENSE,
    "note": (
        "JA4 a 段与 Akamai HTTP/2 串稳定；b/c 段随浏览器版本漂移，"
        "标注 approximate 的条目仅作参考，建议用 fpcheck report 对目标浏览器实测后钉死。"
    ),
    "profiles": [
        {
            "name": "chrome131",
            "description": "Chrome 120-131 desktop (Windows/macOS/Linux)",
            "accuracy": "verified: ja4 a+b stable across Chrome 120-131; c matches ~Chrome 124-131",
            "ja4": "t13d1516h2_8daaf6152771_b0da82dd1658",
            "akamai_h2": "1:65536;2:0;4:6291456;6:262144|15663105|0|m,a,s,p",
        },
        {
            "name": "chrome142",
            "description": "Chrome 133+ desktop (after the post-131 signature-algorithm change)",
            "accuracy": "approximate: ja4 a+b stable as Chrome, c changed after 131 - capture locally to pin c",
            "ja4": "t13d1516h2_8daaf6152771",
            "akamai_h2": "1:65536;2:0;4:6291456;6:262144|15663105|0|m,a,s,p",
        },
        {
            "name": "firefox",
            "description": "Firefox desktop (recent)",
            "accuracy": "approximate: ja4 a-segment verified (t13d1715h2); hashes vary by version",
            "ja4": "t13d1715h2",
            "akamai_h2": "1:65536;4:131072;5:16384|12517377|3:0:0:201,5:0:0:101,7:0:0:1,9:0:7:1,11:0:3:1,13:0:0:241|m,p,a,s",
        },
        {
            "name": "safari",
            "description": "Safari 17 desktop (macOS)",
            "accuracy": "approximate: verify locally",
            "ja4": "t13d1913h2",
            "akamai_h2": "4:4194304;3:100|10485760|0|m,s,a,p",
        },
    ],
}

COMPARE_FIELDS = ("ja4", "akamai_h2", "ja4h")
JA4_PARTS = ("ja4_a", "ja4_b", "ja4_c")


# --------------------------------------------------------------------------- #
# 基线读取 / 同步
# --------------------------------------------------------------------------- #

def load_profiles(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """优先读本地缓存，其次用内置副本。"""
    p = Path(path) if path else CACHE_PATH
    try:
        if p.exists():
            doc = json.loads(p.read_text(encoding="utf-8"))
            profiles = doc.get("profiles") if isinstance(doc, dict) else doc
            if isinstance(profiles, list) and profiles:
                return profiles
    except (OSError, ValueError):
        pass
    return list(BUILTIN_PROFILES["profiles"])


def get_profile(name: str, profiles: Optional[Iterable[Dict[str, Any]]] = None) -> Optional[Dict[str, Any]]:
    for prof in (profiles if profiles is not None else load_profiles()):
        if str(prof.get("name", "")).lower() == name.lower():
            return prof
    return None


def sync_profiles(out: Optional[Path] = None, timeout: float = 12.0) -> Tuple[Path, str]:
    """手动从上游仓库拉取最新浏览器基线；失败则保留现有缓存。"""
    dest = Path(out) if out else CACHE_PATH
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        req = urllib.request.Request(UPSTREAM_PROFILES_URL, headers={"User-Agent": "sub2api-fingerprint-check"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
        doc = json.loads(raw)
        if not isinstance(doc, dict) or not isinstance(doc.get("profiles"), list):
            raise ValueError("上游返回的 profiles 格式不合法")
        doc["source"] = UPSTREAM_PROFILES_URL
        doc["license"] = UPSTREAM_LICENSE
        dest.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return dest, "已同步 {} 个基线 profile（来源：{}）".format(len(doc["profiles"]), UPSTREAM_PROFILES_URL)
    except Exception as exc:
        return dest, "同步失败（{}），继续使用内置/现有基线：{}".format(type(exc).__name__, exc)


# --------------------------------------------------------------------------- #
# 观测指纹归一化
# --------------------------------------------------------------------------- #

def _pick(d: Dict[str, Any], *keys: str) -> Optional[str]:
    for k in keys:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None


def normalize_observation(raw: Dict[str, Any]) -> Dict[str, Any]:
    """把 fpcheck /api/all、tls.peet.ws、browserleaks 三种格式统一成同一结构。"""
    if not isinstance(raw, dict):
        raise ValueError("观测指纹必须是 JSON 对象")
    tls = raw.get("tls") if isinstance(raw.get("tls"), dict) else {}
    h2 = raw.get("http2") if isinstance(raw.get("http2"), dict) else {}
    req = raw.get("request") if isinstance(raw.get("request"), dict) else {}

    ja4 = _pick(raw, "ja4") or _pick(tls, "ja4")
    if not ja4:
        # browserleaks 返回 ja4_r / ja4_o；ja4_r = JA4 raw，ja4_o = 去掉 GREASE 的 JA4
        ja4 = _pick(raw, "ja4_r", "ja4_o")

    akamai = (
        _pick(raw, "akamai_h2", "akamai", "akamai_fingerprint")
        or _pick(h2, "akamai_fingerprint", "akamai_h2")
    )
    ja4h = _pick(raw, "ja4h") or _pick(req, "ja4h")
    ja3 = _pick(raw, "ja3", "ja3_text") or _pick(tls, "ja3_text", "ja3")
    ja3_hash = _pick(raw, "ja3_hash") or _pick(tls, "ja3_hash")

    parts = (ja4.split("_") + ["", "", ""])[:3] if ja4 else ["", "", ""]
    return {
        "ja4": ja4,
        "ja4_a": parts[0] or None,
        "ja4_b": parts[1] or None,
        "ja4_c": parts[2] or None,
        "akamai_h2": akamai,
        "ja4h": ja4h,
        "ja3": ja3,
        "ja3_hash": ja3_hash,
        "user_agent": _pick(raw, "user_agent", "ua"),
        "header_order": raw.get("header_order") or req.get("header_order"),
        "tls_version": _pick(raw, "tls_version") or _pick(tls, "version"),
    }


# --------------------------------------------------------------------------- #
# 分段感知对比（与 fpcheck diff 口径一致）
# --------------------------------------------------------------------------- #

def diff_against(obs: Dict[str, Any], profile: Dict[str, Any]) -> Dict[str, Any]:
    """逐字段对比观测值与基线；基线只钉了部分字段时只比这些字段。"""
    name = str(profile.get("name") or "unnamed")
    diffs: List[Dict[str, str]] = []
    checked: List[str] = []

    ref_ja4 = str(profile.get("ja4") or "").strip()
    ref_parts = ref_ja4.split("_") if ref_ja4 else []
    for i, part in enumerate(JA4_PARTS):
        if i < len(ref_parts) and ref_parts[i]:
            got = obs.get(part)
            want = ref_parts[i]
            checked.append(part)
            if got != want:
                diffs.append({"field": part, "got": got or "(缺失)", "want": want})

    for field in ("akamai_h2", "ja4h"):
        want = profile.get(field)
        if isinstance(want, str) and want.strip():
            got = obs.get(field)
            checked.append(field)
            if got != want.strip():
                diffs.append({"field": field, "got": got or "(缺失)", "want": want.strip()})

    return {
        "target": name,
        "description": profile.get("description") or "",
        "accuracy": profile.get("accuracy") or "",
        "checked": checked,
        "diffs": diffs,
        "ok": not diffs,
        "score": (len(checked) - len(diffs)) / len(checked) if checked else 0.0,
        "observed": obs,
    }


def compare_all(obs: Dict[str, Any], profiles: Optional[Iterable[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    results = [diff_against(obs, p) for p in (profiles if profiles is not None else load_profiles())]
    results.sort(key=lambda r: (-r["score"], len(r["diffs"]), r["target"]))
    return results


def format_diff(result: Dict[str, Any], show_reference: bool = True) -> str:
    lines = ["diff vs {} ({})".format(result["target"], result["description"])]
    if show_reference and result.get("accuracy"):
        lines.append("  accuracy: {}".format(result["accuracy"]))
    if not result["checked"]:
        lines.append("  (基线无可用比对字段)")
    if not result["diffs"]:
        lines.append("  MATCH：{} 全部一致".format(", ".join(result["checked"])))
    else:
        for d in result["diffs"]:
            lines.append("  {:<12} got {}  want {}".format(d["field"], d["got"], d["want"]))
        lines.append("  RESULT：{} 项不符 / 共 {} 项".format(len(result["diffs"]), len(result["checked"])))
    obs = result["observed"]
    aux = []
    if obs.get("ja3_hash"):
        aux.append("ja3_hash={}（浏览器每次连接可能变化，仅参考）".format(obs["ja3_hash"]))
    if obs.get("user_agent"):
        aux.append("ua={}".format(obs["user_agent"][:90]))
    if aux:
        lines.append("  " + " | ".join(aux))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 可选：调用已部署的 fpcheck（本地服务 / 二进制）
# --------------------------------------------------------------------------- #

def fetch_fpcheck(url: str, timeout: float = 10.0) -> Dict[str, Any]:
    """从用户显式指定的 fpcheck 服务读取观测指纹（默认指向本机 127.0.0.1）。"""
    req = urllib.request.Request(url, headers={"User-Agent": "sub2api-fingerprint-check"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def call_fpcheck_binary(binary: str, target: str, url: str, timeout: float = 15.0) -> Dict[str, Any]:
    """直接执行 fpcheck diff，返回 stdout / returncode 供调用方展示。"""
    exe = shutil.which(binary) or binary
    if not Path(exe).exists():
        raise FileNotFoundError("未找到 fpcheck 可执行文件：{}".format(binary))
    cmd = [exe, "diff", "--target", target, "--url", url]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, encoding="utf-8", errors="replace")
    return {
        "cmd": cmd,
        "returncode": proc.returncode,
        "stdout": proc.stdout.strip(),
        "stderr": proc.stderr.strip(),
        "ok": proc.returncode == 0,
    }


def load_observation_from_arg(json_arg: Optional[str]) -> Optional[Dict[str, Any]]:
    """--json 支持文件路径、JSON 字符串，或 '-' 表示从 stdin 读。"""
    if not json_arg:
        return None
    if json_arg == "-":
        raw = sys.stdin.read()
    elif Path(json_arg).exists():
        raw = Path(json_arg).read_text(encoding="utf-8")
    else:
        raw = json_arg
    return normalize_observation(json.loads(raw))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="TLS/HTTP2 指纹对比检验（基于 fpcheck 开源基线）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("targets", help="列出可用基线 profile")
    sub.add_parser("sync", help="从 fpcheck 上游同步最新基线到 private/fp_profiles.json")

    p_diff = sub.add_parser("diff", help="与指定浏览器基线对比")
    p_diff.add_argument("--target", default="chrome131", help="基线名：chrome131/chrome142/firefox/safari")
    p_diff.add_argument("--json", dest="json_arg", help="观测指纹 JSON 文件路径或 JSON 字符串；'-' 从 stdin 读")
    p_diff.add_argument("--url", default=os.environ.get("FPCHECK_URL"), help="fpcheck 服务 /api/all 地址（需显式指定）")
    p_diff.add_argument("--fpcheck-bin", help="已部署的 fpcheck 可执行文件路径（优先于本地对比引擎）")

    p_all = sub.add_parser("all", help="对全部基线逐一对比并按匹配度排序")
    p_all.add_argument("--json", dest="json_arg")
    p_all.add_argument("--url", default=os.environ.get("FPCHECK_URL"))

    p_obs = sub.add_parser("report", help="只归一化并打印观测指纹")
    p_obs.add_argument("--json", dest="json_arg")
    p_obs.add_argument("--url", default=os.environ.get("FPCHECK_URL"))

    args = ap.parse_args(argv)

    if args.cmd == "targets":
        print("上游项目: {} ({})".format(UPSTREAM_REPO, UPSTREAM_LICENSE))
        for p in load_profiles():
            print("  {:<12} {:<62} ja4={}".format(
                p.get("name"), p.get("description") or "", p.get("ja4") or ""))
        return 0

    if args.cmd == "sync":
        path, msg = sync_profiles()
        print(msg)
        print("缓存位置: {}".format(path))
        return 0

    try:
        if args.cmd == "diff" and args.fpcheck_bin:
            url = args.url or "https://127.0.0.1:8443/api/all"
            out = call_fpcheck_binary(args.fpcheck_bin, args.target, url)
            print(out["stdout"] or out["stderr"])
            return 0 if out["ok"] else 1

        obs = load_observation_from_arg(args.json_arg)
        if obs is None and args.url:
            obs = normalize_observation(fetch_fpcheck(args.url))
        if obs is None:
            print("错误：请用 --json 提供观测指纹，或用 --url 指向已部署的 fpcheck 服务", file=sys.stderr)
            return 2

        if args.cmd == "report":
            print(json.dumps(obs, ensure_ascii=False, indent=2))
            return 0

        if args.cmd == "all":
            for r in compare_all(obs):
                print(format_diff(r))
                print()
            return 0

        prof = get_profile(args.target)
        if not prof:
            print("错误：未知基线 '{}'，可选：{}".format(
                args.target, ", ".join(p.get("name", "") for p in load_profiles())), file=sys.stderr)
            return 2
        result = diff_against(obs, prof)
        print(format_diff(result))
        return 0 if result["ok"] else 1
    except Exception as exc:
        print("错误：{}: {}".format(type(exc).__name__, exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
