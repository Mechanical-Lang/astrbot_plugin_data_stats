# -*- coding: utf-8 -*-
"""本地测试:模拟 provider_stats 数据 -> 统计 -> 渲染 PNG"""
import os
import sqlite3
import sys
import types
from datetime import datetime, timedelta, timezone

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if "astrbot_plugin_data_stats" not in sys.modules:
    _pkg = types.ModuleType("astrbot_plugin_data_stats")
    _pkg.__path__ = [PLUGIN_DIR]
    sys.modules["astrbot_plugin_data_stats"] = _pkg

from astrbot_plugin_data_stats.core.stats import (
    query_provider_stats, query_local_stats, parse_window_arg, rolling_window,
)
from astrbot_plugin_data_stats.core.database import LocalCaptureDB
from astrbot_plugin_data_stats.core.render import render_report, setup_chinese_font

HERE = os.path.dirname(os.path.abspath(__file__))
DB_MAIN = os.path.join(HERE, "test_main.db")
DB_LOCAL = os.path.join(HERE, "test_local.db")
OUT = os.path.join(HERE, "test_report.png")

# ---------- 1. 构造模拟主库 provider_stats ----------
if os.path.exists(DB_MAIN):
    os.remove(DB_MAIN)
conn = sqlite3.connect(DB_MAIN)
conn.execute("""
CREATE TABLE provider_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_type TEXT DEFAULT 'internal',
    status TEXT DEFAULT 'completed',
    umo TEXT NOT NULL,
    conversation_id TEXT,
    provider_id TEXT NOT NULL,
    provider_model TEXT,
    token_input_other INTEGER DEFAULT 0,
    token_input_cached INTEGER DEFAULT 0,
    token_output INTEGER DEFAULT 0,
    start_time REAL, end_time REAL, time_to_first_token REAL,
    created_at TEXT, updated_at TEXT
)
""")
now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
rng = [(1, 0, 0), (2, 1, 0), (3, 0, 1)]  # 命中/未命中/输出比例随机样式

# 近 35 天,每天若干次调用,3 个模型(时间取整点,保证桶对齐无丢失)
# 按时间递增插入(先插最老),与 AstrBot 主库 id 单调递增的语义一致
models = [
    ("gpt-4o-mini", "OpenAI"),
    ("gemini-2.5-flash", "Gemini"),
    ("deepseek-chat", "DeepSeek"),
]
# 未完成状态应被排除:最先插入(id 最小)、时间最老(40 天前)、status 显式 'error'
err_ts = now.replace(minute=0, second=0, microsecond=0) - timedelta(days=40)
rows = [("webchat:FriendMessage:err", "cid-err", "OpenAI", "err-model",
         99999, 0, 0, err_ts.isoformat(sep=" "), err_ts.isoformat(sep=" "), "error")]
for day in range(34, -1, -1):
    for hour in range(21, -1, -3):
        for mi in range(2, -1, -1):
            m, p = models[mi]
            cached = (mi + 1) * 300 + day * 7
            other = (mi + 2) * 500 + day * 13
            output = (mi + 1) * 250 + day * 5
            ts = now.replace(minute=0, second=0, microsecond=0) - timedelta(days=day, hours=hour, minutes=mi * 7)
            rows.append((f"webchat:FriendMessage:s{day}", f"cid-{day}", p, m,
                         other, cached, output, ts.isoformat(sep=" "), ts.isoformat(sep=" "), "completed"))
conn.executemany("""
INSERT INTO provider_stats(umo, conversation_id, provider_id, provider_model,
    token_input_other, token_input_cached, token_output, created_at, updated_at, status)
VALUES (?,?,?,?,?,?,?,?,?,?)
""", rows)
conn.commit()
conn.close()

# ---------- 2. 构造本地兜底库 ----------
if os.path.exists(DB_LOCAL):
    os.remove(DB_LOCAL)
ldb = LocalCaptureDB(DB_LOCAL)
# 时间递增插入(先插最老),与 id 语义一致
for day in range(2, -1, -1):
    for mi in range(1, -1, -1):
        m, p = models[mi]
        cached = 200 + day * 30
        other = 400 + day * 60
        output = 150 + day * 20
        ldb.insert_detail(m, p, cached, other, output,
                          created_at=now - timedelta(days=day, hours=mi))
