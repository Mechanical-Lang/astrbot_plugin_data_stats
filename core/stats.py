"""
数据统计 · 统计核心(纯逻辑层,不依赖 astrbot)

职责:
- 时间窗口定义与参数解析(12小时 / 1天 / 1周 / 2周 / 1月)
- 从 AstrBot 主库 provider_stats 表聚合模型消耗(命中缓存 / 未命中 / 输出)
- 从本地事件捕获表聚合(provider_stats 不可用时的兜底)
- 按小时/天生成时段消耗明细
"""
from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

CST = ZoneInfo("Asia/Shanghai")

# AstrBot 4.30.0 起改用请求级台账 chat_request_stats 记账,
# provider_stats 只保留 4.30 之前的历史行(原生对话不再写入)。
CHAT_LEDGER_TABLE = "chat_request_stats"


def main_db_has_ledger(db_path: str) -> bool:
    """主库是否存在 4.30+ 的请求台账表(chat_request_stats)"""
    if not db_path or not os.path.exists(db_path):
        return False
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        try:
            return bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (CHAT_LEDGER_TABLE,),
                ).fetchone()
            )
        finally:
            conn.close()
    except sqlite3.Error:
        return False

# 窗口定义:key -> (时长, 标签, 桶粒度)
# today 为特殊窗口:从北京时间 0 点到现在,由 rolling_window 特判
WINDOWS: dict[str, tuple[Optional[timedelta], str, str]] = {
    "today": (timedelta(days=1), "今天", "hour"),
    "12h": (timedelta(hours=12), "过去 12 小时", "hour"),
    "1d": (timedelta(days=1), "过去 1 天", "hour"),
    "1w": (timedelta(days=7), "过去 1 周", "day"),
    "2w": (timedelta(days=14), "过去 2 周", "day"),
    "1m": (timedelta(days=30), "过去 1 月", "day"),
}

# 指令参数别名 -> 窗口 key
WINDOW_ALIASES: dict[str, str] = {
    "今天": "today", "今日": "today", "today": "today",
    "12小时": "12h", "12h": "12h", "12": "12h",
    "1天": "1d", "24小时": "1d", "1d": "1d", "24h": "1d", "日": "1d",
    "1周": "1w", "1w": "1w", "7天": "1w", "周": "1w",
    "2周": "2w", "2w": "2w", "14天": "2w",
    "1月": "1m", "1m": "1m", "30天": "1m", "月": "1m",
}


@dataclass
class ModelStat:
    """单个模型(provider+model)的消耗统计"""
    model_name: str
    provider_name: str = ""
    call_count: int = 0
    input_cached: int = 0    # 命中缓存(输入中被缓存命中的部分)
    input_other: int = 0     # 未命中缓存(输入中未命中的部分)
    output: int = 0          # 输出 token
    cost_cny: Optional[float] = None   # 按调用时刻逐条精确估算的费用合计
    cost_usd: Optional[float] = None

    @property
    def miss(self) -> int:
        """未命中合计 = 未命中输入 + 输出"""
        return self.input_other + self.output

    @property
    def total(self) -> int:
        return self.input_cached + self.input_other + self.output


@dataclass
class BucketStat:
    """一个时段桶的消耗"""
    label: str               # 如 "07-30" / "07-30 14:00"
    input_cached: int = 0
    input_other: int = 0
    output: int = 0

    @property
    def total(self) -> int:
        return self.input_cached + self.input_other + self.output


@dataclass
class StatsReport:
    """一次查询的完整统计结果"""
    window_key: str
    window_label: str
    start_label: str = ""
    end_label: str = ""
    source: str = "provider_stats"       # provider_stats | local_capture
    granularity: str = "hour"            # hour | day
    models: list[ModelStat] = field(default_factory=list)
    buckets: list[BucketStat] = field(default_factory=list)
    supplement: dict = field(default_factory=dict)   # 直接调用补充的口径说明(见 merge_supplement)

    @property
    def grand(self) -> ModelStat:
        g = ModelStat(model_name="全部模型")
        for m in self.models:
            g.call_count += m.call_count
            g.input_cached += m.input_cached
            g.input_other += m.input_other
            g.output += m.output
        return g


def parse_window_arg(arg: str) -> Optional[str]:
    """解析指令参数为窗口 key,无法识别返回 None"""
    text = (arg or "").strip().lower().replace(" ", "")
    return WINDOW_ALIASES.get(text)


