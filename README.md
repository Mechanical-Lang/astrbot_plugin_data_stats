# 数据统计

一款面向 AstrBot 的模型 Token 消耗统计插件。发送「数据统计」即可获得一张彩色明细表格图片:

- **时间窗口切换**:12小时 / 1天 / 1周 / 2周 / 1月
- **全部模型总消耗**与**单个模型消耗量**一目了然
- 单个模型的 **命中缓存(绿)**、**未命中输入(橙)**、**输出(紫)**、**总消耗(蓝)** 分色显示
- 展示窗口内 **每个时段(小时/天)消耗了多少 Token**(堆叠图 + 峰值标注)
- 每次查询返回一张明细表格图片

![预览](preview.png?v=1.1.2-20261129)

> 上图由**当前版本代码**直接读本机 AstrBot 主库（`chat_request_stats` 台账 + `provider_stats` 历史，过去 1 天，含补充捕获行）渲染；模型名与用量随时间变化，重跑 `python tests/test_render.py` 可复现版式。

## 安装

1. 克隆或下载本仓库,把整个目录放到 AstrBot 的 `data/plugins/astrbot_plugin_data_stats`（目录名必须与 `metadata.yaml` 的 `name` 一致）:
   ```
   cd <AstrBot>/data/plugins
   git clone https://github.com/Mechanical-Lang/astrbot_plugin_data_stats astrbot_plugin_data_stats
   ```
2. 安装依赖（建议用 AstrBot 的 venv）:`pip install -r requirements.txt`（仅 `matplotlib`，用于渲染图片）。
3. 在 AstrBot 管理面板重载插件或重启 AstrBot；日志出现 `astrbot_plugin_data_stats` 且面板「加载失败插件」为空即可。
4. 在插件配置页按需填 `font_path`（中文变方块时）与 `deepseek_api_key`（想看官方余额时，可选）。

> 首次使用建议先发送「数据统计 模式」查看数据源与字体状态。

## 网页仪表盘

在 AstrBot 插件管理页打开「数据统计」插件详情,点击「打开页面」即可进入网页仪表盘(与聊天指令同一数据源):

- **时间窗口切换**:今天 / 12小时 / 1天 / 1周 / 2周 / 1月(「今天」从北京时间 0 点统计到当前时刻)
- **汇总卡片**:全部模型总消耗、命中缓存、未命中输入、输出、调用次数、预估费用
- **Token 构成圆环**:命中缓存 / 未命中输入 / 输出 占比(铺满区块)
- **最近对话消耗**:每页 10 条、可翻页累计 100 条,含命中率列与预估费用列,支持 USD / CNY 切换
- **时段堆叠图**:每个时段的消耗构成、命中率与峰值标注,悬停柱子高亮并显示明细
- **模型明细表格**:分色显示命中缓存(绿)/ 未命中输入(橙)/ 输出(紫)/ 总消耗(蓝),支持点击表头排序
- **DeepSeek 实时余额**:配置 `deepseek_api_key` 后顶部显示官方 `/user/balance` 余额,用于核对费用

## 费用估算说明

- 价格表内置 60+ 模型官方价(2026-08 更新):国内模型(DeepSeek / 通义 / Kimi / GLM / 豆包 / 混元 / 文心等)按 **CNY** 计价,国外模型(OpenAI / Anthropic / Gemini)按 **USD** 计价
- DeepSeek 按**每条调用时刻**区分高峰/空闲价:高峰(工作日北京时间 9-12、14-18)为表价 1 倍,空闲为 0.5 倍(官方账单导出数据已证实:逐 token × 分时单价,精确计费,无取整无满减)
- 模型明细与汇总卡片均为**逐条精确计价后聚合**,而非统一按单一价格估算
- 费用为估算值,实际以各平台账单为准;可在配置 `deepseek_api_key` 后对照官方余额

## 使用

| 指令 | 说明 |
| --- | --- |
| `数据统计` | 查看默认窗口(默认 1 天)的统计 |
| `数据统计 今天` | 从北京时间 0 点到现在(当日累计) |
| `数据统计 12小时` | 过去 12 小时 |
| `数据统计 1天` | 过去 1 天(等价 `24小时`) |
| `数据统计 1周` | 过去 1 周(等价 `7天`) |
| `数据统计 2周` | 过去 2 周(等价 `14天`) |
| `数据统计 1月` | 过去 1 月(等价 `30天`) |
| `数据统计模式` | 查看数据源 / 事件捕获 / 字体状态(管理员) |

时间窗口均为**滚动窗口**(从现在往前推),支持别名 `12h / 24h / 1d / 1w / 2w / 1m`。

> 提示:「数据统计」对普通成员可见;如模型消耗数据视为运营敏感信息,请注意群内可见性(「数据统计模式」仅管理员可用)。指令默认带 5 秒冷却（同一会话同一人），冷却期内重复发送只回提示、不重复出图，可在配置 `cooldown_seconds` 调整（0=关闭）。

## 返回内容

每次查询返回一张图片,包含:

