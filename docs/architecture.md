# 架构设计与数据流

本文档描述「数据统计」插件(`astrbot_plugin_data_stats`)的架构、模块职责与端到端数据流。面向维护者与 AI 代理。

## 1. 总览

插件完成三类任务:

1. **统计聚合**:从 AstrBot 主库 `provider_stats`(或本地兜底库)读取 Token 用量,按时间窗口 / 模型 / 时段聚合,并逐条估算费用。
2. **双通道输出**:
   - 聊天指令 → matplotlib 渲染 PNG 彩色表格图片
   - 网页仪表盘 → 通过 `register_web_api` 暴露 JSON API,前端原生 JS 渲染
3. **辅助能力**:`on_agent_done` 事件捕获兜底、DeepSeek 官方余额查询。

## 2. 模块职责

| 模块 | 依赖 | 职责 | 是否依赖 astrbot |
| --- | --- | --- | --- |
| `core/stats.py` | 标准库 + zoneinfo | 窗口定义、SQL 查询、按条聚合、计费引擎、API 序列化 | 否 |
| `core/render.py` | matplotlib(延迟 import) | PNG 渲染:汇总卡片 / 模型表格 / 时段堆叠图 | 否 |
| `core/database.py` | 标准库 sqlite3 | 本地兜底库 `model_call_details` 的建表/写入/清理 | 否 |
| `models/config.py` | 标准库 | 配置模型 + 容错解析 | 否 |
| `core/api.py` | quart, astrbot.api | 网页 API 路由(`register_web_api`)、费用系数应用 | 是 |
| `core/balance.py` | 标准库 urllib | DeepSeek `/user/balance` 余额查询 | 是(仅 logger) |
| `main.py` | astrbot | 插件入口:指令、事件捕获、生命周期、查询调度 | 是 |
| `pages/stats/index.html` | AstrBot bridge-sdk | 前端页面(原生 JS,零外部依赖) | 运行时 |

分层原则:**`core/stats.py`、`core/render.py`、`core/database.py`、`models/config.py` 不 import astrbot**,因此 `tests/test_render.py` 无需 AstrBot 环境即可做纯逻辑回归。

## 3. 核心数据结构

`core/stats.py` 定义的数据类:

```python
@dataclass
class ModelStat:      # 单个模型聚合
    model_name: str
    provider_name: str
    call_count: int
    input_cached: int   # 命中缓存 token
    input_other: int    # 未命中输入 token
    output: int         # 输出 token
    cost_cny: Optional[float]   # 逐条精确费用合计(CNY)
    cost_usd: Optional[float]   # 同上(USD)

@dataclass
class BucketStat:      # 时段桶(小时/天)
    label: str
    input_cached: int
    input_other: int
    output: int

@dataclass
class StatsReport:     # 一次查询结果
    window_key: str
    window_label: str
    start_label: str
    end_label: str
    source: str          # provider_stats | local_capture
    granularity: str     # hour | day
    models: list[ModelStat]
    buckets: list[BucketStat]
```

## 4. 时间窗口

`WINDOWS` 字典 + `rolling_window()`:

| key | 语义 | 桶粒度 |
| --- | --- | --- |
| `today` | 北京时间 0 点 → 现在(特判,非滚动) | hour |
| `12h` | 现在往前 12 小时 | hour |
| `1d` | 现在往前 1 天 | hour |
| `1w` | 现在往前 7 天 | day |
| `2w` | 现在往前 14 天 | day |
| `1m` | 现在往前 30 天 | day |

`parse_window_arg()` 将中文/别名(今天、12小时、24小时、1周、7天、2周、14天、1月、30天 及 12h/1d/1w/2w/1m 等)归一化为 key。

`build_bucket_labels()` 生成完整时段标签序列(含无数据时段),起点向下取整、终点向上取整,保证窗口内每条数据都能归入某个桶、无丢失。

## 5. 查询与聚合流程

`query_provider_stats(db_path, window_key)`:

1. `PRAGMA table_info(provider_stats)` 校验必要列存在(否则抛异常,由调用方回退本地兜底)。
2. `_probe_provider_stats_meta()` 探测 `created_at` 的时区(utc/local,通过 `end_time` epoch 比对)与分隔符(空格/T)。
3. SQL 用 `replace(COALESCE(created_at,''),'T',' ')` 归一化时间列 + 参数化窗口边界过滤 `status='completed'`。
4. **逐条**读取 `(model, provider, created_at, cached, other, output)`,Python 侧:
   - 按 `(model, provider)` 分组累计 token 与调用次数
   - 每条调用 `estimate_cost(..., at=created_at)` 精确计费并累计到该模型的 `cost_cny`/`cost_usd`