ldb.close()

# ---------- 3. 测试窗口解析 ----------
assert parse_window_arg("12小时") == "12h"
assert parse_window_arg("1天") == "1d"
assert parse_window_arg("1周") == "1w"
assert parse_window_arg("2周") == "2w"
assert parse_window_arg("1月") == "1m"
assert parse_window_arg("24小时") == "1d"
assert parse_window_arg("随便") is None
assert parse_window_arg("") is None
print("[OK] 窗口解析")

# ---------- 4. 统计聚合 ----------
for wk in ("12h", "1d", "1w", "2w", "1m"):
    r = query_provider_stats(DB_MAIN, wk)
    g = r.grand
    assert g.total == g.input_cached + g.input_other + g.output
    expect = {"12h": 12, "1d": 24, "1w": 7, "2w": 14, "1m": 30}[wk]
    assert expect <= len(r.buckets) <= expect + 1, f"{wk}: buckets {len(r.buckets)} 超出 {expect}~{expect+1}"
    assert sum(b.total for b in r.buckets) == g.total, f"{wk}: 时段合计 {sum(b.total for b in r.buckets)} != 总消耗 {g.total}"
    print(f"[OK] {wk}: 模型 {len(r.models)} 个, 总消耗 {g.total:,}, 命中 {g.input_cached:,}, "
          f"未命中输入 {g.input_other:,}, 输出 {g.output:,}, 调用 {g.call_count} 次, 时段桶 {len(r.buckets)}")

# 排除 error 状态验证
r1d = query_provider_stats(DB_MAIN, "1d")
assert not any(m.model_name == "err-model" for m in r1d.models), "error 状态行未被排除"
print("[OK] status='completed' 过滤")

# 本地兜底
rl = query_local_stats(DB_LOCAL, "1d")
assert rl.source == "local_capture" and rl.models
print(f"[OK] 本地兜底: {rl.grand.total:,} tokens, {len(rl.models)} 个模型, 时段桶 {len(rl.buckets)}")

# ---------- 5. 渲染 ----------
font = setup_chinese_font("")
print(f"[OK] 中文字体: {font or '未找到(将使用默认字体)'}")

render_report(r1d, OUT, max_rows=30)
size = os.path.getsize(OUT)
assert size > 20000, f"图片太小: {size}"
print(f"[OK] 渲染 1天 报告: {OUT} ({size / 1024:.0f} KB)")

render_report(rl, OUT.replace(".png", "_local.png"), max_rows=30)
print(f"[OK] 渲染本地兜底报告: {OUT.replace('.png', '_local.png')}")

# 1 月窗口(30 桶)也渲染验证
rm = query_provider_stats(DB_MAIN, "1m")
render_report(rm, OUT.replace(".png", "_1m.png"), max_rows=30)
print(f"[OK] 渲染 1月 报告")

# ---------- 6. 时区探测:created_at 为「本机本地时间」naive 的主库 ----------
from astrbot_plugin_data_stats.core.stats import CST as _CST
DB_LOCAL_TZ = os.path.join(HERE, "test_local_tz.db")
if os.path.exists(DB_LOCAL_TZ):
    os.remove(DB_LOCAL_TZ)
conn = sqlite3.connect(DB_LOCAL_TZ)
conn.execute("""
CREATE TABLE provider_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT DEFAULT 'completed', umo TEXT NOT NULL,
    provider_id TEXT NOT NULL, provider_model TEXT,
    token_input_other INTEGER DEFAULT 0, token_input_cached INTEGER DEFAULT 0,
    token_output INTEGER DEFAULT 0, end_time REAL, created_at TEXT
)
""")
# 用「机器本地时间」写 naive 字符串：Windows(CST) 与 CI(Ubuntu, UTC) 都应按本机时区解释
now_local = datetime.now()
ts = now_local - timedelta(hours=5)
conn.execute(
    "INSERT INTO provider_stats(umo, provider_id, provider_model, token_input_other, token_input_cached, token_output, end_time, created_at) VALUES (?,?,?,?,?,?,?,?)",
    ("umo-tz", "p", "m1", 100, 50, 30, ts.timestamp(), ts.strftime("%Y-%m-%d %H:%M:%S")),
)
conn.commit()
conn.close()
rl_tz = query_provider_stats(DB_LOCAL_TZ, "12h")
assert rl_tz.models and rl_tz.models[0].total == 180, f"本地时区库统计错误: {rl_tz.models}"
print("[OK] 本地时间 naive 主库探测(按本机时区解释)")