1. **汇总卡片**:全部模型总消耗、命中缓存、未命中输入、输出、调用次数
2. **模型明细表格**:每个模型的调用次数、命中缓存、未命中输入、输出、总消耗、占比
   - 命中缓存 = 输入中被缓存命中的 Token(绿)
   - 未命中输入 = 输入中未命中缓存的 Token(橙)
   - 输出 = 模型输出 Token(紫)
   - 总消耗 = 命中缓存 + 未命中输入 + 输出(蓝)
3. **时段堆叠图**:窗口内每小时(12小时/1天)或每天(1周/2周/1月)的消耗构成与峰值

## 数据源

| 数据源 | 说明 |
| --- | --- |
| 主库 `chat_request_stats`（4.30 台账，默认优先） | AstrBot **4.30.0** 起，原生对话与插件直调统一写入该表，包含 `token_input_cached` / `token_input_other` / `token_output` 缓存拆分，统计最准确 |
| 主库 `provider_stats`（4.30 前历史） | 4.30 之前由核心写入的调用记录；与台账按时间窗口拼接读取，两表时间段不重叠，不会重复计数 |
| 本地事件捕获(兜底) | 主库不可用时，插件通过 `on_agent_done` 事件实时捕获每次模型调用写入本地库；主库近 15 分钟内有新记录时不再重复写，避免双写 |

统计仅包含 `status='completed'` 的调用,失败/中断的调用不计入。页面顶部「数据源」标注会如实显示本次读到的表（`chat_request_stats+provider_stats` / `chat_request_stats` / `provider_stats` / 本地捕获）。

## 配置

| 配置项 | 说明 | 默认值 |
| --- | --- | --- |
| `default_window` | 默认统计窗口(`12h/1d/1w/2w/1m`) | `1d` |
| `enable_event_capture` | 是否启用事件捕获兜底 | `true` |
| `event_capture_platforms` | 事件捕获平台列表 | `["aiocqhttp", "webchat"]` |
| `retention_days` | 本地兜底数据保留天数 | `365` |
| `max_model_rows` | 明细表格最多显示模型数(0=不限制) | `30` |
| `font_path` | 图表中文字体路径,留空自动检测 | `""` |
| `deepseek_api_key` | DeepSeek API Key(可选,仪表盘显示官方余额) | `""` |
| `cost_adjust` | 费用修正系数,与官方账单核对后微调估算(<1 下调、>1 上调) | `1.0` |
| `capture_provider_calls` | 额外捕获主库未记录的 LLM 调用(上下文压缩、图片描述、webchat 标题、知识库修复、插件直接调用等),用量以「补充·渠道」计入;agent 主循环不计入以避免重复 | `false` |
| `cooldown_seconds` | 「数据统计」聊天指令冷却秒数,冷却期内只回提示不出图(0=关闭) | `5` |

**字体提示**:插件会自动检测微软雅黑 / Noto Sans CJK / 文泉驿等常见中文字体。若图片中文显示为方块,请在配置中填写 `font_path`(如 `C:/Windows/Fonts/msyh.ttc`)。

## 目录结构

```
astrbot_plugin_data_stats/          # 仓库根就是插件根，可直接 clone 安装
├── main.py              # 插件入口:指令、事件捕获、查询调度
├── core/
│   ├── stats.py         # 统计核心:窗口、聚合、provider_stats 查询、价格表
│   ├── render.py        # matplotlib 分色表格 / 堆叠图渲染
│   ├── database.py      # 本地事件捕获兜底库
│   ├── llm_capture.py   # on_agent_done 捕获与 usage 解析
│   ├── api.py           # 页面 API（/page/stats、/page/balance）
│   └── balance.py       # DeepSeek 余额查询
├── models/
│   └── config.py        # 配置模型
├── pages/stats/         # 网页仪表盘（AstrBot 自动扫描）
├── docs/                # architecture.md（怎么实现）、billing.md（计费口径）
├── tests/               # 离线测试（不依赖 AstrBot，可单独跑）
├── tools/scan_secrets.py  # 敏感串扫描（CI 用）
├── metadata.yaml        # 插件元数据
├── _conf_schema.json    # 配置页面 schema
├── requirements.txt     # 依赖(matplotlib)
├── logo.png             # 插件图标
└── preview.png          # 输出效果预览
```

## 开发与测试

```bash
python tests/test_capture.py   # 捕获 / 去重 / 兜底合并（31 项断言）
python tests/test_render.py    # 自造数据 → 统计 → 渲染，输出 tests/test_report*.png
python tools/scan_secrets.py . # 敏感串扫描（CI 用同一份规则）
```

`tests/check_live.py` 是线上只读核对脚本，需要环境变量 `ASTRBOT_HOME`（AstrBot 根目录）、可选 `ASTRBOT_WEBUI`（默认 `http://127.0.0.1:6185`）与 `DS_TOKEN`。

## AI 辅助说明

本项目的代码、文档与测试由 AI 起草，作者做需求定义、方案取舍、线上验证与最终验收；对外行为以实际运行结果为准。

## 许可

MIT License，版权人 `Mechanical_Lang`。采集与统计都在本地完成，不上传任何数据。