def rolling_window(window_key: str, now: Optional[datetime] = None) -> tuple[datetime, datetime, str, str]:
    """返回 (start_cst, end_cst, window_label, granularity)

    today 窗口:从北京时间 0 点到现在;其余为滚动窗口(现在往前推)。
    """
    if window_key not in WINDOWS:
        window_key = "1d"
    if window_key == "today":
        now = now or datetime.now(CST)
        start = now.astimezone(CST).replace(hour=0, minute=0, second=0, microsecond=0)
        return start, now, "今天", "hour"
    delta, label, granularity = WINDOWS[window_key]
    now = now or datetime.now(CST)
    end = now
    start = end - delta
    return start, end, label, granularity


def _normalize_dt(value: Any) -> Optional[datetime]:
    """把各种时间表示归一化为带时区的 datetime;无法解析返回 None"""
    try:
        if isinstance(value, datetime):
            dt = value
        elif value is None:
            return None
        elif isinstance(value, (int, float)):
            dt = datetime.fromtimestamp(value, timezone.utc)
        else:
            text = str(value).strip().replace("Z", "+00:00")
            try:
                dt = datetime.fromisoformat(text)
            except Exception:
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                    try:
                        dt = datetime.strptime(text, fmt)
                        break
                    except Exception:
                        continue
                else:
                    return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _bucket_label(dt_cst: datetime, granularity: str) -> str:
    if granularity == "hour":
        return dt_cst.strftime("%m-%d %H:00")
    return dt_cst.strftime("%m-%d")


def build_bucket_labels(start: datetime, end: datetime, granularity: str, cst=...) -> list[str]:
    """生成窗口内完整的时段标签序列(含无数据时段)。

    桶按整点/整天对齐并完整覆盖窗口 [start, end):
    起点向下取整、终点向上取整(不含终点本身所在的空桶),
    保证窗口内每条数据都能归入某个桶,不丢失。
    """
    cst = cst if cst is not ... else CST
    step = timedelta(hours=1) if granularity == "hour" else timedelta(days=1)
    start_c = start.astimezone(cst)
    end_c = end.astimezone(cst)
    s = start_c.replace(minute=0, second=0, microsecond=0)
    e = end_c.replace(minute=0, second=0, microsecond=0)
    if e == end_c:
        e -= step  # end 恰在桶边界时,该桶内无窗口数据,不显示
    labels: list[str] = []
    cur = s
    while cur <= e:
        labels.append(_bucket_label(cur, granularity))
        cur += step
    return labels


def aggregate_rows(rows: Iterable[tuple], granularity: str, start: datetime, end: datetime) -> list[BucketStat]:
    """把 (created_at, input_cached, input_other, output) 行聚合成时段桶,缺失时段补零"""
    labels = build_bucket_labels(start, end, granularity)
    buckets = {lab: BucketStat(label=lab) for lab in labels}
    for created_at, cached, other, output in rows:
        dt = _normalize_dt(created_at)
        if dt is None:
            continue
        dt = dt.astimezone(CST)
        if not (start.astimezone(CST) <= dt < end.astimezone(CST)):
            continue
        lab = _bucket_label(dt, granularity)
        b = buckets.get(lab)
        if b is None:
            continue
        b.input_cached += int(cached or 0)
        b.input_other += int(other or 0)
        b.output += int(output or 0)
    return list(buckets.values())


def _server_tz():
    """服务器本地时区(用于解析 naive 本地时间的主库)"""
    try:
        return datetime.now().astimezone().tzinfo or CST
    except Exception:
        return CST


