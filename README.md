# Model Route Console

模型路由控制台：一个本地 GUI，用来查看渠道状态、测试模型可用性、切换模型 API 源，并推送到 WorkBuddy 配置。附带比价与能力榜单分析。

> **针对的开源框架**：[Sub2API](https://github.com/Wei-Shaw/sub2api) —— 一站式开源中转服务，把 Claude / OpenAI / Gemini / Grok 订阅统一接入为 OpenAI 兼容 API。本工具通过它的 `/api/v1/model-plaza`、`/api/v1/keys`、`/api/v1/usage` 等接口读分组与费率，做路由切换、实测与比价。

> 本项目是通用工具框架，不含任何真实账号、API key 或站点地址。仓库里只有 `*.example.json` 示例配置。

## 功能

- **渠道状态**：检测各渠道分组健康度
- **模型与切换**：列出已接入模型，选目标档位 → 暂存 → 确认推送；目标档位/当前档位均显示「用户自定名字 ｜ 站点真实分组 ×倍率」；支持整组切换、撤销；写回 `models.json` 时仅 `gpt-6.3-astra` 置顶，其余按家族 → 等级（同等级最强在前）排序
- **实测**：批量真实请求测试；也支持粘贴任意 API 地址 + key + 模型单独测试
- **比价**：每千 token 单价、目标档差价、实际计费单价（基于使用记录）
- **模型推荐**：按能力榜（BenchLM 实时榜、AA 智能指数、ECI、Ramp SWE-bench、WebDev/Design 美学榜等）推荐性能/性价比/综合三档，数据源可在「数据源设置」页勾选启用、调优先级；新模型未上榜时沿用上一代分数并按代差加成（默认每代 +5%，可在该页 0~30% 调整）
- **能力价格图**：横轴价格、纵轴所选榜内位次，各平台帕累托前沿
- **日志**：分级日志（INFO/OK/WARN/ERROR/TEST/PUSH），按日轮转，支持筛选/搜索/导出
- **大模型指纹检验**（界面「指纹检验」页 + 独立模块）：封装开源 [relaycheck](https://github.com/YanYunCY/relaycheck) 与 [Dubias](https://github.com/Ikaleio/dubias)（均 MIT），按模型自动选型；6.2/6.3/Claude 走 Dubias 官方 CLI，默认 3 题一轮 + 分词器探针 + `effort=low`（约 ¥0.05/次），界面选源即可检验，`--tier` 自动从本地私有配置读 key；6.1 系走 relaycheck 统计探针，并支持离线报告对比

## 依赖与环境

- **Python 3.10+**：GUI 用标准库 Tkinter，核心只需 `requests`
  ```bash
  pip install -r requirements.txt
  ```
- **Node.js >= 20**（仅「指纹检验」页需要）：上游两套开源 CLI 由 `npx` 首次自动拉取，无需全局安装：
  - Dubias：`npx -y lmfpd@latest`（6.2 / 6.3 / Claude）
  - relaycheck：`npx -y relaycheck`（6.1 系）
  - `fingerprint_check.py` 会自动探测系统 Node、WorkBuddy 自带 Node、scoop / fnm 的绝对路径，并注入子进程 PATH，因此从无控制台启动器（pythonw）运行也能找到 `npx`。
- **可选 Python SDK**：`pip install lmfpd` 后可使用 `fingerprint_check.py --sdk` 与 `bank` 子命令；默认界面与终端命令不需要安装它。

## 快速开始

```bash
pip install -r requirements.txt
python channel_controller.py
```

或用 `run_controller.bat` / `启动控制器.vbs` 无控制台启动（会优先使用本机 Anaconda，找不到时回退到 PATH 中的 `pythonw.exe`）。

首次运行需要配置：

- `accounts.example.json` → `accounts.json`：站点地址与账号
- `route_config.example.json` → `route_config.json`：模型档位、倍率、密钥
- 以上文件建议放在 `private/`（脚本优先读取，已 gitignore）

## 文件说明

| 文件 | 用途 |
|---|---|
| `channel_controller.py` | GUI 控制器主程序（10 个标签页，含「指纹检验」） |
| `channel_check.py` | 渠道检测模块 |
| `route_router.py` | 路由写入模块（备份 + 原子写） |
| `model_price.py` | 模型广场价格抓取 |
| `model_recommend.py` | 能力榜推荐与评分（含新代估算加成） |
| `benchlm.py` | BenchLM 实时榜抓取与缓存 |
| `usage_cost.py` | 实际计费单价统计 |
| `model_cost_check.py` | 单价核对 |
| `verify_route_usage.py` | 路由校验 |
| `fingerprint_check.py` | 大模型指纹检验 / 对比（relaycheck + Dubias 双引擎） |
| `paths.py` | 配置路径解析（private/ 优先） |

## 隐私

- 真实 API key、账号密码、使用记录、日志全部在 `private/`（本地，不上传）
- `models.json`（WorkBuddy 模型配置）从用户目录 `~/.workbuddy/` 读取，不进仓库
- 公开仓库只有示例代码和占位配置

## License

仅供个人学习与工具实践使用。
