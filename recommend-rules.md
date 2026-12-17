# 模型推荐打分规则（2026-11-27 定版）

用户口径：**比的是能力，不是偏好**；但**用哪些榜由用户在界面设置**，不写死在代码里。

## 数据源设置（2026-11-28 定版）

- 控制器第 7 页「**数据源设置**」：8 个榜全部可勾选启用/禁用、上下移调优先级，双击行也能切换。
- 配置存 `data_sources.json`：`sources[].enabled` 控制是否参与推荐/出图，**列表顺序 = 优先级**（越上越优先）。
- 改动后点「💾 保存并刷新」，推荐页 + 图表下拉立即生效；全关会被拦（至少启用 1 个）。
- **通用 LMArena 盲测偏好分默认关闭**，但作为可选项保留——用户按需自行开启。
- 任务绑定偏好榜（WebDev / Design / Image→HTML）默认开启，测"能不能生成好看前端/还原设计"。

## 能力分优先级（默认，可在设置页调整）

1. **权威综合榜**：AA 智能指数 v5（9评测、60%私有题防污染）
2. **客观 benchmark**：ECI / Ramp SWE-Bench v2——有来源、有日期、客观任务完成分
3. **任务绑定偏好榜**：WebDev Arena / Design Arena / Image→HTML Arena
4. **agent 任务成功率**：`ability_table.json` 的 `agent_score`
5. **通用 LMArena 盲测偏好**（默认关，用户开启才参与）

**某模型在当前榜无分时，去找别的有分的榜，不许退回通用 Arena 偏好分顶替。**
（2026-11-27 实例：objective_scores.json 对 gpt-6.x/DS-v4.1 全无分，用户要求"去找有分的榜单"，
于是找到 AA 智能指数 v5 + ECI + Ramp + 三个美学榜。）

## 七个能力榜（2026-11-27 23:15 扩充，数据 ability_objective.json）

| 榜 key | 名称 | 量纲 | 来源 / 日期 | 覆盖 |
|---|---|---|---|---|
| aa_intelligence_v5 | **Artificial Analysis 智能指数 v5** | 9评测综合 0-65 | Artificial Analysis 官方 2026-10-27 / 11-27，9 项评测四大类各 25%、60% 私有题防污染；via aiverso.net | 28 |
| eci | Epoch AI 能力指数 | 难度分 150-170 ±2-3 | Epoch AI CC BY 4.0，2026-11-09 | 17 |
| ramp_swe_v2 | Ramp SWE-Bench v2 | 代码 pass@1 0-1 ±4点 | llm-stats.com，2026-11-27 | 16 |
| webdev_arena | WebDev Arena | 前端美学 Elo 1600-1933 | arena.ai，2026-11-23，101087 票 | 18 |
| design_arena | Design Arena websites | 网页设计 Elo 1240-1430 | llmbenchmark.ai 转 Design Arena，2026-11-27，133 模型 | 56 |
| image2html_arena | Image→HTML Arena | 视觉还原 Elo 1200-1293 | designarena.ai，2026-11-26 | 15 |
| agent | agent 任务成功率 | % -10~27 | arena.ai via 17nas，60/104 模型 | 60 |

美学三榜（WebDev / Design / Image→HTML）都是**双盲人类偏好 Elo**，衡量"生成界面好不好看/能不能还原设计"，不是客观任务完成率——但相对同类模型的可比性成立，且与主观审美直接相关，故纳入。

**权威榜优先级**：AA 智能指数 v5（最权威综合，防污染）> ECI > Ramp SWE-Bench > 美学三榜 > agent。
**不收的榜及原因**：
- SWE-bench Verified：2026-09-01 已因饱和退役，各站数字打架（96%/83.5%/97%），且 GPT-6.x 全无分——数据不可靠。
- 单点榜（AIME/GPQA/HLE 等）：只对少数模型有分、且多为厂商自报，不单独入库；其内容已被 AA v5 / ECI 综合收录。
- Noometry 索引 131 个 benchmark / 10 类（2026-11-22），作为榜单发现入口参考，不直接入库。

## 数据源（全部公开可查）