# ---------- 7. 时区探测:T 分隔符 ISO 格式的主库 ----------
DB_ISO_T = os.path.join(HERE, "test_iso_t.db")
if os.path.exists(DB_ISO_T):
    os.remove(DB_ISO_T)
conn = sqlite3.connect(DB_ISO_T)
conn.execute("""
CREATE TABLE provider_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT DEFAULT 'completed', umo TEXT NOT NULL,
    provider_id TEXT NOT NULL, provider_model TEXT,
    token_input_other INTEGER DEFAULT 0, token_input_cached INTEGER DEFAULT 0,
    token_output INTEGER DEFAULT 0, end_time REAL, created_at TEXT
)
""")
ts = datetime.now(timezone.utc) - timedelta(hours=3)
conn.execute(
    "INSERT INTO provider_stats(umo, provider_id, provider_model, token_input_other, token_input_cached, token_output, end_time, created_at) VALUES (?,?,?,?,?,?,?,?)",
    ("umo-iso", "p", "m2", 200, 100, 60, ts.timestamp(), ts.isoformat()),
)
# 混合:再插入一条空格分隔的旧记录,验证归一化比较
ts2 = datetime.now(timezone.utc) - timedelta(hours=5)
conn.execute(
    "INSERT INTO provider_stats(umo, provider_id, provider_model, token_input_other, token_input_cached, token_output, end_time, created_at) VALUES (?,?,?,?,?,?,?,?)",
    ("umo-iso2", "p", "m2", 100, 50, 30, ts2.timestamp(), ts2.strftime("%Y-%m-%d %H:%M:%S")),
)
conn.commit()
conn.close()
rl_iso = query_provider_stats(DB_ISO_T, "12h")
assert rl_iso.models and rl_iso.models[0].total == 360 + 180, f"混合分隔符主库统计错误: {rl_iso.models}"
print("[OK] ISO T 分隔符 + 空格混存主库探测")

os.remove(DB_LOCAL_TZ)
os.remove(DB_ISO_T)

# ---------- 8. API 序列化(report_to_api) ----------
from astrbot_plugin_data_stats.core.stats import report_to_api
api = report_to_api(r1d)
assert api["ok"] and api["window"] == "1d" and api["granularity"] in ("hour", "day")
assert api["grand"]["total"] == r1d.grand.total
assert len(api["models"]) == len(r1d.models)
assert len(api["buckets"]) == len(r1d.buckets)
m0 = api["models"][0]
assert set(m0.keys()) == {"model_name", "provider_name", "call_count", "input_cached",
                          "input_other", "output", "total", "pct", "cost_cny", "cost_usd"}
assert api["grand"]["cost_cny"] is not None and api["grand"]["cost_usd"] is not None
assert abs(sum((m["cost_cny"] or 0) for m in api["models"]) - api["grand"]["cost_cny"]) < 1e-6
assert sum(m["total"] for m in api["models"]) == api["grand"]["total"]
assert abs(sum(b["total"] for b in api["buckets"]) - api["grand"]["total"]) <= max(
    (b["total"] for b in api["buckets"]), default=0)
print(f"[OK] API 序列化: models {len(api['models'])}, buckets {len(api['buckets'])}, grand {api['grand']['total']:,}")

# ---------- 9. 最近对话消耗查询 ----------
from astrbot_plugin_data_stats.core.stats import query_recent_sessions
rec = query_recent_sessions(DB_MAIN, limit=10, source="provider_stats")
assert len(rec) == 10, f"recent limit=10 返回 {len(rec)} 条"
rec100 = query_recent_sessions(DB_MAIN, limit=500, source="provider_stats")
assert len(rec100) == 100, f"recent 上限应截断为 100,实际 {len(rec100)}"
# 按时间倒序(id 倒序 → created_at 非递增)
times = [r["created_at"] for r in rec100]
assert times == sorted(times, reverse=True), "最近对话未按时间倒序"
r0 = rec100[0]
assert set(r0.keys()) == {"created_at", "session", "model_name", "provider_name",
                          "input_cached", "input_other", "output", "total",
                          "cost_cny", "cost_usd"}
