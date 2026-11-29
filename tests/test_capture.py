"""纯逻辑层回归:provider 调用捕获 + 补充数据流合并(不依赖 astrbot)。

跑法:
    python tests/test_capture.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

PLUGIN_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if "astrbot_plugin_data_stats" not in sys.modules:
    _pkg = types.ModuleType("astrbot_plugin_data_stats")
    _pkg.__path__ = [PLUGIN_DIR]
    sys.modules["astrbot_plugin_data_stats"] = _pkg

from astrbot_plugin_data_stats.core import llm_capture, stats  # noqa: E402
from astrbot_plugin_data_stats.core.database import LocalCaptureDB  # noqa: E402

PASS = 0


def ok(cond: bool, label: str) -> None:
    global PASS
    if not cond:
        print(f"[FAIL] {label}")
        raise SystemExit(1)
    PASS += 1
    print(f"[OK] {label}")


class _Usage:
    def __init__(self, cached=0, other=0, output=0):
        self.input_cached = cached
        self.input_other = other
        self.output = output


class _Resp:
    def __init__(self, usage=None, raw=None):
        self.usage = usage
        self.raw_completion = raw


def test_extract_usage():
    cached, other, output = llm_capture.extract_usage(_Resp(_Usage(100, 200, 300)))
    ok((cached, other, output) == (100, 200, 300), "usage 字段:现代 LLMResponse.usage")

    openai_raw = {"usage": {"prompt_tokens": 500, "completion_tokens": 50,
                            "prompt_tokens_details": {"cached_tokens": 400}}}
    ok(llm_capture.extract_usage(_Resp(None, openai_raw)) == (400, 100, 50),
       "raw_completion:OpenAI 缓存拆分")

    anthropic_raw = {"usage": {"prompt_tokens": 800, "completion_tokens": 20,
                               "cache_read_input_tokens": 600,
                               "cache_creation_input_tokens": 150}}
    cached, other, output = llm_capture.extract_usage(_Resp(None, anthropic_raw))
    ok((cached, other, output) == (600, 350, 20),
       "raw_completion:Anthropic 写缓存算未命中(不按命中价计费)")

    gemini_raw = {"usageMetadata": {"promptTokenCount": 300, "candidatesTokenCount": 30,
                                    "cachedContentTokenCount": 120}}
    ok(llm_capture.extract_usage(_Resp(None, gemini_raw)) == (120, 180, 30),
       "raw_completion:Gemini usageMetadata")

    ok(llm_capture.extract_usage(None) == (0, 0, 0), "空响应不炸")


def test_channel_detection():
    def frames(*items):
        return list(items)

    ok(llm_capture._channel_from_frames(frames(
        (r"C:\AstrBot\astrbot\core\provider\sources\openai_source.py", "text_chat"),
        (r"C:\AstrBot\astrbot\core\agent\runners\tool_loop_agent_runner.py", "_step"),
    )) == "agent", "渠道:agent 主循环")

    ok(llm_capture._channel_from_frames(frames(
        (r"C:\AstrBot\astrbot\core\agent\context\compressor.py", "__call__"),
    )) == "compress", "渠道:上下文压缩")

    ok(llm_capture._channel_from_frames(frames(
        (r"C:\AstrBot\astrbot\core\agent\runners\tool_loop_agent_runner.py", "_step"),
        (r"C:\AstrBot\data\plugins\astrbot_plugin_proactive_heartbeat\main.py", "run"),
    )) == "plugin:astrbot_plugin_proactive_heartbeat",
       "渠道:插件用 SDK 起的 agent(不写主库,必须算补充)")

    ok(llm_capture._channel_from_frames(frames(
        (r"C:\AstrBot\data\plugins\astrbot_plugin_mimo_tts_clone\core\style_director.py", "decide"),
        (r"C:\AstrBot\astrbot\core\star\context.py", "llm_generate"),
    )) == "plugin:astrbot_plugin_mimo_tts_clone", "渠道:插件直调(穿过 llm_generate 也能认出插件名)")

    ok(llm_capture._channel_from_frames(frames(
        (r"C:\AstrBot\astrbot\builtin_stars\astrbot\group_chat_context.py", "get_image_caption"),
    )) == "caption", "渠道:图片描述")

    ok(llm_capture._channel_from_frames(frames(
        (r"C:\AstrBot\astrbot\core\astr_main_agent.py", "_handle_webchat"),
    )) == "title", "渠道:webchat 标题")

    ok(stats.supplement_label("compress") == "上下文压缩", "展示名:压缩")
    ok(stats.supplement_label("plugin:astrbot_plugin_x") == "插件:astrbot_plugin_x",
       "展示名:插件渠道")


def test_db_roundtrip(tmpdir):
    db = LocalCaptureDB(os.path.join(tmpdir, "t.db"))
    db.insert_llm_call("agent", "deepseek-flash", "deepseek/flash", 10, 20, 30)
    db.insert_llm_call("compress", "deepseek-flash", "deepseek/flash", 1, 2, 3)
    db.insert_llm_call("caption", "deepseek-flash-vision-exp", "deepseek/vision", 4, 5, 6)
    ok(db.count_llm_calls(24) == 3, "本地库:插入 3 条并可计数")
    ok(db.count_llm_calls(24, "agent") == 1, "本地库:按 channel 过滤")
    deleted = db.cleanup_old(365)
    ok(deleted == 0, "本地库:保留期内的行不被清理")
    db.close()


def test_merge(tmpdir):
    path = os.path.join(tmpdir, "m.db")
    db = LocalCaptureDB(path)
    # agent 行必须被排除;其余按 (模型, 渠道) 聚合
    ts = datetime.now(timezone.utc) - timedelta(hours=2)
    db.insert_llm_call("agent", "deepseek-flash", "p", 1000, 1000, 100, created_at=ts)
    db.insert_llm_call("compress", "deepseek-flash", "p", 2000, 300, 200, created_at=ts)
    db.insert_llm_call("compress", "deepseek-flash", "p", 1000, 100, 50, created_at=ts)
    db.insert_llm_call("plugin:astrbot_plugin_x", "deepseek-flash", "p", 10, 20, 30, created_at=ts)
    db.close()

    report = stats.StatsReport(window_key="12h", window_label="过去 12 小时",
                               start_label="x", end_label="y", source="provider_stats",
                               granularity="hour")
    base = stats.ModelStat(model_name="deepseek-flash", provider_name="deepseek/flash",
                           call_count=5, input_cached=1000, input_other=100, output=50)
    report.models = [base]
    start, end, _l, _g = stats.rolling_window("12h")
    # 主库那部分的桶也要有对应数据,否则没法验证"合并后合计一致"
    report.buckets = stats.aggregate_rows([(ts, 1000, 100, 50)], "hour", start, end)

    before_total = report.grand.total
    stats.merge_direct_calls(report, path)
    after_total = report.grand.total

    extra = after_total - before_total
    ok(extra == 3650 + 60, f"合并:只并入非 agent 行(新增 {extra} tokens)")
    ok(sum(m.call_count for m in report.models) == 5 + 3, "合并:调用次数 = 主库 5 + 补充 3")
    names = [m.provider_name for m in report.models]
    ok("补充·上下文压缩" in names and "补充·插件:astrbot_plugin_x" in names, "合并:补充行带渠道名")
    ok(report.supplement.get("calls") == 3, "合并:supplement 记录补充条数")
    ok(report.supplement.get("tokens") == 3710, "合并:supplement 记录补充 token")
    ok(report.buckets and sum(b.total for b in report.buckets) == after_total,
       "合并:时段桶合计与总消耗一致(趋势图不丢数)")

    # 空表/不存在的表不许炸
    report2 = stats.StatsReport(window_key="1d", window_label="过去 1 天", granularity="hour")
    stats.merge_direct_calls(report2, os.path.join(tmpdir, "nope.db"))
    ok(report2.supplement == {}, "合并:没有捕获库时静默跳过")


class _FakeProvider:
    """最小 provider 假体:验证挂载/流式记录这条链路。"""

    def __init__(self, chunks):
        self._chunks = chunks

    def get_model(self):
        return "deepseek-flash"

    async def text_chat(self, **kwargs):
        return _Resp(_Usage(0, 30, 4))

    async def text_chat_stream(self, **kwargs):
        for c in self._chunks:
            yield c


def _make_main_db(path, moments):
    """造一个最小 provider_stats 库(只有 created_at/status),给 agent 去重测试用。"""
    import sqlite3 as _s

    conn = _s.connect(path)
    try:
        conn.execute("CREATE TABLE provider_stats(id INTEGER PRIMARY KEY, created_at TEXT, status TEXT)")
        for m in moments:
            conn.execute(
                "INSERT INTO provider_stats(created_at,status) VALUES(?,?)",
                (m.strftime("%Y-%m-%d %H:%M:%S"), "completed"),
            )
        conn.commit()
    finally:
        conn.close()


def test_agent_dedupe(tmpdir):
    now = datetime.now(timezone.utc)
    capture_db = os.path.join(tmpdir, "cap2.db")
    main_db = os.path.join(tmpdir, "main2.db")
    db = LocalCaptureDB(capture_db)
    matched = now - timedelta(minutes=30)
    unmatched = now - timedelta(hours=3)
    plugin_call = now - timedelta(hours=1)
    db.insert_llm_call("agent", "deepseek-flash", "p", 500, 100, 10, created_at=matched + timedelta(seconds=10))
    db.insert_llm_call("agent", "deepseek-flash", "p", 60000, 400, 5, created_at=unmatched)
    db.insert_llm_call("plugin:astrbot_plugin_proactive_heartbeat", "deepseek-flash", "p", 0, 900, 100,
                       created_at=plugin_call)
    db.close()
    _make_main_db(main_db, [matched])

    report = stats.StatsReport(window_key="12h", window_label="过去 12 小时",
                               start_label="x", end_label="y", source="provider_stats",
                               granularity="hour")
    report.models = [stats.ModelStat(model_name="deepseek-flash", provider_name="deepseek/flash",
                                     call_count=1, input_cached=500, input_other=100, output=10)]
    start, end, _l, _g = stats.rolling_window("12h")
    report.buckets = stats.aggregate_rows([(matched, 500, 100, 10)], "hour", start, end)

    stats.merge_direct_calls(report, capture_db, main_db)
    names = [m.provider_name for m in report.models]
    ok("补充·未入库agent" in names,
       "去重:离主库记录远的 agent 调用(心跳等 SDK 运行)要算进补充")
    ok(any(n.startswith("补充·插件:astrbot_plugin_proactive") for n in names),
       f"去重:插件调用照常算补充(实际 {names})")
    ok(report.supplement.get("calls") == 2, f"去重:贴主库的那条被排除(剩 {report.supplement.get('calls')} 条)")

    # 没有主库可比对时,agent 行一律不算(保守,防重复)
    report2 = stats.StatsReport(window_key="12h", window_label="过去 12 小时", granularity="hour",
                                source="provider_stats", models=[], buckets=[])
    stats.merge_direct_calls(report2, capture_db, "")
    ok(report2.supplement.get("calls") == 1, "去重:无主库时只并入插件行,agent 行不进补充")


def test_wrapper_end_to_end(tmpdir):
    path = os.path.join(tmpdir, "wrap.db")
    db = LocalCaptureDB(path)
    plugin = SimpleNamespace(
        db=db,
        _io_executor=None,
        context=SimpleNamespace(provider_manager=SimpleNamespace(inst_map={})),
    )
    prov = _FakeProvider([_Resp(_Usage(0, 0, 0)), _Resp(_Usage(10, 20, 30))])
    plugin.context.provider_manager.inst_map["deepseek/deepseek-flash"] = prov

    cap = llm_capture.ProviderCallCapture(plugin)
    ok(cap.install() == 2, "挂载:一个 provider 的 text_chat + text_chat_stream 都被包住")

    async def scenario():
        # 非流式:直接返回带 usage 的响应
        await prov.text_chat(prompt="x")
        # 流式:消费完(usage 在最后一帧)
        got = [c async for c in prov.text_chat_stream(prompt="y")]
        # 流式:只消费到有 usage 那帧就提前收手(模拟 agent runner 拿到最后一帧就 oclose)
        gen = prov.text_chat_stream(prompt="z")
        await gen.__anext__()
        await gen.__anext__()
        await gen.aclose()
        return got

    asyncio.run(scenario())
    rows = db.count_llm_calls(24)
    ok(rows == 3, f"挂载:三次调用各记一条(实际 {rows} 条)")
    cap.uninstall()
    ok(not hasattr(prov, "text_chat") or not getattr(prov.text_chat, "_data_stats_wrapped", False),
       "卸载:provider 方法已还原")

    # agent 上下文:栈里识别不出调用方时按 agent 记,避免把主循环算进"补充"
    llm_capture.mark_agent_active(True)
    cap2 = llm_capture.ProviderCallCapture(plugin)
    cap2.install()
    asyncio.run(prov.text_chat(prompt="agent-run"))
    cap2.uninstall()
    llm_capture.mark_agent_active(False)
    conn = __import__("sqlite3").connect(path)
    try:
        last = conn.execute(
            "SELECT channel FROM llm_calls ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    ok(last and last[0] == "agent", f"渠道:agent 标记优先于兜底 plugin(实际 {last})")
    db.close()


def main() -> int:
    test_extract_usage()
    test_channel_detection()
    with tempfile.TemporaryDirectory() as d:
        test_db_roundtrip(d)
        test_merge(d)
        test_wrapper_end_to_end(d)
        test_agent_dedupe(d)
    print(f"全部完成({PASS} 项)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
