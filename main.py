"""
AstrBot 插件 · 数据统计 v1.1.8

功能:
- 支持切换统计时间窗口:12小时 / 1天 / 1周 / 2周 / 1月
- 统计全部模型 Token 总消耗与单个模型消耗量(命中缓存 / 未命中 / 输出 / 总消耗)
- 命中缓存、未命中、输出、总消耗以绿 / 橙 / 紫 / 蓝分色渲染
- 展示窗口内每个时段(小时/天)消耗了多少 Token
- 每次查询返回一张彩色明细表格图片

数据源:
1. AstrBot 主库 chat_request_stats(4.30 台账,原生对话与插件直调) + provider_stats(4.30 前历史),两表按时间拼接
2. 本地事件捕获表(兜底,on_agent_done 实时捕获)

作者: Mechanical_Lang
版本: 1.1.8
"""

import asyncio
import math
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Tuple

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_context import AstrAgentContext
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.star.filter.permission import PermissionType
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

from .models.config import DataStatsConfig
from .core.database import LocalCaptureDB
from .core.api import ApiHandler
from .core.stats import (
    StatsReport,
    _normalize_dt,
    main_db_has_ledger,
    merge_direct_calls,
    parse_window_arg,
    query_local_stats,
    query_provider_stats,
    rolling_window,
)
from .core.llm_capture import ProviderCallCapture, extract_usage, mark_agent_active
from .core.render import render_report, setup_chinese_font

# 兜底写库策略:主库 provider_stats 近 15 分钟内有 completed 记录时,认为主库在工作,
# 事件捕获不再重复写本地(避免双写);主库停写/查不到时自动恢复写兜底。
FALLBACK_GRACE_SECONDS = 900
FALLBACK_CHECK_INTERVAL = 60


