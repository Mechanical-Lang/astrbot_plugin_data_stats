"""数据统计 · provider 调用捕获(补充数据流)

AstrBot 只在「内部 agent 流水线」跑完时写一行 `provider_stats`(一次 agent 运行一行),
所以下面这些真实发生的 LLM 调用**不会进主库**,原来的统计也就看不到:

- 上下文压缩(LLM 摘要,`core/agent/context/compressor.py`)
- 图片描述 caption(每条带图消息一次,`builtin_stars/.../group_chat_context.py`、`core/astr_main_agent.py`)
- webchat 会话标题生成
- 知识库修复(`core/knowledge_base/kb_helper.py`)
- 插件自己发起的调用(`context.llm_generate` / `provider.text_chat`:TTS 风格导演、刷B站分析、绘图工坊等)

本模块在 provider 实例的 `text_chat` / `text_chat_stream` 上挂一个**只读观察器**:
调用成功后读 `LLMResponse.usage`,把 (模型, 提供商, token, 时间, 来源渠道) 记到本地
`llm_calls` 表。统计时只把 channel != "agent" 的行当作补充,避免与主库重复计数。

设计约束(别破坏):
1. 观察器**永不改变**原调用的入参、返回值和异常;内部全部 try/except,失败只写 debug 日志。
2. 用 contextvar 做嵌套去重:provider 内部再调 `self.text_chat` 时只记最外层一次。
3. 只依赖标准库 + astrbot.api.logger(import 失败时回退 logging),可离线 import,便于单测。
"""
from __future__ import annotations

import contextvars
import inspect
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable, Optional

try:  # 离线跑测试时没有 astrbot
    from astrbot.api import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger("data_stats.llm_capture")

_depth = contextvars.ContextVar("data_stats_capture_depth", default=0)
#: 当前协程是否处在 agent 运行里(on_agent_begin 置 True,on_agent_done 置 False)。
#: asyncio 的协程栈不会出现在 f_back 里,所以 agent 判定只能靠 contextvar。
_in_agent = contextvars.ContextVar("data_stats_in_agent", default=False)


def mark_agent_active(active: bool) -> None:
    """由插件在 on_agent_begin / on_agent_done 里调用。"""
    _in_agent.set(bool(active))

def _frame_list(limit: int = 40) -> list[tuple[str, str]]:
    """从当前调用栈取 (文件名, 函数名),由内向外。"""
    out: list[tuple[str, str]] = []
    frame = sys._getframe(1)
    while frame is not None and len(out) < limit:
        code = frame.f_code
        out.append((code.co_filename or "", code.co_name or ""))
        frame = frame.f_back
    return out


def _channel_from_frames(frames: list[tuple[str, str]]) -> str:
    """按调用栈判渠道;判不出返回空字符串(交给 agent contextvar / plugin 兜底)。

    两遍扫描:
    1. 只要栈里有插件帧 → `plugin:<名字>`。插件发起的调用(含用 SDK `tool_loop_agent`
       起的子 agent)都不写 provider_stats,算补充才对;插件在 agent 钩子里顺手调的也算。
    2. 有 agent runner 帧 → `agent`(主库已经按运行记账,不能重复算)。
    3. 再认 压缩 / 图片描述 / 标题 / 知识库 / 后台测试 这些核心模块。
    """
    plugin_name = ""
    runner_seen = False
    core_hit = ""
    for filename, funcname in frames:
        low = filename.replace("/", "\\").lower()
        func = (funcname or "").lower()
        if "llm_capture.py" in low or "\\core\\provider\\" in low:
            continue
        if not plugin_name and "\\plugins\\" in low:
            plugin_name = low.split("\\plugins\\", 1)[1].split("\\", 1)[0]
        if "tool_loop_agent_runner" in low:
            runner_seen = True
        if core_hit:
            continue
        if "compressor" in low and "agent\\context" in low:
            core_hit = "compress"
        elif "kb_helper" in low:
            core_hit = "kb"
        elif "group_chat_context" in low:
            core_hit = "caption"
        elif "astr_main_agent" in low:
            if "caption" in func:
                core_hit = "caption"
            elif "title" in func or "webchat" in func:
                core_hit = "title"
            else:
                core_hit = "main"
        elif "subagent" in low:
            core_hit = "subagent"
        elif "\\dashboard\\" in low:
            core_hit = "dashboard"

    if plugin_name:
        return f"plugin:{plugin_name}"
    if runner_seen:
        return "agent"
    return core_hit