assert r0["total"] == r0["input_cached"] + r0["input_other"] + r0["output"]
assert all(len(r["session"]) > 0 for r in rec100)
rec_local = query_recent_sessions(DB_LOCAL, limit=100, source="local_capture")
assert rec_local and rec_local[0]["total"] == 200 + 400 + 150
print(f"[OK] 最近对话查询: provider {len(rec100)} 条(倒序), local {len(rec_local)} 条, 会话/模型/缓存字段完整")

# ---------- 10. 费用估算(双币种) ----------
from astrbot_plugin_data_stats.core.stats import estimate_cost, USD_RATE
assert USD_RATE == 6.8
# gpt-4o-mini(国外 USD):cache 0.075/M, 输入 0.15/M, 输出 0.6/M
cny, usd = estimate_cost("gpt-4o-mini", 1000, 2000, 500)
assert abs(usd - (0.075 * 1000 + 0.15 * 2000 + 0.6 * 500) / 1e6) < 1e-15, usd
assert abs(cny - usd * USD_RATE) < 1e-12, cny
assert estimate_cost("unknown-model-xyz", 1, 1, 1) is None
assert estimate_cost("gpt-4o", 0, 0, 0) == (0.0, 0.0)
# 长名优先:gpt-4o-mini 不应被 gpt-4o 匹配
assert abs(estimate_cost("gpt-4o-mini", 1_000_000, 0, 0)[1] - 0.075) < 1e-9
assert abs(estimate_cost("gpt-4o", 1_000_000, 0, 0)[1] - 1.25) < 1e-9
# DeepSeek 最新价(2026-08 官方):表中为高峰价,空闲半价;estimate_cost 按调用时刻动态区分
from astrbot_plugin_data_stats.core.stats import _is_peak_hour, CST as _CST
from datetime import datetime as _dt
mon10 = _dt(2026, 1, 5, 10, 0, tzinfo=_CST)   # 2026-01-05 周一 10:00 → 高峰
sat10 = _dt(2026, 1, 3, 10, 0, tzinfo=_CST)   # 2026-01-03 周六 10:00 → 空闲
assert _is_peak_hour(mon10) is True
assert _is_peak_hour(sat10) is False
assert _is_peak_hour(mon10.replace(hour=13)) is False
assert _is_peak_hour(mon10.replace(hour=20)) is False
assert _is_peak_hour(mon10.replace(hour=9)) is True
assert _is_peak_hour(mon10.replace(hour=12)) is False
assert _is_peak_hour(mon10.replace(hour=14)) is True
assert _is_peak_hour(mon10.replace(hour=18)) is False
# 高峰价(无时刻默认高峰)
assert abs(estimate_cost("deepseek-v4-flash", 0, 1_000_000, 0)[0] - 3.0) < 1e-9
assert abs(estimate_cost("deepseek-v4-pro", 0, 1_000_000, 0)[0] - 9.0) < 1e-9
assert abs(estimate_cost("deepseek-v4-flash", 1_000_000, 0, 0)[0] - 0.10) < 1e-9
assert abs(estimate_cost("deepseek-v4-pro", 1_000_000, 0, 0)[0] - 0.30) < 1e-9
# 动态时段:高峰 3.0 / 空闲 1.5,相差 2 倍
assert abs(estimate_cost("deepseek-chat", 0, 1_000_000, 0, at=mon10)[0] - 3.0) < 1e-9
assert abs(estimate_cost("deepseek-chat", 0, 1_000_000, 0, at=sat10)[0] - 1.5) < 1e-9
assert abs(estimate_cost("deepseek-chat", 0, 1_000_000, 0, at=mon10.replace(hour=20))[0] - 1.5) < 1e-9
assert abs(estimate_cost("deepseek-reasoner", 0, 1_000_000, 0)[0] - 9.0) < 1e-9
assert abs(estimate_cost("deepseek-v4-flash-vision-exp", 0, 1_000_000, 0)[0] - 3.0) < 1e-9
# 非 DeepSeek 模型不受时段影响
assert abs(estimate_cost("gpt-4o-mini", 1_000_000, 0, 0, at=sat10)[1] - 0.075) < 1e-9
# 国内模型默认 CNY:deepseek 的 usd = cny / 6.8
cny_ds, usd_ds = estimate_cost("deepseek-chat", 0, 1_000_000, 0)
assert abs(usd_ds - cny_ds / USD_RATE) < 1e-12
# 最新模型价格(2026-08 官方价)
assert abs(estimate_cost("gpt-5.6-luna", 1_000_000, 0, 0)[1] - 0.02) < 1e-9
assert abs(estimate_cost("gpt-5.6-sol", 0, 0, 1_000_000)[1] - 20.0) < 1e-9
assert abs(estimate_cost("gpt-5-mini", 1_000_000, 0, 0)[1] - 0.025) < 1e-9
assert abs(estimate_cost("o4-mini", 1_000_000, 0, 0)[1] - 0.275) < 1e-9
assert abs(estimate_cost("claude-opus-5", 1_000_000, 0, 0)[1] - 0.50) < 1e-9
assert abs(estimate_cost("claude-sonnet-5", 0, 0, 1_000_000)[1] - 10.0) < 1e-9
assert abs(estimate_cost("gemini-3.6-flash", 1_000_000, 0, 0)[1] - 0.075) < 1e-9
assert abs(estimate_cost("gemini-3.7-flash", 0, 0, 1_000_000)[1] - 3.75) < 1e-9
assert rec100[0]["cost_cny"] is not None and rec100[0]["cost_usd"] is not None
assert rec_local[0]["cost_cny"] is not None
print(f"[OK] 费用估算: gpt-4o-mini 样例 ${usd:.6f}/¥{cny:.6f}, deepseek-v4-flash ¥1.00/百万, 最新模型价校验通过")

