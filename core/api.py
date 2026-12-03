"""
数据统计 · 网页仪表盘 API 路由处理器

通过 AstrBot register_web_api 注册插件页面接口,
前端 pages/stats/index.html 通过 bridge-sdk 调用。
"""
from __future__ import annotations

import asyncio
from typing import Any

from quart import jsonify, request as qreq
from astrbot.api import logger

from .stats import (
    WINDOWS,
    main_db_has_ledger,
    query_recent_sessions,
    report_to_api,
)
from .balance import fetch_deepseek_balance

# 合法窗口参数(与 stats.WINDOWS 单一来源)
_VALID_WINDOWS = tuple(WINDOWS.keys())


class ApiHandler:
    """网页仪表盘 API 路由处理器"""

    def __init__(self, plugin: Any):
        self.plugin = plugin

    def register_apis(self):
        self.plugin.context.register_web_api(
            "/astrbot_plugin_data_stats/page/stats",
            self._api_stats,
            ["GET"],
            "数据统计查询(模型 Token 消耗 / 缓存拆分 / 时段趋势)",
        )
        self.plugin.context.register_web_api(
            "/astrbot_plugin_data_stats/page/recent",
            self._api_recent,
            ["GET"],
            "最近对话消耗明细查询",
        )
        self.plugin.context.register_web_api(
            "/astrbot_plugin_data_stats/page/balance",
            self._api_balance,
            ["GET"],
            "DeepSeek 账户余额查询",
        )

    async def _api_stats(self):
        window = str(qreq.args.get("window", "") or "").strip()
        if window not in _VALID_WINDOWS:
            window = self.plugin.plugin_config.default_window
            if window not in _VALID_WINDOWS:
                window = "1d"
        try:
            report = await self.plugin._query_report(window)
            payload = report_to_api(report)
            adj = self._apply_cost_adjust(payload)
            payload["cost_adjust"] = adj
            return jsonify(payload)
        except Exception as e:
            logger.error(f"[data_stats] 页面接口 stats 失败: {e}", exc_info=True)
            return jsonify({
                "ok": False,
                "error": "查询失败,请查看 AstrBot 日志",
                "window": window,
                "models": [],
                "buckets": [],
            })

    def _apply_cost_adjust(self, payload: dict) -> float:
        """按配置的 cost_adjust 系数缩放费用估算(用于与平台账单校准),返回实际系数"""
        try:
            adj = float(getattr(self.plugin.plugin_config, "cost_adjust", 1.0) or 1.0)
        except Exception:
            adj = 1.0
        if adj == 1.0 or not payload.get("ok"):
            return adj
        for m in payload.get("models") or []:
            if m.get("cost_cny") is not None:
                m["cost_cny"] = m["cost_cny"] * adj
                m["cost_usd"] = (m.get("cost_usd") or 0) * adj
        g = payload.get("grand") or {}
        if g.get("cost_cny") is not None:
            g["cost_cny"] = g["cost_cny"] * adj
            g["cost_usd"] = (g.get("cost_usd") or 0) * adj
        return adj

    async def _api_recent(self):
        """最近对话消耗明细(最多 100 条,按时间倒序)"""
        limit = str(qreq.args.get("limit", "100") or "100").strip()
        try:
            limit = max(1, min(int(limit), 100))
        except ValueError:
            limit = 100

        def do_recent():
            main_path = self.plugin._resolve_main_db_path()
            if main_path:
                try:
                    src = (
                        "chat_request_stats+provider_stats"
                        if main_db_has_ledger(main_path)
                        else "provider_stats"
                    )
                    return src, query_recent_sessions(main_path, limit, source=src)
                except Exception as e:
                    logger.debug(f"[data_stats] 主库最近对话查询失败,回退本地: {e}")
            local_path = str(self.plugin.data_dir / "data_stats.db")
            return "local_capture", query_recent_sessions(local_path, limit, source="local_capture")

        try:
            source, rows = await asyncio.get_running_loop().run_in_executor(None, do_recent)
            try:
                adj = float(getattr(self.plugin.plugin_config, "cost_adjust", 1.0) or 1.0)
            except Exception:
                adj = 1.0
            if adj != 1.0:
                for r in rows:
                    if r.get("cost_cny") is not None:
                        r["cost_cny"] = r["cost_cny"] * adj
                        r["cost_usd"] = (r.get("cost_usd") or 0) * adj
            return jsonify({"ok": True, "source": source, "rows": rows, "cost_adjust": adj})
        except Exception as e:
            logger.error(f"[data_stats] 页面接口 recent 失败: {e}", exc_info=True)
            return jsonify({"ok": False, "error": "查询失败,请查看 AstrBot 日志", "source": "", "rows": []})

    async def _api_balance(self):
        """DeepSeek 账户余额(需配置 deepseek_api_key)"""
        api_key = getattr(self.plugin.plugin_config, "deepseek_api_key", "") or ""
        if not api_key:
            return jsonify({"ok": False, "error": "未配置 deepseek_api_key", "balance_infos": []})
        try:
            data = await asyncio.get_running_loop().run_in_executor(
                None, fetch_deepseek_balance, api_key
            )
            if not data:
                return jsonify({"ok": False, "error": "余额查询失败(检查 API Key 或网络)", "balance_infos": []})
            return jsonify({"ok": True, **data})
        except Exception as e:
            logger.error(f"[data_stats] 页面接口 balance 失败: {e}", exc_info=True)
            return jsonify({"ok": False, "error": "余额查询失败", "balance_infos": []})
