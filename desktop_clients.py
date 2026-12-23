#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""桌面端切换：按选中的「中转站源(key) + 模型 ID」生成各桌面客户端的连接配置。

依据鑫旺官方教程 https://lottery.example.com/codex-help/index.html 整理，覆盖：
  - Codex CLI / Codex 桌面版：写 ~/.codex/config.toml（Windows %USERPROFILE%\\.codex\\config.toml）
                               + 环境变量 XINWANG_API_KEY（responses 协议）
  - Claude Code：终端环境变量 ANTHROPIC_BASE_URL / ANTHROPIC_MODEL / ANTHROPIC_AUTH_TOKEN
  - Claude 桌面版：GUI 第三方推理网关字段（bearer）
  - Hermes：hermes model → Custom endpoint（OpenAI 兼容）
  - CC Switch：Codex / Claude Code 两个标签分别添加自定义供应商

两种用法：
- build()                      生成文本供界面展示/复制（不碰本机）。
- apply_codex()/apply_env()    一键落盘：写 config.toml + 用户环境变量，写前自动备份。

安全约定：
- 完整 Key 只经 apply_* 写入用户级环境变量，或返回给『复制 Key』按钮；日志/列表一律脱敏。
- 写 config.toml 前带时间戳备份；只改 model / provider / base_url，保留 MCP、plugins 等无关字段。
- 一键写入后需重启客户端生效；模型 ID 必须是该 Key 分组实际可用的完整 ID。
"""
import os
import re
import shutil
import subprocess
from datetime import datetime

# 官方教程给出的规范地址：OpenAI 兼容 / Claude 原生分开写，避免客户端自动拼 /v1 时重复
DEFAULT_BASE = "https://api.lottery.example.com"

CLIENTS = [
    ("codex_cli", "Codex CLI", "openai", "config.toml + 终端环境变量",
     "https://lottery.example.com/codex-help/index.html#codex-cli-setup"),
    ("codex_desktop", "Codex 桌面版", "openai", "config.toml + 用户环境变量",
     "https://lottery.example.com/codex-help/index.html#codex-desktop-setup"),
    ("claude_code", "Claude Code", "anthropic", "终端环境变量",
     "https://lottery.example.com/codex-help/index.html#claude-code-setup"),
    ("claude_desktop", "Claude 桌面版", "anthropic", "GUI 第三方推理网关",
     "https://lottery.example.com/codex-help/index.html#claude-desktop-setup"),
    ("hermes", "Hermes", "openai", "hermes model → Custom endpoint",
     "https://lottery.example.com/codex-help/index.html#hermes-setup"),
    ("cc_switch", "CC Switch", "both", "GUI 自定义供应商（Codex + Claude Code）",
     "https://lottery.example.com/codex-help/index.html#cc-switch-setup"),
]


def mask_key(key):
    s = str(key or "")
    if not s:
        return "-"
    return s[:9] + "…" + s[-4:] if len(s) > 13 else ("*" * len(s))


def endpoints(base=None):
    """由接口根地址推出 OpenAI 兼容(/v1) 与 Claude 原生(根) 两种地址。"""
    b = str(base or DEFAULT_BASE).strip().rstrip("/")
    if b.endswith("/v1"):
        b = b[:-3].rstrip("/")
    return {"openai": b + "/v1", "anthropic": b}


def _toml_block(model_id, openai_url):
    return (
        '# 合并到已有 config.toml，保留 MCP / 项目 / 工具设置；同名项改原项，勿重复\n'
        'model = "{}"\n'
        'model_provider = "xinwang"\n\n'
        '[model_providers.xinwang]\n'
        'name = "鑫旺Neko API"\n'
        'base_url = "{}"\n'
        'wire_api = "responses"\n'
        'env_key = "XINWANG_API_KEY"\n'
        'requires_openai_auth = false\n'
    ).format(model_id, openai_url)


def _ps_env(var, value):
    """PowerShell：隐藏输入的密钥赋值片段。"""
    if var == "XINWANG_API_KEY":
        return ("$env:XINWANG_API_KEY = [System.Net.NetworkCredential]::new('', "
                "(Read-Host '粘贴鑫旺 API Key' -AsSecureString)).Password")
    return "${} = '{}'".format(var, value)


def build(client_id, key, model_id, base=None, source_name=""):
    """生成单个客户端的切换配置。返回 dict：
    name/protocol/endpoint/fields/config/steps/notes/secret/doc/url。
    """
    urls = endpoints(base)
    key = str(key or "")
    model_id = str(model_id or "YOUR_MODEL_ID").strip() or "YOUR_MODEL_ID"
    meta = next((c for c in CLIENTS if c[0] == client_id), CLIENTS[0])
    _, name, protocol, style, doc = meta
    out = {
        "client": client_id, "name": name, "protocol": protocol, "style": style,
        "doc": doc, "secret": key, "key_masked": mask_key(key),
        "model": model_id, "source": source_name or "", "base": str(base or DEFAULT_BASE),
        "endpoint": urls["anthropic"] if protocol == "anthropic" else urls["openai"],
        "fields": [], "config": "", "steps": [], "notes": [],
    }
    f = out["fields"].append
    s = out["steps"].append
    n = out["notes"].append

    if client_id in ("codex_cli", "codex_desktop"):
        out["endpoint"] = urls["openai"]
        out["config"] = (
            _toml_block(model_id, urls["openai"]) + "\n"
            + "# Windows PowerShell 终端设置密钥（CLI 用；桌面版见下方用户变量步骤）\n"
            + _ps_env("XINWANG_API_KEY", "") + "\n"
        )
        f(("配置文件", "Windows: %USERPROFILE%\\.codex\\config.toml  /  macOS·Linux: ~/.codex/config.toml",
           "合并字段，保留原有 MCP、项目、推理设置"))
        f(("model", model_id, "完整模型 ID，需该分组支持 Responses"))
        f(("model_provider", "xinwang", "与 [model_providers.xinwang] 区块对应"))
        f(("base_url", urls["openai"], "OpenAI 兼容接口；客户端若自动拼 /v1，这里不要再加 /v1"))
        f(("wire_api", "responses", "教程指定协议"))
        f(("env_key", "XINWANG_API_KEY", "这里填变量名，不是 Key 本体"))
        f(("requires_openai_auth", "false", ""))
        f(("密钥环境变量", "XINWANG_API_KEY（当前用户变量）", "值见『复制 Key』；桌面版由启动它的进程继承"))
        s("完全退出 Codex（含后台进程）")
        s("先备份 config.toml，再把上面的 toml 块合并进去（同名项改原项，不要出现两个 [model_providers.xinwang]）")
        s("Windows：开始菜单搜索『编辑账户的环境变量』→ 当前用户变量新建 XINWANG_API_KEY，值填自己的令牌")
        s("macOS：zsh 执行 `open -a \"Codex\" --env XINWANG_API_KEY`（先 read -rs 读入并 export）")
        s("重启客户端，CLI 用 /status 核对 provider 与模型，发『只回复：鑫旺连接成功』")
        n("model 与 model_provider 必须写在第一个 TOML 表头之前")
        n("用户环境变量存在本机、非加密；只在自己电脑设置，停用后删除该变量")

    elif client_id == "claude_code":
        out["endpoint"] = urls["anthropic"]
        out["config"] = (
            "# Windows PowerShell（在要启动 claude 的终端执行）\n"
            "$env:ANTHROPIC_BASE_URL = '{}'\n"
            "$env:ANTHROPIC_MODEL = '{}'\n"
            "Remove-Item Env:ANTHROPIC_API_KEY -ErrorAction SilentlyContinue\n"
            "$env:ANTHROPIC_AUTH_TOKEN = '{}'\n"
            "claude\n\n"
            "# macOS zsh / Linux bash：export ANTHROPIC_BASE_URL='{}'\n"
            "#   export ANTHROPIC_MODEL='{}'  unset ANTHROPIC_API_KEY\n"
            "#   export ANTHROPIC_AUTH_TOKEN='<自己的令牌>'  然后 claude\n"
        ).format(urls["anthropic"], model_id, mask_key(key),
                 urls["anthropic"], model_id)
        f(("ANTHROPIC_BASE_URL", urls["anthropic"], "Claude 原生根地址，不加 /v1、/messages"))
        f(("ANTHROPIC_MODEL", model_id, "分组支持的 Claude 模型 ID"))
        f(("ANTHROPIC_AUTH_TOKEN", mask_key(key) + "（点『复制 Key』取完整值）", "Bearer 令牌认证"))
        f(("ANTHROPIC_API_KEY", "清空 / Remove-Item", "避免与 AUTH_TOKEN 冲突"))
        s("安装并核对版本：`irm https://claude.ai/install.ps1 | iex` → `claude --version`")
        s("选择支持 Claude 原生协议的分组；在终端执行上面的环境变量命令")
        s("进入测试项目目录运行 `claude`，发『只回复：鑫旺连接成功』")
        s("日常诊断用 `claude doctor`；环境变量仅对当前终端有效，新终端需重设")
        n("ANTHROPIC_BASE_URL 用根地址；重复写 /v1 会 404")
        n("若用 CC Switch 或 settings.json 管理，先确认同名字段不会互相覆盖")

    elif client_id == "claude_desktop":
        out["endpoint"] = urls["anthropic"]
        f(("Gateway Base URL / inferenceGatewayBaseUrl", urls["anthropic"], "网关根地址，不要写到 /v1"))
        f(("API Key / inferenceGatewayApiKey", mask_key(key) + "（点『复制 Key』取完整值）", "专用令牌"))
        f(("Auth Scheme / inferenceGatewayAuthScheme", "bearer", "仅服务端明确要求时才改其他方式"))
        f(("模型", model_id, "分组可用的真实 Claude 模型 ID"))
        out["config"] = (
            "inferenceGatewayBaseUrl = {}\n"
            "inferenceGatewayApiKey   = <复制 Key 填这里>\n"
            "inferenceGatewayAuthScheme = bearer\n"
            "model = {}\n"
        ).format(urls["anthropic"], model_id)
        s("Help → Troubleshooting → Enable Developer Mode，按提示重启")
        s("Developer → Configure Third-Party Inference，选网关配置并填写上面四个字段")
        s("保存重启，打开模型选择器选分组内的 Claude 模型，先验证纯文字对话")
        n("桌面网关字段与 Claude Code 的 ANTHROPIC_BASE_URL 不是同一个入口")
        n("claude_desktop_config.json 的 MCP 配置不能替代推理网关")
        n("必须用支持 Anthropic 原生协议的分组，仅有 OpenAI 协议的分组不行")

    elif client_id == "hermes":
        out["endpoint"] = urls["openai"]
        out["config"] = (
            "hermes model\n"
            "# Custom endpoint:\n"
            "#   Base URL: {}\n"
            "#   API Key:  <复制 Key 填这里>\n"
            "#   Model:    {}\n"
            "#   Protocol: OpenAI 兼容\n"
            "hermes\n"
        ).format(urls["openai"], model_id)
        f(("选择", "Custom endpoint", "hermes model 交互界面"))
        f(("Base URL", urls["openai"], "OpenAI 兼容接口"))
        f(("API Key", mask_key(key) + "（点『复制 Key』取完整值）", "Hermes 专用令牌"))
        f(("Model", model_id, "分组允许的完整模型 ID，列表没有可手动输入"))
        f(("Protocol", "OpenAI 兼容", "若出现协议选项"))
        s("按官方安装：`curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash`，重开终端")
        s("运行 `hermes model` → Custom endpoint，填上面四项并保存")
        s("运行 `hermes`，先发『只回复：鑫旺连接成功』，再试不读写文件的任务")
        n("工具任务的模型需 ≥ 64,000 Token 上下文，过小会在启动时被拒绝")
        n("配置目录 ~/.hermes 可能含凭证，不要上传公开仓库")

    elif client_id == "cc_switch":
        out["endpoint"] = urls["openai"]
        f(("供应商名称", "鑫旺Neko API", "Codex 与 Claude Code 两个标签分别添加"))
        f(("Codex · Base URL", urls["openai"], "协议 responses"))
        f(("Codex · 模型 ID", model_id, "分组允许的完整 ID"))
        f(("Claude Code · Base URL", urls["anthropic"], "Anthropic 原生协议"))
        f(("Claude Code · 模型 ID", model_id, "分组允许的 Claude 模型 ID"))
        f(("API Key", mask_key(key) + "（点『复制 Key』取完整值）", "两个标签都要填"))
        out["config"] = (
            "# CC Switch → 选 Codex 标签 → 新增自定义供应商「鑫旺Neko API」\n"
            "#   Base URL: {}   协议: responses   模型: {}\n"
            "# 切到 Claude Code 标签 → 同样新增「鑫旺Neko API」\n"
            "#   Base URL: {}   协议: Anthropic 原生   模型: {}\n"
            "# 两个条目的 API Key 都填自己的鑫旺令牌\n"
        ).format(urls["openai"], model_id, urls["anthropic"], model_id)
        s("从 farion1231/cc-switch 的 Releases 安装；先备份已有客户端配置")
        s("先选 Codex 或 Claude Code 标签，再新增自定义供应商，名称填「鑫旺Neko API」")
        s("按标签分别填 Base URL / 协议 / 模型 / Key，两个工具不要互相粘贴 TOML 与认证格式")
        s("保存并启用，彻底退出再重新打开目标 CLI/IDE；发短消息后到使用记录核对")
        n("若令牌页有『导入 CC Switch』入口可优先用，但仍要核对模型与协议")
        n("切供应商前先结束当前任务；异常时用 CC Switch 备份恢复，勿删整个 .codex/.claude")

    return out


def all_models(models_path_reader):
    """由外部传入的读取函数拿 models.json 的全部模型 ID（去重、保序）。"""
    try:
        data = models_path_reader() or []
    except Exception:
        return []
    ids = []
    for m in data:
        mid = str(m.get("id") or "").strip()
        if mid and mid not in ids:
            ids.append(mid)
    return ids


# ---------------------------------------------------------------- 一键落盘
ENV_KEY_NAME = "XINWANG_API_KEY"


def codex_config_path():
    """Codex 的 config.toml 路径（Windows / macOS / Linux 通用）。"""
    return os.path.join(os.path.expanduser("~"), ".codex", "config.toml")


def _section_bounds(lines, section):
    """返回 (start, end)：section 区块的行号区间；section=None 指顶层（第一个表头之前）。
    end 为开区间（不含下一个表头）。找不到 section 返回 None。
    """
    n = len(lines)
    if section is None:
        end = n
        for i, ln in enumerate(lines):
            if ln.lstrip().startswith("["):
                end = i
                break
        return (0, end)
    head = "[{}]".format(section)
    start = None
    for i, ln in enumerate(lines):
        if ln.strip() == head:
            start = i
            break
    if start is None:
        return None
    end = n
    for j in range(start + 1, n):
        if lines[j].lstrip().startswith("["):
            end = j
            break
    return (start + 1, end)


def _toml_value(value):
    """TOML 值格式化：布尔 true/false 写裸字面量，其余写带引号字符串。"""
    s = str(value)
    return s.lower() if s.lower() in ("true", "false") else '"{}"'.format(s)


def _upsert_toml(lines, key, value, section=None):
    """在指定区块内写入 key = value（存在则替换原值，不存在则追加）。
    只动目标行，其余逐行原样保留。布尔值保持裸字面量，不误写成字符串。
    返回是否发生了改动。
    """
    new_line = '{} = {}'.format(key, _toml_value(value))
    bounds = _section_bounds(lines, section)
    if bounds is None:
        # 区块不存在：新建区块并写入
        lines.append("")
        lines.append("[{}]".format(section))
        lines.append(new_line)
        return True
    start, end = bounds
    pat = re.compile(r"^\s*{}\s*=".format(re.escape(key)))
    for i in range(start, end):
        if pat.match(lines[i]):
            if lines[i] == new_line:
                return False
            lines[i] = new_line
            return True
    # 未找到：插在区块末尾（end 位置）
    lines.insert(end, new_line)
    return True


def set_user_env(name, value):
    """用 setx 写用户级环境变量（永久，重启后对客户端生效）。返回 (ok, msg)。"""
    value = str(value)
    if not value:
        return False, "空值，未写入"
    try:
        p = subprocess.run(["setx", name, value], capture_output=True,
                           timeout=20, shell=False)
        raw = (p.stdout or p.stderr or b"").strip()
        out = raw.decode("mbcs", errors="replace") if isinstance(raw, bytes) else str(raw).strip()
        return (p.returncode == 0), (out or "退出码 {}".format(p.returncode))
    except FileNotFoundError:
        return False, "未找到 setx（非 Windows 环境）"
    except Exception as exc:
        return False, str(exc)[:200]


def apply_codex(model_id, key, base=None, config_path=None, env_setter=None):
    """一键切换 Codex：写 config.toml（model / provider / base_url）+ 设置 XINWANG_API_KEY 用户环境变量。

    只改必要字段，保留 MCP、plugins、[windows] 等所有无关内容；写前带时间戳备份。
    返回 dict：ok / config / backup / changed(list) / env(dict) / error。
    env_setter 可注入以便测试时不真正改系统环境变量。
    """
    cfg = config_path or codex_config_path()
    result = {"ok": False, "config": cfg, "backup": None,
              "changed": [], "env": None, "error": None}
    urls = endpoints(base)
    try:
        with open(cfg, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []
    except Exception as exc:
        result["error"] = "读取 config.toml 失败：{}".format(exc)
        return result

    changed = []
    for k, v, sec in (
        ("model", str(model_id or "").strip(), None),
        ("model_provider", "xinwang", None),
        ("base_url", urls["openai"], "model_providers.xinwang"),
        ("wire_api", "responses", "model_providers.xinwang"),
        ("env_key", ENV_KEY_NAME, "model_providers.xinwang"),
        ("requires_openai_auth", "false", "model_providers.xinwang"),
    ):
        if v and _upsert_toml(lines, k, v, sec):
            changed.append("{}{} = {}".format("" if sec is None else sec + ".", k, v))

    # 备份原文件（存在才备）
    if os.path.exists(cfg):
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = "{}.bak.{}".format(cfg, stamp)
        try:
            shutil.copy2(cfg, backup)
            result["backup"] = backup
        except Exception as exc:
            result["error"] = "备份失败：{}".format(exc)
            return result

    # 原子写回
    tmp = cfg + ".switch.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, cfg)
    except Exception as exc:
        result["error"] = "写入 config.toml 失败：{}".format(exc)
        return result
    result["changed"] = changed

    # 写用户环境变量
    setter = env_setter or set_user_env
    ok, msg = setter(ENV_KEY_NAME, key)
    result["env"] = {"name": ENV_KEY_NAME, "ok": bool(ok), "msg": str(msg)[:200]}
    result["ok"] = bool(ok)
    return result
