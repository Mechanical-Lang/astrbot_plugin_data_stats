"""线上数据核对(只读):比对 provider_stats 直接 SQL 聚合 与 插件 API 返回。

用法(用 AstrBot venv 的 python,避免编码/依赖问题):
    python tests/check_live.py

可选:设置环境变量 DS_TOKEN=<WebUI JWT> 时,额外请求插件 API 并逐项比对。
JWT 可用 WebUI 登录后的 Authorization 头。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

CST = ZoneInfo("Asia/Shanghai")
ASTRBOT = os.environ.get("ASTRBOT_HOME", "") or os.getcwd()
MAIN_DB = os.path.join(ASTRBOT, "data", "data_v4.db")
API = os.environ.get("ASTRBOT_WEBUI", "http://127.0.0.1:6185") + "/api/plug/astrbot_plugin_data_stats/page/stats?window={}"

DELTAS = {"12h": timedelta(hours=12), "1d": timedelta(days=1),
          "1w": timedelta(days=7), "2w": timedelta(days=14), "1m": timedelta(days=30)}


def sql_totals(window: str) -> tuple:
    now = datetime.now(CST)
    start = now - DELTAS[window]
    conn = sqlite3.connect(f"file:{MAIN_DB}?mode=ro", uri=True, timeout=10)
    try:
        return conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(token_input_cached),0),"
            " COALESCE(SUM(token_input_other),0), COALESCE(SUM(token_output),0)"
            " FROM provider_stats WHERE status='completed'"
            " AND replace(COALESCE(created_at,''),'T',' ') >= ?"
            " AND replace(COALESCE(created_at,''),'T',' ') < ?",
            (start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
             now.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
        ).fetchone()
    finally:
        conn.close()


def api_totals(window: str, token: str) -> tuple:
    req = urllib.request.Request(API.format(window), headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        d = json.loads(resp.read().decode("utf-8"))
    g = d.get("grand") or {}
    return (d.get("source"), g.get("call_count"), g.get("input_cached"),
            g.get("input_other"), g.get("output"), g.get("cost_cny"),
            d.get("supplement") or {})


def main() -> int:
    token = os.environ.get("DS_TOKEN", "").strip()
    bad = 0
    for window in ("12h", "1d", "1w"):
        calls, cached, other, out = sql_totals(window)
        line = f"{window:>3}  SQL: 调用 {calls:>5}  命中 {cached:>10,}  未命中 {other:>9,}  输出 {out:>7,}  总 {cached + other + out:>11,}"
        if token:
            src, a_calls, a_cached, a_other, a_out, cost, sup = api_totals(window, token)
            # API 现在会并进"直接调用补充"(见 core/stats.py merge_direct_calls),
            # 对账必须先把补充部分减掉,剩下的才是主库口径。
            sup_calls = int(sup.get("calls") or 0)
            sup_tokens = int(sup.get("tokens") or 0)
            base_calls = a_calls - sup_calls
            base_total = (a_cached + a_other + a_out) - sup_tokens
            if sup_calls:
                same = (calls == base_calls) and (cached + other + out == base_total)
            else:
                same = (calls, cached, other, out) == (a_calls, a_cached, a_other, a_out)
            bad += 0 if same else 1
            line += (f"\n      API: 来源 {src}  调用 {a_calls:>5}  命中 {a_cached:>10,}"
                     f"  未命中 {a_other:>9,}  输出 {a_out:>7,}  费用 ¥{cost}"
                     f"  补充 {sup_calls} 次/{sup_tokens:,} tokens"
                     f"  → {'一致' if same else '不一致!'}")
        print(line)
    if not token:
        print("(未设置 DS_TOKEN:只输出 SQL 聚合,未比对 API)")
    print("全部一致" if bad == 0 else f"有 {bad} 个窗口不一致")
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