def _usage_total(usage: Any) -> int:
    """TokenUsage 的总 token 数;字段缺失按 0 算,绝不抛异常。"""
    total = 0
    for name in ("input_cached", "input_other", "output"):
        try:
            total += int(getattr(usage, name, 0) or 0)
        except Exception:
            continue
    return total


def extract_usage(resp: Any) -> tuple[int, int, int]:
    """从 LLMResponse 取 (命中缓存, 未命中输入, 输出);取不到返回全 0。"""
    if resp is None:
        return 0, 0, 0

    usage = getattr(resp, "usage", None)
    if usage is not None:
        try:
            cached = int(getattr(usage, "input_cached", 0) or 0)
            other = int(getattr(usage, "input_other", 0) or 0)
            output = int(getattr(usage, "output", 0) or 0)
            if cached + other + output > 0:
                return max(0, cached), max(0, other), max(0, output)
        except Exception:
            pass

    cached = other = output = 0
    prompt = completion = 0
    raw = getattr(resp, "raw_completion", None)
    raw_usage = None
    if isinstance(raw, dict):
        raw_usage = raw.get("usage")
    elif raw is not None:
        raw_usage = getattr(raw, "usage", None)

    try:
        if isinstance(raw_usage, dict):
            prompt = int(raw_usage.get("prompt_tokens", 0) or 0)
            completion = int(raw_usage.get("completion_tokens", 0) or 0)
            details = raw_usage.get("prompt_tokens_details") or {}
            cached = int(details.get("cached_tokens", 0) or 0)
            if not cached and "cache_read_input_tokens" in raw_usage:  # Anthropic
                cached = int(raw_usage.get("cache_read_input_tokens", 0) or 0)
                # 写缓存(cache_creation)按输入价计费,算未命中更接近账单,不能算命中
                prompt += int(raw_usage.get("cache_creation_input_tokens", 0) or 0)
        elif raw_usage is not None:
            prompt = int(getattr(raw_usage, "prompt_tokens", 0) or 0)
            completion = int(getattr(raw_usage, "completion_tokens", 0) or 0)
            details = getattr(raw_usage, "prompt_tokens_details", None)
            if details is not None:
                cached = int(getattr(details, "cached_tokens", 0) or 0)
    except Exception:
        cached = 0

    if not cached:
        try:
            meta = None
            if isinstance(raw, dict):
                meta = raw.get("usageMetadata")
            elif raw is not None:
                meta = getattr(raw, "usage_metadata", None) or getattr(raw, "usageMetadata", None)
            if isinstance(meta, dict):
                prompt = int(meta.get("promptTokenCount", prompt) or prompt)
                completion = int(meta.get("candidatesTokenCount", completion) or completion)
                cached = int(meta.get("cachedContentTokenCount", 0) or 0)
        except Exception:
            cached = 0

    return max(0, cached), max(0, prompt - cached), max(0, completion)