def _probe_provider_stats_meta(conn: sqlite3.Connection) -> tuple[str, str]:
    """探测主库 provider_stats.created_at 的时区模式(utc/local)与日期分隔符。

    依据:created_at 解析出的时刻与 end_time(epoch 秒)比对——
    相差约等于服务器本地时区偏移说明存的是本地时间,否则视为 UTC。
    无法判断时默认按 UTC 处理(AstrBot 核心默认写 UTC naive)。
    """
    tz_mode, sep = "utc", " "
    try:
        row = conn.execute(
            "SELECT created_at, end_time FROM provider_stats ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row or not row[0]:
            return tz_mode, sep
        text = str(row[0])
        if "T" in text:
            sep = "T"
        dt = _normalize_dt(text)
        if dt is None or not row[1]:
            return tz_mode, sep
        try:
            end_ts = float(row[1])
        except Exception:
            return tz_mode, sep
        if abs(dt.timestamp() - end_ts) < 3600:
            return tz_mode, sep  # UTC,与 end_time 一致
        # 尝试按服务器本地时区解读 naive 时间
        try:
            local_dt = dt.replace(tzinfo=_server_tz())
            if abs(local_dt.timestamp() - end_ts) < 3600:
                tz_mode = "local"
        except Exception:
            pass
    except Exception:
        pass
    return tz_mode, sep


def _window_boundary_str(bound: datetime, tz_mode: str, sep: str) -> str:
    """把窗口边界(CST aware)转成与主库一致的 naive 字符串"""
    if tz_mode == "local":
        naive = bound.astimezone(_server_tz()).replace(tzinfo=None)
    else:
        naive = bound.astimezone(timezone.utc).replace(tzinfo=None)
    return naive.strftime(f"%Y-%m-%d{sep}%H:%M:%S")


# 时间列归一化:兼容空格 / T 分隔符混存的历史数据
_NORM_TIME_SQL = "replace(COALESCE(created_at,''), 'T', ' ')"


def report_to_api(report: StatsReport) -> dict:
    """把 StatsReport 序列化为网页 API 返回结构"""
    grand = report.grand
    models = []
    grand_cny = 0.0
    grand_usd = 0.0
    for m in report.models:
        cny = m.cost_cny
        usd = m.cost_usd
        if cny is not None:
            grand_cny += cny
            grand_usd += usd or 0.0
        models.append({
            "model_name": m.model_name,
            "provider_name": m.provider_name,
            "call_count": m.call_count,
            "input_cached": m.input_cached,
            "input_other": m.input_other,
            "output": m.output,
            "total": m.total,
            "pct": round(m.total / grand.total * 100, 1) if grand.total > 0 else 0,
            "cost_cny": cny,
            "cost_usd": usd,
        })
    return {
        "ok": True,
        "window": report.window_key,
        "window_label": report.window_label,
        "start_at": report.start_label,
        "end_at": report.end_label,
        "source": report.source,
        "granularity": report.granularity,
        "supplement": report.supplement or {},
        "grand": {
            "call_count": grand.call_count,
            "input_cached": grand.input_cached,
            "input_other": grand.input_other,
            "output": grand.output,
            "total": grand.total,
            "cost_cny": round(grand_cny, 6),
            "cost_usd": round(grand_usd, 6),
        },
        "models": models,
        "buckets": [
            {
                "label": b.label,
                "input_cached": b.input_cached,
                "input_other": b.input_other,
                "output": b.output,
                "total": b.total,
            }
            for b in report.buckets
        ],
    }


# USD → CNY 估算汇率(用于费用换算展示)
USD_RATE = 6.8

# 模型单价表(每百万 tokens):(模型名包含匹配, 币种 cny|usd, 输入价, 输出价, 缓存命中输入价)
# 国内模型按人民币(元)计价,国外模型按美元计价;长名在前优先匹配
_PRICING: list[tuple[str, str, float, float, float]] = [
    # ---- 国内模型(CNY 元/百万 tokens) -------
    # DeepSeek 官方价(2026-08):表中为高峰时段价,空闲时段(工作日 9-12/14-18 之外)为半价,
    # estimate_cost 会按调用时刻自动区分。
    ("deepseek-v4-flash-vision-exp", "cny", 3.0, 9.0, 0.10),
    ("deepseek-v4-flash", "cny", 3.0, 9.0, 0.10),
    ("deepseek-v4-pro", "cny", 9.0, 27.0, 0.30),
    ("deepseek-reasoner", "cny", 9.0, 27.0, 0.30),   # reasoner 按 v4-pro 计价
    ("deepseek-chat", "cny", 3.0, 9.0, 0.10),         # chat 按 v4-flash 计价
    ("deepseek", "cny", 3.0, 9.0, 0.10),
    ("qwen-max", "cny", 2.4, 9.6, 0.24),
    ("qwen-plus", "cny", 0.8, 2.0, 0.08),
    ("qwen-turbo", "cny", 0.3, 0.6, 0.03),
    ("qwen", "cny", 0.8, 2.0, 0.08),
    ("kimi-k2", "cny", 4.0, 16.0, 1.2),
    ("moonshot", "cny", 0.6, 2.6, 0.15),
    ("kimi", "cny", 4.0, 16.0, 1.2),
    ("glm", "cny", 5.0, 5.0, 0.5),
    ("doubao", "cny", 0.8, 2.0, 0.08),
    ("hunyuan", "cny", 0.5, 2.0, 0.05),
    ("ernie", "cny", 30.0, 90.0, 3.0),
    ("baichuan", "cny", 25.0, 100.0, 2.5),
    # ---- 国外模型(USD / 百万 tokens,官方价 2026-08) ----
    # OpenAI GPT-5.6 系列
    ("gpt-5.6-sol", "usd", 4.0, 20.0, 0.40),
    ("gpt-5.6-terra", "usd", 2.0, 12.0, 0.20),
    ("gpt-5.6-luna", "usd", 0.20, 1.20, 0.02),
    ("gpt-5.6-cyber", "usd", 12.5, 75.0, 1.25),
    # GPT-5.5 / 5.4 / 5.3 / 5.2 / 5.1
    ("gpt-5.5-pro", "usd", 30.0, 180.0, 3.0),
    ("gpt-5.5", "usd", 5.0, 30.0, 0.50),
    ("gpt-5.4-pro", "usd", 30.0, 180.0, 3.0),
    ("gpt-5.4-mini", "usd", 0.75, 4.50, 0.075),
    ("gpt-5.4-nano", "usd", 0.20, 1.25, 0.02),
    ("gpt-5.4", "usd", 2.50, 15.0, 0.25),
    ("gpt-5.3-codex", "usd", 1.75, 14.0, 0.175),
    ("gpt-5.2-pro", "usd", 21.0, 168.0, 2.1),
    ("gpt-5.2", "usd", 1.75, 14.0, 0.175),
    ("gpt-5.1", "usd", 1.25, 10.0, 0.125),
    # GPT-5 / o 系列
    ("gpt-5-pro", "usd", 15.0, 120.0, 1.5),
    ("gpt-5-mini", "usd", 0.25, 2.0, 0.025),
    ("gpt-5-nano", "usd", 0.05, 0.40, 0.005),
    ("gpt-5", "usd", 1.25, 10.0, 0.125),
    ("o3-pro", "usd", 20.0, 80.0, 2.0),
    ("o3", "usd", 2.0, 8.0, 0.50),
    ("o4-mini", "usd", 1.10, 4.40, 0.275),
    ("o3-mini", "usd", 1.10, 4.40, 0.55),
    ("o1-pro", "usd", 150.0, 600.0, 15.0),
    ("o1", "usd", 15.0, 60.0, 7.50),
    # GPT-4.x
    ("gpt-4.1-mini", "usd", 0.40, 1.60, 0.10),
    ("gpt-4.1-nano", "usd", 0.10, 0.40, 0.025),
    ("gpt-4.1", "usd", 2.0, 8.0, 0.50),
    ("gpt-4o-mini", "usd", 0.15, 0.60, 0.075),
    ("gpt-4o", "usd", 2.50, 10.0, 1.25),
    # Anthropic(注:Opus 4.1/4 已退役,条目保留用于历史数据)
    ("claude-fable-5", "usd", 10.0, 50.0, 1.0),
    ("claude-mythos-5", "usd", 10.0, 50.0, 1.0),
    ("claude-opus-5", "usd", 5.0, 25.0, 0.50),
    ("claude-opus-4.8", "usd", 5.0, 25.0, 0.50),
    ("claude-opus-4.7", "usd", 5.0, 25.0, 0.50),
    ("claude-opus-4.6", "usd", 5.0, 25.0, 0.50),
    ("claude-opus-4.5", "usd", 5.0, 25.0, 0.50),
    ("claude-opus-4.1", "usd", 15.0, 75.0, 1.50),
    ("claude-opus-4", "usd", 15.0, 75.0, 1.50),
    ("claude-sonnet-5", "usd", 2.0, 10.0, 0.20),
    ("claude-sonnet-4.6", "usd", 3.0, 15.0, 0.30),
    ("claude-sonnet-4.5", "usd", 3.0, 15.0, 0.30),
    ("claude-sonnet-4", "usd", 3.0, 15.0, 0.30),
    ("claude-haiku-4.5", "usd", 1.0, 5.0, 0.10),
    ("claude-haiku-3.5", "usd", 0.80, 4.0, 0.08),
    ("claude", "usd", 3.0, 15.0, 0.30),
    # Google Gemini(3.x 为 2026 促销价,2027-01-01 起翻倍)
    ("gemini-3.7-flash", "usd", 0.75, 3.75, 0.075),
    ("gemini-3.6-flash", "usd", 0.75, 3.75, 0.075),
    ("gemini-2.5-pro", "usd", 1.25, 10.0, 0.31),
    ("gemini-2.5-flash", "usd", 0.30, 2.50, 0.08),
    ("gemini-2.0-flash", "usd", 0.10, 0.40, 0.03),
    ("gemini-1.5-pro", "usd", 1.25, 5.0, 0.31),
    ("gemini-1.5-flash", "usd", 0.075, 0.30, 0.02),
]


def _is_peak_hour(dt: datetime) -> bool:
    """DeepSeek 高峰时段:北京时间周一至周五 9:00-12:00、14:00-18:00"""
    try:
        cst = dt.astimezone(CST)
        if cst.weekday() >= 5:
            return False
        secs = cst.hour * 3600 + cst.minute * 60 + cst.second
        return (9 * 3600 <= secs < 12 * 3600) or (14 * 3600 <= secs < 18 * 3600)
    except Exception:
        return True


def estimate_cost(model_name: str, input_cached: int, input_other: int, output: int,
                  at: Optional[datetime] = None) -> Optional[tuple[float, float]]:
    """按内置单价表估算一次调用的费用,返回 (cny_cost, usd_cost);模型不在表中返回 None。

    对 DeepSeek 模型按调用时刻(at,北京时间)自动应用高峰/空闲价:
    高峰 1 倍、空闲 0.5 倍;未提供时刻时按高峰价(标准价)估算。
    """
    m = str(model_name or "").lower()
    if not m:
        return None
    peak_factor = 1.0
    if at is not None and "deepseek" in m:
        peak_factor = 1.0 if _is_peak_hour(at) else 0.5
    for pattern, currency, in_price, out_price, cache_price in _PRICING:
        if pattern in m:
            cost = (int(input_cached or 0) * cache_price
                    + int(input_other or 0) * in_price
                    + int(output or 0) * out_price) / 1_000_000 * peak_factor
            if currency == "cny":
                return cost, cost / USD_RATE
            return cost * USD_RATE, cost
    return None


def _short_session(parts: list[str], fallback: str = "") -> str:
    """从 umo / 会话标识中提取可读的会话名"""
    skip = {"FriendMessage", "GroupMessage", "PrivateMessage", "ChannelMessage",
            "TemporaryMessage", "StrangerMessage", "unknown"}
    for p in reversed(parts):
        p = str(p or "").strip()
        if p and p not in skip:
            return p
    return str(fallback or "unknown")


def query_recent_sessions(db_path: str, limit: int = 100, source: str = "provider_stats") -> list[dict]:
    """查询最近的对话消耗明细(按时间倒序,最多 limit 条)

    source=provider_stats / chat_request_stats / chat_request_stats+provider_stats 读 AstrBot 主库;
    local_capture 读本地兜底库。
    """
    try:
        limit = max(1, min(int(limit or 100), 100))
    except (TypeError, ValueError):
        limit = 100
    rows: list[tuple] = []
    if source != "local_capture":
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(provider_stats)").fetchall()}
            if "conversation_id" not in cols:
                conv_sql = "NULL AS conversation_id"
            else:
                conv_sql = "conversation_id"
            rows = []
            if "created_at" in cols:
                rows = conn.execute(
                    f"""
                    SELECT umo, {conv_sql}, provider_model, provider_id, created_at,
                           COALESCE(token_input_cached,0), COALESCE(token_input_other,0),
                           COALESCE(token_output,0)
                    FROM provider_stats
                    WHERE status='completed'
                    ORDER BY id DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            # 4.30+ 台账(UTC naive),按时间并入后统一排序
            if main_db_has_ledger(db_path):
                ledger_rows = conn.execute(
                    """
                    SELECT umo, conversation_id, provider_model, provider_id, created_at,
                           COALESCE(token_input_cached,0), COALESCE(token_input_other,0),
                           COALESCE(token_output,0)
                    FROM chat_request_stats
                    WHERE status='completed'
                    ORDER BY id DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                rows.extend(ledger_rows)
        finally:
            conn.close()

        def _row_time(item):
            dt = _normalize_dt(item[4])
            return dt.timestamp() if dt else 0.0

        rows = sorted(rows, key=_row_time, reverse=True)[:limit]

        out = []
        for umo, conv_id, model, prov, created_at, cached, other, output in rows:
            dt = _normalize_dt(created_at)
            cost = estimate_cost(model, cached, other, output, at=dt)
            out.append({
                "created_at": dt.astimezone(CST).strftime("%m-%d %H:%M") if dt else str(created_at or ""),
                "session": _short_session(str(umo or "").split(":"), conv_id),
                "model_name": str(model or "unknown")[:80],
                "provider_name": str(prov or "")[:60],
                "input_cached": int(cached or 0),
                "input_other": int(other or 0),
                "output": int(output or 0),
                "total": int(cached or 0) + int(other or 0) + int(output or 0),
                "cost_cny": cost[0] if cost else None,
                "cost_usd": cost[1] if cost else None,
            })
        return out

    # 本地兜底库
    conn = sqlite3.connect(db_path, timeout=10)
    try:
        rows = conn.execute(
            """
            SELECT platform_id, session_id, model_name, provider_name, created_at,
                   COALESCE(input_cached,0), COALESCE(input_other,0), COALESCE(output,0)
            FROM model_call_details
            ORDER BY id DESC LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()

    out = []
    for platform_id, session_id, model, prov, created_at, cached, other, output in rows:
        dt = _normalize_dt(created_at)
        cost = estimate_cost(model, cached, other, output, at=dt)
        out.append({
            "created_at": dt.astimezone(CST).strftime("%m-%d %H:%M") if dt else str(created_at or ""),
            "session": _short_session(str(session_id or "").split(":"), platform_id),
            "model_name": str(model or "unknown")[:80],
            "provider_name": str(prov or "")[:60],
            "input_cached": int(cached or 0),
            "input_other": int(other or 0),
            "output": int(output or 0),
            "total": int(cached or 0) + int(other or 0) + int(output or 0),
            "cost_cny": cost[0] if cost else None,
            "cost_usd": cost[1] if cost else None,
        })
    return out


def query_provider_stats(db_path: str, window_key: str) -> StatsReport:
    """从 AstrBot 主库查询全部对话模型的消耗统计。

    4.30.0+ 的原生对话与插件直调写在 chat_request_stats，4.30 之前的历史在
    provider_stats；这里按时间窗口把两张表拼接读取（时间段不重叠，不会重复），
    逐条读取调用明细，费用按每条调用时刻(DeepSeek 高峰/空闲)精确估算后聚合，
    比统一按单一价格估算更准确。
    """
    start, end, label, granularity = rolling_window(window_key)

    conn = sqlite3.connect(db_path, timeout=10)
    try:
        # 确认表存在且包含所需列
        cols = {r[1] for r in conn.execute("PRAGMA table_info(provider_stats)").fetchall()}
        required = {"provider_model", "provider_id", "created_at",
                    "token_input_cached", "token_input_other", "token_output"}
        has_ledger_table = main_db_has_ledger(db_path)
        if not required.issubset(cols) and not has_ledger_table:
            raise RuntimeError("provider_stats 表缺少必要字段,请升级 AstrBot 或改用事件捕获数据源")

        tz_mode, sep = _probe_provider_stats_meta(conn)
        # 边界统一使用空格分隔;SQL 侧用 replace 归一化,兼容 T/空格混存
        start_str = _window_boundary_str(start, tz_mode, " ")
        end_str = _window_boundary_str(end, tz_mode, " ")

        rows = []
        if required.issubset(cols):
            rows = conn.execute(
                f"""
                SELECT provider_model, provider_id, created_at,
                       COALESCE(token_input_cached,0), COALESCE(token_input_other,0),
                       COALESCE(token_output,0)
                FROM provider_stats
                WHERE status='completed'
                  AND {_NORM_TIME_SQL} >= ? AND {_NORM_TIME_SQL} < ?
                ORDER BY created_at ASC
                """,
                (start_str, end_str),
            ).fetchall()

        # 4.30.0+:原生对话/插件直调统一写入 chat_request_stats(UTC naive),
        # 与 provider_stats 的历史行按时间拼接;两表时间段不重叠,不会重复。
        has_prov_rows = bool(rows)
        has_ledger_rows = False
        ledger_start = _window_boundary_str(start, "utc", " ")
        ledger_end = _window_boundary_str(end, "utc", " ")
        if main_db_has_ledger(db_path):
            ledger_cols = {
                r[1]
                for r in conn.execute(f"PRAGMA table_info({CHAT_LEDGER_TABLE})").fetchall()
            }
            if {"provider_model", "provider_id", "created_at"}.issubset(ledger_cols):
                ledger_rows = conn.execute(
                    f"""
                    SELECT provider_model, provider_id, created_at,
                           COALESCE(token_input_cached,0), COALESCE(token_input_other,0),
                           COALESCE(token_output,0)
                    FROM {CHAT_LEDGER_TABLE}
                    WHERE status='completed'
                      AND {_NORM_TIME_SQL} >= ? AND {_NORM_TIME_SQL} < ?
                    ORDER BY created_at ASC
                    """,
                    (ledger_start, ledger_end),
                ).fetchall()
                has_ledger_rows = bool(ledger_rows)
                rows = ledger_rows + rows
    finally:
        conn.close()

    # Python 侧按模型聚合 + 逐条精确计费
    agg: dict[tuple[str, str], ModelStat] = {}
    for model, prov, created_at, cached, other, output in rows:
        key = (str(model or "unknown")[:120], str(prov or "unknown")[:100])
        st = agg.get(key)
        if st is None:
            st = ModelStat(model_name=key[0], provider_name=key[1])
            agg[key] = st
        st.call_count += 1
        st.input_cached += int(cached or 0)
        st.input_other += int(other or 0)
        st.output += int(output or 0)
        cost = estimate_cost(model, cached, other, output, at=_normalize_dt(created_at))
        if cost:
            st.cost_cny = (st.cost_cny or 0.0) + cost[0]
            st.cost_usd = (st.cost_usd or 0.0) + cost[1]

    report = StatsReport(
        window_key=window_key,
        window_label=label,
        start_label=start.strftime("%Y-%m-%d %H:%M"),
        end_label=end.strftime("%Y-%m-%d %H:%M"),
        source=(
            "chat_request_stats+provider_stats"
            if has_prov_rows and has_ledger_rows
            else "chat_request_stats" if has_ledger_rows
            else "provider_stats"
        ),
        granularity=granularity,
    )
    report.models = sorted(agg.values(), key=lambda m: (-m.total, -m.call_count))
    report.buckets = aggregate_rows(
        ((r[2], r[3], r[4], r[5]) for r in rows), granularity, start, end
    )
    return report


def query_local_stats(db_path: str, window_key: str) -> StatsReport:
    """从本地事件捕获表 model_call_details 查询(兜底数据源),逐条精确计费聚合"""
    start, end, label, granularity = rolling_window(window_key)
    start_utc = start.astimezone(timezone.utc).isoformat(timespec="seconds")
    end_utc = end.astimezone(timezone.utc).isoformat(timespec="seconds")

    conn = sqlite3.connect(db_path, timeout=10)
    try:
        rows = conn.execute(
            """
            SELECT model_name, provider_name, created_at,
                   COALESCE(input_cached,0), COALESCE(input_other,0), COALESCE(output,0)
            FROM model_call_details
            WHERE created_at >= ? AND created_at < ?
            ORDER BY created_at ASC
            """,
            (start_utc, end_utc),
        ).fetchall()
    finally:
        conn.close()

    agg: dict[tuple[str, str], ModelStat] = {}
    for model, prov, created_at, cached, other, output in rows:
        key = (str(model or "unknown")[:120], str(prov or "unknown")[:100])
        st = agg.get(key)
        if st is None:
            st = ModelStat(model_name=key[0], provider_name=key[1])
            agg[key] = st
        st.call_count += 1
        st.input_cached += int(cached or 0)
        st.input_other += int(other or 0)
        st.output += int(output or 0)
        cost = estimate_cost(model, cached, other, output, at=_normalize_dt(created_at))
        if cost:
            st.cost_cny = (st.cost_cny or 0.0) + cost[0]
            st.cost_usd = (st.cost_usd or 0.0) + cost[1]

    report = StatsReport(
        window_key=window_key,
        window_label=label,
        start_label=start.strftime("%Y-%m-%d %H:%M"),
        end_label=end.strftime("%Y-%m-%d %H:%M"),
        source="local_capture",
        granularity=granularity,
    )
    report.models = sorted(agg.values(), key=lambda m: (-m.total, -m.call_count))
    report.buckets = aggregate_rows(
        ((r[2], r[3], r[4], r[5]) for r in rows), granularity, start, end
    )
    return report


# ---------------------------------------------------------------------------
# 直接调用补充(provider 级捕获)
# ---------------------------------------------------------------------------

#: llm_calls.channel → 展示名(与 core/llm_capture.py 的 channel key 一一对应)
_SUPPLEMENT_LABELS = {
    "compress": "上下文压缩",
    "caption": "图片描述",
    "title": "会话标题",
    "kb": "知识库",
    "subagent": "子agent",
    "dashboard": "后台测试",
    "agent_unmatched": "未入库agent",
    "main": "主流程",
    "unknown": "直接调用",
}


def supplement_label(channel: str) -> str:
    """渠道 key → 人看的短名;插件渠道显示为 插件:<名字>"""
    channel = str(channel or "")
    if channel.startswith("plugin:"):
        return "插件:" + channel.split(":", 1)[1][:28]
    return _SUPPLEMENT_LABELS.get(channel, channel or "直接调用")


def _query_direct_rows(db_path: str, window_key: str) -> list[tuple]:
    """读本地 llm_calls 表窗口内的非 agent 调用行(channel, model, created_at, cached, other, output)。"""
    start, end, _label, _gran = rolling_window(window_key)
    start_utc = start.astimezone(timezone.utc).isoformat(timespec="seconds")
    end_utc = end.astimezone(timezone.utc).isoformat(timespec="seconds")
    try:
        conn = sqlite3.connect(db_path, timeout=10)
        try:
            return conn.execute(
                """
                SELECT channel, model_name, created_at,
                       COALESCE(input_cached,0), COALESCE(input_other,0), COALESCE(output,0)
                FROM llm_calls
                WHERE created_at >= ? AND created_at < ?
                ORDER BY created_at ASC
                """,
                (start_utc, end_utc),
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        # 表还不存在(老库/从未捕获过):按"没有补充数据"处理
        return []


def _provider_stat_times(db_path: str, window_key: str) -> list[float]:
    """主库窗口内每条 completed 记录的时刻(epoch 秒),用来判断 agent 调用是否已被主库算过。"""
    if not db_path:
        return []
    start, end, _label, _gran = rolling_window(window_key)
    start_cst = start.astimezone(CST)
    end_cst = end.astimezone(CST)
    try:
        conn = sqlite3.connect(db_path, timeout=10)
    except sqlite3.Error:
        return []
    try:
        rows = conn.execute(
            "SELECT created_at FROM provider_stats WHERE status='completed'"
            " AND replace(COALESCE(created_at,''),'T',' ') >= ?"
            " AND replace(COALESCE(created_at,''),'T',' ') < ?",
            (_window_boundary_str(start_cst, "utc", " "), _window_boundary_str(end_cst, "utc", " ")),
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    times = []
    for (created_at,) in rows:
        dt = _normalize_dt(created_at)
        if dt is not None:
            times.append(dt.timestamp())
    times.sort()
    return times


def merge_direct_calls(report: StatsReport, db_path: str, main_db_path: str = "") -> StatsReport:
    """把 provider 级捕获到的直接调用并进 report(模型行 + 时段桶)。

    - 只并入 channel != "agent" 的行:agent 主循环由主库 provider_stats 负责,避免重复计数
    - 模型行以 `补充·<渠道>` 作为 provider_name,主人一眼能看出哪些是以前没统计到的
    - 返回同一个 report(原地修改),并在 report.supplement 里记口径
    """
    rows = _query_direct_rows(db_path, report.window_key)
    if not rows:
        return report

    # agent 主循环:主库按"一次运行一行"记账,捕获按"一次调用一行"。
    # 时间上贴着主库某条记录的 agent 行,认为已被主库算过 → 丢掉;
    # 离得很远(比如主动心跳用 SDK 起的 agent,根本不写 provider_stats)→ 保留,算补充。
    if report.source != "provider_stats" or not main_db_path:
        # 没有主库可比对时保守处理:agent 行一律不算补充,免得与主库重复
        rows = [r for r in rows if r[0] != "agent"]
    else:
        import bisect

        base_times = _provider_stat_times(main_db_path, report.window_key)
        if base_times:
            kept = []
            for row in rows:
                if row[0] != "agent":
                    kept.append(row)
                    continue
                dt = _normalize_dt(row[2])
                if dt is None:
                    kept.append(row)
                    continue
                ts = dt.timestamp()
                i = bisect.bisect_left(base_times, ts - 150)
                near = i < len(base_times) and base_times[i] <= ts + 150
                if near:
                    continue  # 主库已计
                kept.append(("agent_unmatched", row[1], row[2], row[3], row[4], row[5]))
            rows = kept

    agg: dict[tuple[str, str], ModelStat] = {}
    channel_counts: dict[str, int] = {}
    for channel, model, created_at, cached, other, output in rows:
        key = (str(model or "unknown")[:120], "补充·" + supplement_label(channel))
        st = agg.get(key)
        if st is None:
            st = ModelStat(model_name=key[0], provider_name=key[1])
            agg[key] = st
        st.call_count += 1
        st.input_cached += int(cached or 0)
        st.input_other += int(other or 0)
        st.output += int(output or 0)
        cost = estimate_cost(model, cached, other, output, at=_normalize_dt(created_at))
        if cost:
            st.cost_cny = (st.cost_cny or 0.0) + cost[0]
            st.cost_usd = (st.cost_usd or 0.0) + cost[1]
        channel_counts[str(channel or "unknown")] = channel_counts.get(str(channel or "unknown"), 0) + 1

    extras = sorted(agg.values(), key=lambda m: (-m.total, -m.call_count))

    # 模型行:合并后重排(不改主库那部分的口径,只是多几行"补充")
    report.models = sorted(report.models + extras, key=lambda m: (-m.total, -m.call_count))

    # 时段桶:按 label 累加,主库桶之外只补不缺
    if report.buckets:
        start, end, _label, _gran = rolling_window(report.window_key)
        by_label = {b.label: b for b in report.buckets}
        for b in aggregate_rows(
            ((r[2], r[3], r[4], r[5]) for r in rows), report.granularity, start, end
        ):
            target = by_label.get(b.label)
            if target is not None:
                target.input_cached += b.input_cached
                target.input_other += b.input_other
                target.output += b.output

    report.supplement = {
        "calls": len(rows),
        "tokens": sum(int(r[3] or 0) + int(r[4] or 0) + int(r[5] or 0) for r in rows),
        "channels": {supplement_label(k): v for k, v in sorted(channel_counts.items())},
    }
    return report