5. `aggregate_rows()` 把同一批行按时段桶聚合(供趋势图)。
6. 产出 `StatsReport`,模型按 `total` 降序。

`query_local_stats()` 逻辑相同,只是从本地库 `model_call_details` 读取、时间边界用 ISO 字符串。

## 6. 数据源选择(回退策略)

`main.py::_query_report(window_key)`:

1. 尝试 `query_provider_stats`(主库)。`_resolve_main_db_path()` 解析主库路径并缓存:
   - 优先从 `self.context.astrbot_config.get("database", {}).get("url")` 取(注意:不是 `get_plat_config()`,那是错误用法)
   - 兜底候选:`<data_dir>/data_v4.db`、`<data_dir>/data.db` 等
   - 任一含 `provider_stats` 表即命中;失败后 `_main_db_probed` 复位,允许下次重探
2. 主库不可用(无路径/缺列/异常)→ 回退 `query_local_stats`。

## 7. 输出通道

### 7.1 聊天指令(图片)

`main.py::data_stats` → `_query_report` → `render_report()`(经 `_render_lock` 串行 + 线程池执行,matplotlib 非线程安全)→ `event.image_result(png)`。

无 matplotlib 或渲染失败 → `_render_fallback_text()` 输出纯文本表格兜底。

### 7.2 网页仪表盘(JSON)

- `core/api.py::ApiHandler.register_apis()` 注册 3 个路由:
  - `GET /astrbot_plugin_data_stats/page/stats?window=…` → `report_to_api(report)` 序列化 + 费用系数
  - `GET /astrbot_plugin_data_stats/page/recent?limit=…` → `query_recent_sessions`(最近 100 条对话消耗,按时间倒序)
  - `GET /astrbot_plugin_data_stats/page/balance` → `fetch_deepseek_balance`(需 `deepseek_api_key`)
- 前端 `pages/stats/index.html` 通过 `/api/plugin/page/bridge-sdk.js` 的 `bridge.apiGet(path, params)` 调用;路径相对插件页面前缀。

### 7.3 费用系数 `cost_adjust`

`ApiHandler._apply_cost_adjust(payload)` 按配置 `cost_adjust`(默认 1.0)统一缩放费用,返回的 JSON 附带 `cost_adjust` 字段供前端徽章显示。仅当用户发现账单与估算有稳定比例差时手动校准,非必须。

## 8. 事件捕获(兜底数据源)

`main.py::capture_bot_response`(`@filter.on_agent_done()`):

- 仅当 `enable_event_capture` 且 `response.role == 'assistant'`
- 平台过滤:`event_capture_platforms` 列表内的平台才捕获
- `_extract_token_usage()`:从 `LLMResponse.token_usage` / `raw_completion.usage` 提取 `(cached, other, output)`,兼容 OpenAI(`prompt_tokens_details.cached_tokens`)、Anthropic(`cache_read_input_tokens`)、Gemini(`usageMetadata.cachedContentTokenCount`)格式
- `_extract_model_info()`:从 response/run_context 递归提取模型与提供商名,末位兜底通过 `umo` 反查主库
- 写入线程池异步执行(不阻塞事件循环),SQLite `busy_timeout` 兜底并发

### 8.1 provider 级直接调用捕获(补充数据流,可选)

`capture_provider_calls`(默认关闭)打开后,`main.py` 在 provider 的 `text_chat` 上挂只读观察器,把**不进 `provider_stats`** 的调用补进本地库 `llm_calls`:

- 覆盖上下文压缩、图片/语音描述、webchat 会话标题、知识库修复、插件直接调用等场景
- 行内 `channel` 标记来源,统计时以「补充·xxx」出现在模型明细里
- `channel == "agent"` 的行(agent 主循环)不计入补充,避免与主库重复计数
- 关闭后行为与旧版一致;不需要额外数据源时保持关闭可少一层开销

## 9. 部署与生命周期

- `initialize()`:注册网页 API + 清理本地兜底库过期数据(`retention_days`)
- `terminate()`:关闭线程池(`shutdown(wait=False, cancel_futures=True)`)、关闭本地库
- 配置更新:AstrBot 保存插件配置后自动热重载插件(`config_service.py`)
