"""
数据统计 · DeepSeek 余额查询

通过 DeepSeek 官方 GET /user/balance 接口查询账户实时余额,
用于与估算费用核对。仅依赖标准库。
"""
from __future__ import annotations

import json
import urllib.request
from typing import Optional

from astrbot.api import logger

_BALANCE_URL = "https://api.deepseek.com/user/balance"


def fetch_deepseek_balance(api_key: str, timeout: float = 10.0) -> Optional[dict]:
    """查询 DeepSeek 账户余额;失败返回 None,不会抛出异常"""
    if not api_key:
        return None
    req = urllib.request.Request(
        _BALANCE_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if not isinstance(data, dict):
            return None
        # 归一化:只保留可读字段
        infos = []
        for item in data.get("balance_infos") or []:
            if isinstance(item, dict) and item.get("currency"):
                infos.append({
                    "currency": str(item.get("currency")),
                    "total_balance": str(item.get("total_balance", "")),
                    "granted_balance": str(item.get("granted_balance", "")),
                    "topped_up_balance": str(item.get("topped_up_balance", "")),
                })
        return {
            "is_available": bool(data.get("is_available")),
            "balance_infos": infos,
        }
    except Exception as e:
        logger.debug(f"[data_stats] DeepSeek 余额查询失败: {e}")
        return None