# ---------- 11. today 窗口 + 逐条精确计价聚合 ----------
assert parse_window_arg("今天") == "today"
assert parse_window_arg("今日") == "today"
s, e, lab, gran = rolling_window("today")
assert lab == "今天" and gran == "hour"
assert s.hour == 0 and s.minute == 0 and e > s and (e - s) <= timedelta(days=1)
rt = query_provider_stats(DB_MAIN, "today")
assert rt.window_key == "today" and rt.window_label == "今天" and rt.granularity == "hour"
assert len(rt.buckets) >= 1
print(f"[OK] today 窗口: {s.strftime('%m-%d %H:%M')} ~ {e.strftime('%H:%M')}, 桶 {len(rt.buckets)} 个")

# 聚合费用 = 每条 estimate_cost(at=created_at) 之和(而非统一高峰价)
from astrbot_plugin_data_stats.core.stats import (
    _window_boundary_str, _probe_provider_stats_meta, _NORM_TIME_SQL, _normalize_dt,
)
r1w = query_provider_stats(DB_MAIN, "1w")
ws, we, _, _ = rolling_window("1w")
conn = sqlite3.connect(DB_MAIN)
tzm, _ = _probe_provider_stats_meta(conn)
wss = _window_boundary_str(ws, tzm, " ")
wes = _window_boundary_str(we, tzm, " ")
rows = conn.execute(
    f"SELECT provider_model, created_at, token_input_cached, token_input_other, token_output "
    f"FROM provider_stats WHERE status='completed' AND {_NORM_TIME_SQL} >= ? AND {_NORM_TIME_SQL} < ?",
    (wss, wes),
).fetchall()
conn.close()
manual_ds = 0.0
for model, created_at, cached, other, output in rows:
    if "deepseek" not in str(model).lower():
        continue
    cost = estimate_cost(model, cached, other, output, at=_normalize_dt(created_at))
    if cost:
        manual_ds += cost[0]
ds_model = next((m for m in r1w.models if "deepseek" in m.model_name.lower()), None)
assert ds_model is not None and abs(ds_model.cost_cny - manual_ds) < 1e-9, \
    f"聚合费用 {ds_model.cost_cny if ds_model else None} != 逐条合计 {manual_ds}"
api1w = report_to_api(r1w)
# grand 费用经 round(…,6) 四舍五入,容差放宽到 1e-5
assert abs(api1w["grand"]["cost_cny"] - sum((m["cost_cny"] or 0) for m in api1w["models"])) < 1e-5
print(f"[OK] 逐条精确计价: deepseek 聚合费用 ¥{manual_ds:.6f} 与逐条合计一致")

print("[OK] 全部完成")
