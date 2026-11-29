"""
数据统计 · 本地事件捕获数据库

当 AstrBot 主库 provider_stats 不可用或数据不完整时,
插件通过 on_agent_done 事件捕获把每次模型调用写入本表作为兜底数据源。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional


class LocalCaptureDB:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_sqlite()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _init_sqlite(self):
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS model_call_details (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform_id TEXT NOT NULL DEFAULT '',
                    session_id TEXT NOT NULL DEFAULT '',
                    model_name TEXT NOT NULL DEFAULT 'unknown',
                    provider_name TEXT NOT NULL DEFAULT 'unknown',
                    input_cached INTEGER NOT NULL DEFAULT 0,
                    input_other INTEGER NOT NULL DEFAULT 0,
                    output INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_mcd_time ON model_call_details(created_at)"
            )
            # provider 级直接调用捕获(补充数据流):每次 text_chat 一行
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS llm_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    channel TEXT NOT NULL DEFAULT 'unknown',
                    model_name TEXT NOT NULL DEFAULT 'unknown',
                    provider_id TEXT NOT NULL DEFAULT '',
                    input_cached INTEGER NOT NULL DEFAULT 0,
                    input_other INTEGER NOT NULL DEFAULT 0,
                    output INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_llm_calls_time ON llm_calls(created_at)"
            )
            conn.commit()
        finally:
            conn.close()

    def insert_detail(
        self,
        model_name: str,
        provider_name: str,
        input_cached: int,
        input_other: int,
        output: int,
        platform_id: str = "",
        session_id: str = "",
        created_at: Optional[datetime] = None,
    ):
        created_at = created_at or datetime.now(timezone.utc)
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO model_call_details(
                    platform_id, session_id, model_name, provider_name,
                    input_cached, input_other, output, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(platform_id or ""), str(session_id or ""),
                    str(model_name or "unknown"), str(provider_name or "unknown"),
                    int(input_cached or 0), int(input_other or 0), int(output or 0),
                    created_at.isoformat(timespec="seconds"),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def insert_llm_call(
        self,
        channel: str,
        model_name: str,
        provider_id: str,
        input_cached: int,
        input_other: int,
        output: int,
        created_at: Optional[datetime] = None,
    ) -> None:
        """记录一次 provider 调用(供补充数据流统计)"""
        created_at = created_at or datetime.now(timezone.utc)
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO llm_calls(
                    channel, model_name, provider_id,
                    input_cached, input_other, output, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(channel or "unknown"), str(model_name or "unknown")[:200],
                    str(provider_id or "")[:200], int(input_cached or 0),
                    int(input_other or 0), int(output or 0),
                    created_at.isoformat(timespec="seconds"),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def cleanup_old(self, retention_days: int = 365) -> int:
        """删除保留天数之前的明细(两张表),返回删除行数"""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(retention_days))))
        stamp = cutoff.isoformat(timespec="seconds")
        conn = self._connect()
        try:
            cur = conn.execute(
                "DELETE FROM model_call_details WHERE created_at < ?", (stamp,)
            )
            deleted = int(cur.rowcount or 0)
            try:
                cur = conn.execute("DELETE FROM llm_calls WHERE created_at < ?", (stamp,))
                deleted += int(cur.rowcount or 0)
            except Exception:
                pass
            conn.commit()
            return deleted
        finally:
            conn.close()

    def count(self) -> int:
        conn = self._connect()
        try:
            row = conn.execute("SELECT COUNT(*) FROM model_call_details").fetchone()
            return int(row[0] or 0)
        finally:
            conn.close()

    def count_llm_calls(self, since_hours: int = 24, channel: Optional[str] = None) -> int:
        """近 N 小时捕获的调用条数(可按 channel 过滤,诊断用)"""
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, int(since_hours)))
        conn = self._connect()
        try:
            if channel is None:
                row = conn.execute(
                    "SELECT COUNT(*) FROM llm_calls WHERE created_at >= ?",
                    (cutoff.isoformat(timespec="seconds"),),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM llm_calls WHERE created_at >= ? AND channel = ?",
                    (cutoff.isoformat(timespec="seconds"), str(channel)),
                ).fetchone()
            return int(row[0] or 0)
        finally:
            conn.close()

    def latest(self, limit: int = 5) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT model_name, provider_name, input_cached, input_other, output, created_at
                FROM model_call_details ORDER BY id DESC LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
            return [
                {
                    "model_name": r[0], "provider_name": r[1],
                    "input_cached": r[2], "input_other": r[3], "output": r[4],
                    "created_at": r[5],
                }
                for r in rows
            ]
        finally:
            conn.close()

    def close(self):
        """SQLite 短连接模式,无需特殊清理,占位以兼容插件生命周期"""
        return
