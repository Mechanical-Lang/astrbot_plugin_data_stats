# 计费引擎说明

本文档记录费用估算的实现细节、价格口径,以及经过真实账单验证的结论。**改动计费逻辑前必读**。

## 1. 结论(经 DeepSeek 官方账单 CSV 验证)

- **精确计费,无取整、无满减**:官方账单每笔费用精确到 0.0000001 元级(如 `¥0.7294015`)。
- **逐 token × 分时单价**:
  - DeepSeek 空闲时段:命中 ¥0.05/M、未命中 ¥1.5/M、输出 ¥4.5/M(flash / vision-exp)
  - DeepSeek 高峰时段(工作日北京时间 9:00-12:00、14:00-18:00):命中 ¥0.10/M、未命中 ¥3/M、输出 ¥9/M(即空闲价 × 2)
  - deepseek-v4-pro:空闲命中 ¥0.15 / 未命中 ¥4.5 / 输出 ¥13.5;高峰 ¥0.30 / ¥9 / ¥27
- **历史教训**:曾假设"平台每笔向上取整到分"(`_round_deepseek_fee`),被账单数据推翻后已删除。**不要恢复任何取整逻辑**。

## 2. 价格表 `_PRICING`

位置:`core/stats.py`。元组结构:

```python
(pattern: str, currency: str, input_price: float, output_price: float, cache_hit_price: float)
# pattern: 模型名小写包含匹配,长名在前优先(避免 gpt-4o 误配 gpt-4o-mini)
# currency: "cny"(国内模型) | "usd"(国外模型)
# 价格为 每百万 tokens 单价
```

要点:

1. **长名在前**。匹配按列表顺序,首个 `pattern in model_name.lower()` 命中即用。因此 `gpt-5.6-luna` 必须先于 `gpt-5`、`deepseek-v4-flash` 先于 `deepseek`。
2. **国内模型 CNY、国外模型 USD**。DeepSeek / Qwen / Kimi / GLM / 豆包 / 混元 / 文心 / 百川 用 CNY;OpenAI / Anthropic / Gemini 用 USD。
3. 更新于 2026-08 官方价,含 GPT-5.6 系列、Claude Opus/Sonnet 5、Gemini 3.6/3.7、DeepSeek v4。

## 3. 单价计算 `estimate_cost`

```python
def estimate_cost(model_name, input_cached, input_other, output, at=None) -> (cny, usd) | None
```

- 未命中模型 → `None`(前端显示 `—`,不计入汇总)。
- 命中模型 → 计算 `cost = (cached×cache_price + other×input_price + output×output_price) / 1_000_000`。
- `at` 传入调用时刻时,DeepSeek 模型按 `_is_peak_hour(at)` 应用 `peak_factor`(高峰 1.0、空闲 0.5);其他模型 `peak_factor` 恒为 1.0。
- 返回 `(cny, usd)`:`cny` 模型 `usd = cny / USD_RATE`;`usd` 模型 `cny = usd × USD_RATE`。`USD_RATE = 6.8`(估算汇率,仅用于展示换算,不影响本币种精确值)。

## 4. 高峰/空闲判断 `_is_peak_hour`

```python
# 北京时间 周一至周五 9:00-12:00、14:00-18:00 为高峰,其余(含周末)为空闲
```

边界:`9:00 ≤ t < 12:00` 或 `14:00 ≤ t < 18:00`(闭开区间);周末整天空闲。

## 5. 聚合口径(费用)

**逐条计算后聚合**,不是对聚合后的 token 统一估算:

```python
for (model, created_at, cached, other, output) in rows:
    cost = estimate_cost(model, cached, other, output, at=_normalize_dt(created_at))
    st.cost_cny += cost[0]   # 每条按自身时刻选高峰/空闲价
```

这保证同一模型在高峰与空闲时段的调用各自按对应单价计费,汇总费用 = Σ(每条精确费用)。

## 6. 汇率 `USD_RATE`

`USD_RATE = 6.8`,仅用于 CNY ↔ USD 展示换算。国内模型以 CNY 计价(精确),USD 显示值 = CNY / 6.8;国外模型以 USD 计价,CNY 显示值 = USD × 6.8。

## 7. 与平台账单核对方法(重要)

插件统计范围 = **AstrBot 主库 `provider_stats` 中的量**。若 DeepSeek 平台账单金额远大于插件估算,大概率是**同一 API key 被多个应用共用**(真实案例:账单 ¥5.54,其中 AstrBot 仅 ¥0.79,86% 来自其他应用)。

核对步骤:

1. 导出 DeepSeek 平台账单(平台「用量明细」导出 CSV:`amount` 与 `cost` 两个文件)。
2. `amount` 表按小时聚合 `input_cache_hit_tokens` / `input_cache_miss_tokens` / `output_tokens` / `request_count`。
3. 与 `provider_stats` 按小时聚合的 token 对比(注意:一次 AstrBot 会话可能对应多次 API 请求,`request_count` 不直接可比,token 可比)。
4. 逐小时差异 = 非 AstrBot 消费;AstrBot 部分费用 = Σ(token × 对应时段单价)。

## 8. 校准手段 `cost_adjust`

若账单与估算仍有稳定比例差(而非共用 key 导致),可在插件配置填 `cost_adjust` 系数(如 `1.25`),网页 API 层统一缩放费用显示。默认 `1.0` 即不缩放。

## 9. 相关测试

`tests/test_render.py` 覆盖:

- 窗口别名解析(`今天/12小时/1天/1周/2周/1月`)
- 高峰/空闲边界(`_is_peak_hour` 8 个断言:工作日/周末、9/12/13/14/18/20 点)
- 动态计价(高峰 ¥3 vs 空闲 ¥1.5,恰为 2 倍)
- 逐条聚合守恒(聚合费用 = Σ 每条 `estimate_cost`)
- 最新模型单价(GPT-5.6 / Claude Opus 5 / Gemini 3.6 / DeepSeek v4 等)
- 长名优先匹配