| 数据 | 文件 | 来源与规模 |
|---|---|---|
| **BenchLM 实时综合榜（默认置顶）** | `benchlm_scores.json` | benchlm.ai 日更客观综合 0-100，CC BY-NC 4.0 非商用；24h 缓存，抓取失败保留旧数据 |
| **能力分（全部在 ability_objective.json）** | AA 智能指数 v5（28 模型，9评测4象限防污染）；ECI（17 模型，综合难度分）；Ramp SWE-Bench v2（16 模型，代码 pass@1）；WebDev/Design/Image→HTML（任务绑定偏好 Elo） |
| agent 能力分 | `ability_table.json` | 17nas 开放 API，agent_score = arena.ai 智能体榜任务成功率%，60/104 有分 |
| 旧客观分（覆盖低） | `objective_scores.json` | AIMap，MMLU-Pro/SWE-bench，新模型基本无分，仅作历史交叉验证 |
| ~~通用 LMArena 偏好分~~ | ~~arena_scores.json / ability_table.json 的 arena_score~~ | **用户明确不要，已剔除，不读入不展示** |
| 官方单价 | `_plaza_full.json` | 两站 `GET /api/v1/model-plaza` 的 `pricing.input_price/output_price` |
| 你的倍率 | `route_config.json` | 你配置的 `platforms[].rate`，匹配 models.json 当前 apiKey |

### 新模型未上榜时的代际估算（2026-12-17）

- 权威榜查不到、且同系列上一代有分时：**沿用上一代分数 × (1 + 每代加成% × 代差)**，默认每代 +5%，最多计 5 代；配置在 `data_sources.json` 的 `new_generation_bonus_pct`，也可在「数据源设置」页 0~30% 调整。
- 例：上一代 BenchLM 91.4 → 下一代估算 95.97（+5%）；跨两代 100.54（+10%）。界面统一标注 `+X%估算`，不写回榜单文件；榜单收录后自动改用真实分。
- 找不到任何上一代分数就**不编分、不参与推荐**；同分同价时版本号更大者优先。

## 三类推荐（均用客观能力分，分榜隔离）

- **分榜隔离（硬规则）**：ECI(150-170) / Ramp(0-1) / agent(-10~27) 量纲完全不同，
  **禁止跨榜混排或混选**。每个榜内部独立算 0-100 百分位（`relative`）。
  同一平台若有多个榜覆盖，推荐只用最高优先级榜（ECI > Ramp > agent）；
  低优先级榜的点保留在图上供悬停，但不参与该平台推荐。
- **性能优先** = 主榜内能力百分位最高
- **性价比** = 主榜内 `ability / 实际价` 最高（直接比值，不用位次筛选——
  榜内只有2-3个模型时位次是0/50/100，≥70筛不到会错选最便宜的弱模型）
- **综合** = 0.6 × 主榜内能力百分位 + 0.4 × 便宜度（价格 log 尺度）
- **能力价格图纵轴** = **本榜内位次%**（不是跨榜混排位次）；按形状分层：
  圆=ECI、方=Ramp、三角=agent；帕累托前沿线按 (平台,榜) 分别画，不跨榜连线
- Arena 分只在 tooltip / 展示行出现，不进任何打分公式

## 价格口径

```
官方价 = (input_price + output_price) / 2 × 1000      # 美元 / 1K token
你的价 = 官方价 × 你 models.json 当前 apiKey 对应的分组倍率
```

## 展示

- 推荐页每行显示**主榜能力分**（AA/ECI/Ramp/WebDev/Design/I2H/agent）、本榜内位次%、你的价；**不再显示通用 Arena 偏好分**
- 能力价格图纵轴 = 所选榜内百分位；悬停 tooltip 显示该榜能力分 + 旧客观分 + 来源，无 Arena
- 无任何能力分的模型不参与推荐/画图，不编分

## 刷新

```bash
python model_recommend.py --refresh          # 重抓两站模型广场价格
python model_recommend.py --show             # 显示推荐
# 能力榜：ability_objective.json（AA/ECI/Ramp/三个美学榜，2026-11-27 核对落盘，注明来源日期）
# 已删除 --refresh-arena：通用 LMArena 偏好榜不再使用
```

## 已知限制

- ECI 是难度分不是百分制（±2-3 不确定度），Ramp 95% 区间 ±4 点，AA v5 是 0-65 综合分；量纲不同，按榜分别算，不混排
- Ramp SWE-Bench v2 每题各模型用自家 harness（非统一），llm-stats 标 Unverified/Listed only，仅作参考
- WebDev/Design/Image→HTML 是**任务绑定的双盲偏好 Elo**（不是客观跑分），仅在与前端/设计任务相关时使用
- 老 AIMap 客观分（SWE-bench Verified）标 contested/high contamination risk
- 覆盖：AA 28、ECI 17、Ramp 16、WebDev 18、Design 56、I2H 15、agent 60；无分就不算，不用通用偏好分顶替