@register(
    "astrbot_plugin_data_stats",
    "Mechanical_Lang",
    "统计全部模型 Token 消耗:支持 12小时/1天/1周/2周/1月 切换,命中缓存、未命中输入、输出与总消耗分色显示,返回明细表格",
    "1.1.8",
    "",
)
class DataStatsPlugin(Star):
    """数据统计插件主类"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.plugin_config = DataStatsConfig.from_dict(config or {})
        try:
            self.plugin_config.validate()
        except ValueError as e:
            logger.error(f"[data_stats] 配置校验失败: {e}")

        self._render_lock = asyncio.Lock()
        self._io_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="data_stats_io")
        self._stopping = False
        self._stats_cooldowns: dict[str, float] = {}  # 「数据统计」冷却:key=会话|发送者 → 上次出图时刻(monotonic)
        self._fallback_checked_at = 0.0            # 兜底写库状态上次检查时刻(monotonic)
        self._fallback_skip = False                # True=主库正在记账,本次不写兜底
        self._fallback_state: Optional[bool] = None  # 上次状态(用于状态变化时打日志)
        self._main_db_path: Optional[str] = None   # 主库路径缓存(探测一次,失败可重探)
        self._main_db_probed = False

        # 数据目录
        try:
            self.data_dir = Path(StarTools.get_data_dir())
        except Exception:
            self.data_dir = Path(get_astrbot_data_path()) / "plugin_data" / "astrbot_plugin_data_stats"
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # 本地兜底库
        self.db = LocalCaptureDB(self.data_dir / "data_stats.db")

        # 网页仪表盘 API
        self.api_handler = ApiHandler(self)

        # provider 级直接调用捕获(补充数据流):默认关,配置打开后才挂载
        self.capture: Optional[ProviderCallCapture] = (
            ProviderCallCapture(self) if self.plugin_config.capture_provider_calls else None
        )

    async def initialize(self):
        """插件激活初始化"""
        # 注册网页仪表盘 API 路由
        try:
            self.api_handler.register_apis()
        except Exception as e:
            logger.warning(f"[data_stats] 注册页面 API 失败: {e}")

        try:
            deleted = await asyncio.get_running_loop().run_in_executor(
                None, self.db.cleanup_old, self.plugin_config.retention_days
            )
            if deleted:
                logger.info(f"[data_stats] 启动清理本地兜底数据 {deleted} 行")
        except Exception as e:
            logger.warning(f"[data_stats] 启动清理失败: {e}")

        # 启动时先算一次兜底写库策略,便于在日志里确认当前处于"暂停"还是"恢复"
        try:
            skip_fallback = await asyncio.get_running_loop().run_in_executor(
                None, self._main_db_recording_recently
            )
            logger.info(
                "[data_stats] 兜底写库:%s"
                % ("暂停(主库正在记账)" if skip_fallback else "写(主库近 15 分钟无记录或不可用)")
            )
        except Exception as e:
            logger.debug(f"[data_stats] 兜底写库策略检查失败: {e}")

        # 挂载 provider 级捕获(补充压缩/图片描述/标题/插件直调等数据流)
        if self.capture is not None:
            try:
                mount = await asyncio.get_running_loop().run_in_executor(
                    None, self.capture.install
                )
                logger.info(f"[data_stats] 直接调用捕获已生效({mount} 个 provider 方法)")
            except Exception as e:
                logger.warning(f"[data_stats] 直接调用捕获挂载失败,统计退回主库口径: {e}")

    async def terminate(self):
        """插件卸载"""
        self._stopping = True
        if self.capture is not None:
            try:
                self.capture.uninstall()
            except Exception:
                pass
        try:
            self._io_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        self.db.close()

    # ------------------------------------------------------------------
    # 主库路径解析
    # ------------------------------------------------------------------
    def _resolve_main_db_path(self) -> str:
        """解析 AstrBot 主数据库路径(结果缓存,探测一次)"""
        if self._main_db_probed:
            return self._main_db_path or ""

        def normalize(path: Any) -> str:
            text = str(path or "").strip()
            for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
                if text.startswith(prefix):
                    text = text.replace(prefix, "", 1)
                    break
            return text

        def has_provider_stats(path: str) -> bool:
            if not path or not os.path.exists(path) or os.path.getsize(path) <= 0:
                return False
            try:
                conn = sqlite3.connect(path, timeout=5)
                try:
                    row = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table'"
                        " AND name IN ('provider_stats','chat_request_stats')"
                    ).fetchone()
                    return bool(row)
                finally:
                    conn.close()
            except Exception:
                return False

        best_path = ""
        try:
            cfg = self.context.astrbot_config
            if cfg:
                # database 是主配置的顶层键;AstrBotConfig 实现了 get()
                db_url = None
                getter = getattr(cfg, "get", None)
                if callable(getter):
                    try:
                        db_url = getter("database", {}).get("url")
                    except Exception:
                        db_url = None
                if db_url:
                    path = normalize(db_url)
                    if has_provider_stats(path):
                        best_path = path
        except Exception:
            pass

        if not best_path:
            parent = Path(get_astrbot_data_path())
            for c in (parent / "data_v4.db", parent / "data.db",
                      parent / "data" / "data_v4.db", parent / "data" / "data.db"):
                path = str(c.resolve())
                if has_provider_stats(path):
                    best_path = path
                    break

        self._main_db_path = best_path
        self._main_db_probed = True
        return best_path

    def _main_db_recording_recently(self) -> bool:
        """主库 provider_stats 近 15 分钟是否有 completed 记录(=主库正在记账)

        结果缓存 60 秒,避免每次回复都去查主库;主库停写或不可用时返回 False,
        事件捕获据此决定是否写本地兜底,避免"主库明明记了还重复写一遍"。
        """
        now = time.monotonic()
        if self._fallback_state is not None and now - self._fallback_checked_at < FALLBACK_CHECK_INTERVAL:
            return self._fallback_skip

        recent = False
        main_path = self._resolve_main_db_path()
        if main_path:
            try:
                conn = sqlite3.connect(main_path, timeout=5)
                try:
                    # 4.30.0 起原生对话写 chat_request_stats,provider_stats 只剩历史
                    candidates = []
                    for table in ("chat_request_stats", "provider_stats"):
                        try:
                            row = conn.execute(
                                f"SELECT MAX(created_at) FROM {table} WHERE status='completed'"
                            ).fetchone()
                            if row and row[0]:
                                candidates.append(row[0])
                        except sqlite3.Error:
                            continue
                finally:
                    conn.close()
                stamps = [
                    _normalize_dt(v) for v in candidates if _normalize_dt(v) is not None
                ]
                last_dt = max(stamps) if stamps else None
                if last_dt is not None:
                    age = (datetime.now(timezone.utc) - last_dt).total_seconds()
                    recent = age < FALLBACK_GRACE_SECONDS
            except Exception:
                recent = False

        if self._fallback_state is not None and recent != self._fallback_state:
            logger.info(
                "[data_stats] 兜底写库%s"
                % ("暂停(主库正在记账)" if recent else "恢复(主库近 15 分钟无记录或不可用)")
            )
        self._fallback_state = recent
        self._fallback_skip = recent
        self._fallback_checked_at = now
        return recent

    # ------------------------------------------------------------------
    # 查询与渲染
    # ------------------------------------------------------------------
    async def _query_report(self, window_key: str) -> StatsReport:
        """优先主库(chat_request_stats 台账 + provider_stats 历史),不可用则回退本地事件捕获;开启捕获时并入直接调用"""
        def try_provider():
            main_path = self._resolve_main_db_path()
            if not main_path:
                return None
            try:
                return query_provider_stats(main_path, window_key)
            except Exception as e:
                logger.debug(f"[data_stats] provider_stats 查询失败,回退本地捕获: {e}")
                # 主库可能尚未初始化/路径有变,允许下次重新探测
                self._main_db_probed = False
                return None

        def try_local():
            return query_local_stats(str(self.data_dir / "data_stats.db"), window_key)

        def query_base():
            report = try_provider()
            return report if report is not None else try_local()

        if self.capture is not None:
            try:
                self.capture.ensure()
            except Exception:
                pass

        report = await asyncio.get_running_loop().run_in_executor(None, query_base)

        # 补充数据流:压缩 / 图片描述 / 会话标题 / 知识库 / 插件直调(agent 主循环不算,避免重复)
        # 4.30.0 的 chat_request_stats 已覆盖插件直调(带 plugin_id),再并补充会重复计数 → 跳过
        if self.capture is not None and not main_db_has_ledger(self._main_db_path or ""):
            try:
                report = await asyncio.get_running_loop().run_in_executor(
                    None, merge_direct_calls, report,
                    str(self.data_dir / "data_stats.db"), self._main_db_path or "",
                )
            except Exception as e:
                logger.debug(f"[data_stats] 合并直接调用失败(统计退回主库口径): {e}")
        return report

    def _render_fallback_text(self, report: StatsReport) -> str:
        """matplotlib 不可用时的纯文本兜底表格"""
        grand = report.grand
        lines = [
            f"数据统计 · {report.window_label}",
            f"统计区间:{report.start_label} ~ {report.end_label}",
            f"全部模型总消耗:{grand.total:,} Token | 命中缓存:{grand.input_cached:,} | 未命中:{grand.miss:,} | 调用:{grand.call_count:,} 次",
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            "模型 | 提供商 | 次数 | 命中缓存 | 未命中输入 | 输出 | 总消耗",
        ]
        max_rows = self.plugin_config.max_model_rows
        models = report.models if max_rows <= 0 else report.models[:max_rows]
        for m in models:
            lines.append(
                f"{m.model_name[:22]} | {m.provider_name[:16]} | {m.call_count} | "
                f"{m.input_cached:,} | {m.input_other:,} | {m.output:,} | {m.total:,}"
            )
        lines.append("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        lines.append("各时段消耗:")
        for b in report.buckets:
            lines.append(f"  {b.label}:{b.total:,} Token(命中 {b.input_cached:,} / 未命中 {b.input_other:,} / 输出 {b.output:,})")
        lines.append("(提示:安装 matplotlib 后可获得分色图表)")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 聊天指令
    # ------------------------------------------------------------------
    @filter.command("数据统计")
    async def data_stats(self, event: AstrMessageEvent):
        """数据统计 [12小时|1天|1周|2周|1月|模式]"""
        args = event.message_str.strip().split()
        sub = args[1].strip() if len(args) >= 2 else ""

        if sub == "模式":
            yield event.plain_result("查看运行状态请发送「数据统计模式」(需管理员权限)")
            return

        # 冷却:同一个会话里的同一个人 N 秒内重复触发,直接回提示,不重复查询与渲染
        cooldown = max(0, int(getattr(self.plugin_config, "cooldown_seconds", 5) or 0))
        if cooldown:
            try:
                sender = str(event.get_sender_id() or "")
            except Exception:
                sender = ""
            cd_key = f"{getattr(event, 'unified_msg_origin', '')}|{sender}"
            now = time.monotonic()
            last = self._stats_cooldowns.get(cd_key, 0.0)
            elapsed = now - last
            if last and elapsed < cooldown:
                yield event.plain_result(
                    f"数据统计 {cooldown} 秒冷却中,请 {math.ceil(cooldown - elapsed)} 秒后再试"
                )
                return
            self._stats_cooldowns[cd_key] = now
            # 定期清理过期键,避免长期运行字典无限增长
            if len(self._stats_cooldowns) > 1000:
                expire = now - cooldown * 4
                for key in [k for k, ts in self._stats_cooldowns.items() if ts < expire]:
                    self._stats_cooldowns.pop(key, None)

        window_key = parse_window_arg(sub) or self.plugin_config.default_window
        _start, _end, label, _gran = rolling_window(window_key)

        try:
            report = await self._query_report(window_key)
        except Exception as e:
            logger.error(f"[data_stats] 统计查询失败: {e}", exc_info=True)
            yield event.plain_result(f"数据统计查询失败:{e}")
            return

        if not report.models:
            yield event.plain_result(
                f"数据统计 · {label}\n"
                f"统计区间:{report.start_label} ~ {report.end_label}\n"
                "暂无数据。请确认统计窗口内已发生模型调用,或等待片刻后重试。"
            )
            return

        out_path = self.data_dir / f"stats_{window_key}_{int(time.time() * 1000)}_{os.urandom(4).hex()}.png"
        try:
            # 串行化 matplotlib 渲染(非线程安全),并在线程池执行避免阻塞事件循环
            async with self._render_lock:
                await asyncio.get_running_loop().run_in_executor(
                    None, render_report, report, str(out_path),
                    self.plugin_config.font_path, self.plugin_config.max_model_rows,
                )
        except Exception as e:
            logger.error(f"[data_stats] 图表渲染失败,回退文本表格: {e}", exc_info=True)
            yield event.plain_result(self._render_fallback_text(report))
            return

        # 清理旧渲染图片:仅删除 2 分钟前生成的旧图,最多保留 10 张,避免误删尚未发送的图
        try:
            cutoff = time.time() - 120
            old = sorted(
                (p for p in self.data_dir.glob("stats_*.png") if p.stat().st_mtime < cutoff),
                key=lambda p: p.stat().st_mtime, reverse=True,
            )
            for p in old[10:]:
                p.unlink(missing_ok=True)
        except Exception:
            pass

        yield event.image_result(str(out_path))

    @filter.command("数据统计模式")
    @filter.permission_type(PermissionType.ADMIN)
    async def data_stats_mode(self, event: AstrMessageEvent):
        """数据统计模式:查看数据源与运行状态(管理员)"""
        def diag():
            main_path = self._resolve_main_db_path()
            provider_ok = bool(main_path)
            provider_count = 0
            ledger_count = 0
            if main_path:
                try:
                    conn = sqlite3.connect(main_path, timeout=5)
                    try:
                        row = conn.execute("SELECT COUNT(*) FROM provider_stats").fetchone()
                        provider_count = int(row[0] or 0)
                        row = conn.execute(
                            "SELECT COUNT(*) FROM chat_request_stats"
                        ).fetchone()
                        ledger_count = int(row[0] or 0)
                    finally:
                        conn.close()
                except Exception:
                    pass
            local_count = self.db.count()
            try:
                font_name = setup_chinese_font(self.plugin_config.font_path)
            except Exception:
                font_name = "matplotlib 未安装(图片不可用,将输出文本表格)"
            hook_agent = hook_direct = 0
            try:
                hook_agent = self.db.count_llm_calls(24, "agent")
                hook_direct = self.db.count_llm_calls(24) - hook_agent
            except Exception:
                pass
            return (main_path, provider_ok, provider_count, ledger_count, local_count,
                    font_name, hook_agent, hook_direct)

        # 诊断含 SQLite IO 与字体扫描,整体放入线程池避免阻塞事件循环
        (main_path, provider_ok, provider_count, ledger_count, local_count, font_name,
         hook_agent, hook_direct) = await asyncio.get_running_loop().run_in_executor(None, diag)

        lines = [
            "数据统计 · 当前模式",
            f"默认窗口:{self.plugin_config.default_window}(12小时/1天/1周/2周/1月)",
            f"主库 provider_stats:{'可用' if provider_ok else '不可用'}(记录 {provider_count} 条,4.30 前历史)",
            f"主库 chat_request_stats:{ledger_count} 条(4.30+ 请求台账)" if ledger_count else "主库 chat_request_stats:无(当前 AstrBot 未使用台账或版本较早)",
            f"主库路径:{main_path or '未找到'}",
            f"事件捕获:{'开启' if self.plugin_config.enable_event_capture else '关闭'}",
            f"事件捕获平台:{', '.join(self.plugin_config.event_capture_platforms)}",
            f"兜底写入:{'暂停(主库近 15 分钟有记录)' if self._main_db_recording_recently() else '启用(主库停写或不可用)'}",
            f"本地兜底库记录:{local_count} 条,保留 {self.plugin_config.retention_days} 天",
            f"中文字体:{font_name or '未找到(表格中文可能显示为方块,可在配置中指定 font_path)'}",
        ]
        if local_count:
            lines.append("最近捕获:")
            for r in self.db.latest(5):
                lines.append(f"  - {r['model_name']} / {r['provider_name']}:"
                             f"命中 {r['input_cached']:,} 未命中 {r['input_other']:,} 输出 {r['output']:,}({r['created_at']})")
        if self.capture is not None:
            lines += [
                f"直接调用捕获:开启(挂载 {self.capture.installed} 个 provider 方法,累计记录 {self.capture.records} 条,丢弃 {self.capture.dropped} 条)",
                f"近 24h:钩子 agent 调用 {hook_agent} 次(主库 {provider_count} 条是全部历史,仅作健康对照)",
                f"近 24h:补充调用 {hook_direct} 次 —— 压缩/图片描述/会话标题/知识库/插件直调",
                "补充口径:agent 主循环不计入补充(主库已计),只补主库看不到的调用;明细看仪表盘「补充·xxx」行",
            ]
        else:
            lines.append("直接调用捕获:关闭(打开 capture_provider_calls 才会记录压缩/图片描述/标题/插件直调)")
        yield event.plain_result("\n".join(lines))

    # ------------------------------------------------------------------
    # agent 上下文标记(供 provider 捕获判渠道)
    # ------------------------------------------------------------------
    @filter.on_agent_begin()
    async def mark_agent_start(self, event: AstrMessageEvent, run_context: Any = None) -> None:
        """agent 开始:后续 provider 调用记为 agent 主循环(不计入补充,避免与主库重复)"""
        if self.capture is not None:
            mark_agent_active(True)

    # ------------------------------------------------------------------
    # 事件捕获(兜底数据源)
    # ------------------------------------------------------------------
    @filter.on_agent_done()
    async def capture_bot_response(
        self,
        event: AstrMessageEvent,
        run_context: "ContextWrapper[AstrAgentContext]",
        response: LLMResponse,
    ):
        if self.capture is not None:
            mark_agent_active(False)
            try:
                self.capture.ensure()
            except Exception:
                pass
        if not self.plugin_config.enable_event_capture:
            return
        if not response or getattr(response, "role", None) != "assistant":
            return

        # 平台过滤:配置了平台列表时,仅捕获列表内的平台
        event_platform = str(getattr(event, "platform_id", "") or "")
        if event_platform and self.plugin_config.event_capture_platforms \
                and event_platform not in self.plugin_config.event_capture_platforms:
            return

        cached, other, output = self._extract_token_usage(response)
        if cached + other + output <= 0:
            return  # 无 token 数据不落库,避免噪音

        # 模型信息提取含主库反查(SQLite IO),放到线程池执行避免阻塞事件循环
        try:
            model_name, provider_name = await asyncio.get_running_loop().run_in_executor(
                self._io_executor, self._extract_model_info, response, run_context, event
            )
        except Exception as e:
            logger.debug(f"[data_stats] 模型信息提取失败: {e}")
            model_name, provider_name = "unknown", "unknown"

        def do_insert():
            # 主库正在记账时不重复写本地(DS-4);主库停写/不可用则照常写兜底
            if self._main_db_recording_recently():
                return
            self.db.insert_detail(
                model_name=model_name,
                provider_name=provider_name,
                input_cached=cached,
                input_other=other,
                output=output,
                platform_id=str(getattr(event, "platform_id", "") or ""),
                session_id=str(getattr(event, "session_id", "") or ""),
            )

        def _log_error(fut):
            try:
                fut.result()
            except Exception as e:
                logger.debug(f"[data_stats] 事件捕获落库失败: {e}")

        # 写库提交到线程池异步执行;SQLite busy_timeout 兜底并发写
        try:
            fut = self._io_executor.submit(do_insert)
            fut.add_done_callback(_log_error)
        except Exception as e:
            logger.debug(f"[data_stats] 事件捕获提交失败: {e}")

    def _extract_token_usage(self, response: LLMResponse) -> Tuple[int, int, int]:
        """提取 (命中缓存, 未命中输入, 输出),尽力兼容多 provider 格式

        优先走 core/llm_capture.extract_usage(读 AstrBot 4.x 的 LLMResponse.usage),
        取不到时再退回下面这套 raw_completion 解析(老 provider / 第三方适配器)。
        """
        try:
            fast = extract_usage(response)
            if sum(fast) > 0:
                return fast
        except Exception:
            pass
        cached = other = output = 0
        prompt = completion = 0
        try:
            usage = getattr(response, "token_usage", None)
            if usage:
                prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
                completion = int(getattr(usage, "completion_tokens", 0) or 0)
        except Exception:
            pass

        raw = getattr(response, "raw_completion", None)
        raw_usage = None
        if isinstance(raw, dict):
            raw_usage = raw.get("usage")
        elif raw is not None:
            raw_usage = getattr(raw, "usage", None)

        if raw_usage is not None:
            try:
                # OpenAI 风格
                if isinstance(raw_usage, dict):
                    prompt = int(raw_usage.get("prompt_tokens", prompt) or prompt)
                    completion = int(raw_usage.get("completion_tokens", completion) or completion)
                    details = raw_usage.get("prompt_tokens_details") or {}
                    cached = int(details.get("cached_tokens", 0) or 0)
                    if not cached and "cache_read_input_tokens" in raw_usage:  # Anthropic
                        cached = int(raw_usage.get("cache_read_input_tokens", 0) or 0)
                        cached += int(raw_usage.get("cache_creation_input_tokens", 0) or 0)
                else:
                    prompt = int(getattr(raw_usage, "prompt_tokens", prompt) or prompt)
                    completion = int(getattr(raw_usage, "completion_tokens", completion) or completion)
                    details = getattr(raw_usage, "prompt_tokens_details", None)
                    if details:
                        cached = int(getattr(details, "cached_tokens", 0) or 0)
            except Exception:
                cached = 0

        # Gemini 风格 usageMetadata
        if not cached:
            try:
                meta = None
                if isinstance(raw, dict):
                    meta = raw.get("usageMetadata")
                elif raw is not None:
                    meta = getattr(raw, "usage_metadata", None) or getattr(raw, "usageMetadata", None)
                if meta is not None:
                    if isinstance(meta, dict):
                        prompt = int(meta.get("promptTokenCount", prompt) or prompt)
                        completion = int(meta.get("candidatesTokenCount", completion) or completion)
                        cached = int(meta.get("cachedContentTokenCount", 0) or 0)
                    else:
                        prompt = int(getattr(meta, "prompt_token_count", prompt) or prompt)
                        completion = int(getattr(meta, "candidates_token_count", completion) or completion)
                        cached = int(getattr(meta, "cached_content_token_count", 0) or 0)
            except Exception:
                cached = 0

        other = max(0, prompt - cached)
        output = max(0, completion)
        return cached, other, output

    def _extract_model_info(
        self, response: LLMResponse, run_context: Any, event: AstrMessageEvent
    ) -> Tuple[str, str]:
        """尽力提取 (model_name, provider_name)"""
        model_keys = ("model", "model_name", "model_id", "llm_model", "deployment", "engine")
        provider_keys = ("provider", "provider_name", "provider_id", "provider_type", "platform")

        def pick(obj: Any, keys: Tuple[str, ...]) -> str:
            queue = [obj]
            seen = set()
            while queue:
                cur = queue.pop(0)
                if cur is None:
                    continue
                if id(cur) in seen:
                    continue
                seen.add(id(cur))
                for k in keys:
                    try:
                        v = getattr(cur, k, None)
                    except Exception:
                        v = None
                    if v and not isinstance(v, (dict, list, tuple, set)):
                        text = str(v).strip()
                        if text:
                            return text
                for child_key in ("raw_completion", "metadata", "meta", "raw", "extra",
                                  "response", "provider", "llm", "context", "request", "req"):
                    try:
                        child = getattr(cur, child_key, None)
                    except Exception:
                        child = None
                    if child is not None and not isinstance(child, (str, int, float, bool)):
                        queue.append(child)
            return ""

        model_name = pick(response, model_keys) or pick(run_context, model_keys)
        provider_name = pick(response, provider_keys) or pick(run_context, provider_keys)

        raw = getattr(response, "raw_completion", None)
        if not model_name:
            try:
                if isinstance(raw, dict):
                    model_name = str(raw.get("model") or "")
                else:
                    model_name = str(getattr(raw, "model", "") or "")
            except Exception:
                pass

        # 通过 umo 反查主库(4.30 台账优先,其次 provider_stats 历史),信息最可靠
        if not model_name or not provider_name:
            try:
                umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
                main_path = self._resolve_main_db_path()
                if umo and main_path:
                    conn = sqlite3.connect(main_path, timeout=5)
                    try:
                        row = None
                        for table in ("chat_request_stats", "provider_stats"):
                            try:
                                row = conn.execute(
                                    f"SELECT provider_model, provider_id FROM {table} "
                                    "WHERE umo=? AND status='completed' ORDER BY id DESC LIMIT 1",
                                    (umo,),
                                ).fetchone()
                            except sqlite3.OperationalError:
                                row = None
                            if row:
                                break
                    finally:
                        conn.close()
                    if row:
                        if not model_name:
                            model_name = str(row[0] or "")
                        if not provider_name:
                            provider_name = str(row[1] or "")
            except Exception:
                pass

        return str(model_name or "unknown")[:120], str(provider_name or "unknown")[:100]