class ProviderCallCapture:
    """把 provider 实例的 text_chat / text_chat_stream 包一层只读观察器。"""

    def __init__(self, plugin: Any):
        self.plugin = plugin
        self.db = getattr(plugin, "db", None)
        self.executor: Optional[ThreadPoolExecutor] = getattr(plugin, "_io_executor", None)
        self.installed = 0
        self.records = 0
        self.dropped = 0
        self._originals: list[tuple[Any, str, Any]] = []
        self._stopping = False
        self._manager_id: Optional[int] = None
        self._manager_originals: list[tuple[Any, str, Any]] = []

    # ------------------------------------------------------------------
    # 安装 / 卸载
    # ------------------------------------------------------------------
    def install(self, manager: Any = None) -> int:
        manager = manager if manager is not None else getattr(self.plugin.context, "provider_manager", None)
        if manager is None:
            logger.warning("[data_stats] 拿不到 provider_manager,直接调用捕获未生效")
            return self.installed
        # 先挂管理器钩子:插件重载时 provider 可能还在重建(inst_map 为空),
        # 等 provider 第一次被取用时再补挂,避免"0 个方法"永久失效(2026-10-27 14:46 踩过)。
        self._hook_manager(manager)
        inst_map = getattr(manager, "inst_map", None) or {}
        for provider_id, provider in list(inst_map.items()):
            self._wrap(provider, str(provider_id))
        if not self.installed:
            logger.warning(
                "[data_stats] 此刻没有 provider 实例可挂,已装管理器钩子,等 provider 首次访问时补挂"
            )
        else:
            logger.info(f"[data_stats] 直接调用捕获已挂载 {self.installed} 个 provider 方法")
        return self.installed

    def ensure(self) -> int:
        """每次查询/每条消息顺手自愈:管理器或实例被重建过就补挂一次。"""
        if self._stopping or self.db is None:
            return self.installed
        manager = getattr(self.plugin.context, "provider_manager", None)
        if manager is None:
            return self.installed
        if id(manager) != self._manager_id or self.installed == 0:
            try:
                return self.install(manager)
            except Exception as e:
                logger.debug(f"[data_stats] 补挂 provider 捕获失败: {e}")
        return self.installed

    def _hook_manager(self, manager: Any) -> None:
        """包住管理器取 provider 的三个入口,任何新实例被取用时自动挂上观察器。"""
        if self._manager_id == id(manager):
            return
        for name in ("get_provider_by_id", "get_using_provider", "get_using_provider_async"):
            original = getattr(manager, name, None)
            if not callable(original) or getattr(original, "_data_stats_wrapped", False):
                continue
            try:
                if inspect.iscoroutinefunction(original):
                    async def wrapped(*args, __o=original, **kwargs):
                        return self._wrap_result(await __o(*args, **kwargs))
                else:
                    def wrapped(*args, __o=original, **kwargs):
                        return self._wrap_result(__o(*args, **kwargs))
                wrapped._data_stats_wrapped = True  # type: ignore[attr-defined]
                setattr(manager, name, wrapped)
                self._manager_originals.append((manager, name, original))
            except Exception as e:  # pragma: no cover
                logger.debug(f"[data_stats] 挂管理器钩子 {name} 失败: {e}")
        self._manager_id = id(manager)

    def _wrap_result(self, result: Any) -> Any:
        """管理器取 provider 的返回值:是 provider 就顺手挂上观察器。"""
        try:
            if result is not None and hasattr(result, "text_chat"):
                cfg = getattr(result, "provider_config", None) or {}
                pid = str(cfg.get("id", "") or "unknown") if isinstance(cfg, dict) else "unknown"
                self._wrap(result, pid)
        except Exception:
            pass
        return result

    def uninstall(self) -> None:
        self._stopping = True
        for manager, name, original in self._manager_originals:
            try:
                setattr(manager, name, original)
            except Exception:
                pass
        self._manager_originals.clear()
        self._manager_id = None
        for provider, attr, original in self._originals:
            try:
                if original is None:
                    delattr(provider, attr)
                else:
                    setattr(provider, attr, original)
            except Exception:
                pass
        self._originals.clear()

    # ------------------------------------------------------------------
    # 包装
    # ------------------------------------------------------------------
    def _wrap(self, provider: Any, provider_id: str) -> None:
        for attr, is_stream in (("text_chat", False), ("text_chat_stream", True)):
            try:
                original = getattr(provider, attr, None)
            except Exception:
                continue
            if not callable(original) or getattr(original, "_data_stats_wrapped", False):
                continue
            # 流式方法必须是 async generator 才能安全包一层,否则原样放过
            if is_stream and not inspect.isasyncgenfunction(getattr(original, "__func__", original)):
                continue
            try:
                # 记下实例自己是否有同名属性:卸载时按原样恢复(没有就删掉)
                original_instance = provider.__dict__.get(attr)
                wrapped = (
                    self._make_stream_wrapper(original, provider, provider_id)
                    if is_stream
                    else self._make_wrapper(original, provider, provider_id)
                )
                setattr(provider, attr, wrapped)
                self._originals.append((provider, attr, original_instance))
                self.installed += 1
            except Exception as e:  # pragma: no cover
                logger.debug(f"[data_stats] 挂载 {provider_id}.{attr} 失败: {e}")

    def _make_wrapper(self, original: Callable, provider: Any, provider_id: str) -> Callable:
        async def wrapped(*args, **kwargs):
            depth = _depth.get()
            token = _depth.set(depth + 1)
            try:
                resp = await original(*args, **kwargs)
            finally:
                _depth.reset(token)
            if depth == 0:
                self._observe(provider, provider_id, resp)
            return resp

        wrapped._data_stats_wrapped = True  # type: ignore[attr-defined]
        return wrapped

    def _make_stream_wrapper(self, original: Callable, provider: Any, provider_id: str) -> Callable:
        async def wrapped(*args, **kwargs):
            depth = _depth.get()
            token = _depth.set(depth + 1)
            recorded = False
            try:
                async for chunk in original(*args, **kwargs):
                    # OpenAI/Gemini 等把 usage 放在最后一帧(is_chunk=False);
                    # 消费方(agent runner)拿到最后一帧后往往直接 aclose(),
                    # 生成器会在 yield 处收到 GeneratorExit —— 所以要在帧上就地记,
                    # 不能等循环自然结束(那时 finally 可能永不执行)。
                    usage = getattr(chunk, "usage", None)
                    if not recorded and usage is not None and _usage_total(usage) > 0:
                        recorded = True
                        if depth == 0:
                            self._observe(provider, provider_id, chunk)
                    yield chunk
            finally:
                _depth.reset(token)

        wrapped._data_stats_wrapped = True  # type: ignore[attr-defined]
        return wrapped

    # ------------------------------------------------------------------
    # 记录
    # ------------------------------------------------------------------
    def _observe(self, provider: Any, provider_id: str, resp: Any) -> None:
        if self._stopping or self.db is None or resp is None:
            return
        try:
            cached, other, output = extract_usage(resp)
            model = ""
            getter = getattr(provider, "get_model", None)
            if callable(getter):
                try:
                    model = str(getter() or "")
                except Exception:
                    model = ""
            model = model or str(getattr(provider, "model_name", "") or "unknown")
            channel = _channel_from_frames(_frame_list())
            if not channel:
                channel = "agent" if _in_agent.get() else "plugin"
            if cached + other + output <= 0:
                return
            created = datetime.now(timezone.utc)
            args = (channel, model[:200], provider_id[:200], cached, other, output, created)
            try:
                if self.executor is not None:
                    self.executor.submit(self._insert, *args)
                else:
                    self._insert(*args)
            except Exception as e:  # 线程池已关闭等情况
                self.dropped += 1
                logger.debug(f"[data_stats] 直接调用记录未落库({e})")
        except Exception as e:  # 绝不影响原调用
            logger.debug(f"[data_stats] 观察 provider 调用失败: {e}")

    def _insert(self, channel, model, provider_id, cached, other, output, created) -> None:
        try:
            self.db.insert_llm_call(
                channel=channel,
                model_name=model,
                provider_id=provider_id,
                input_cached=cached,
                input_other=other,
                output=output,
                created_at=created,
            )
            self.records += 1
        except Exception as e:
            self.dropped += 1
            logger.debug(f"[data_stats] 直接调用写入失败: {e}")
