"""
数据统计 · 配置模型
"""
from dataclasses import dataclass, field
from typing import Any, Dict, List


def _as_bool(value: Any, default: bool = True) -> bool:
    """容错解析布尔配置(兼容字符串 'true'/'false'/'0'/'1')"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _as_int(value: Any, default: int) -> int:
    """容错解析整数配置"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    """容错解析浮点配置"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass
class DataStatsConfig:
    """插件配置模型"""
    default_window: str = "1d"                     # 默认时间窗口:12h/1d/1w/2w/1m
    enable_event_capture: bool = True              # 是否启用事件捕获(兜底数据源)
    event_capture_platforms: List[str] = field(default_factory=lambda: ["aiocqhttp", "webchat"])
    retention_days: int = 365                      # 本地兜底数据保留天数
    max_model_rows: int = 30                       # 明细表格最多显示模型数(0=不限制)
    font_path: str = ""                            # 渲染中文字体路径,留空自动检测
    deepseek_api_key: str = ""                     # DeepSeek API Key(可选,用于查询真实余额)
    cost_adjust: float = 1.0                        # 费用修正系数(与平台账单核对后校准)
    capture_provider_calls: bool = False            # 捕获主库未记录的 LLM 调用(压缩/图片描述/标题/插件直调)
    cooldown_seconds: int = 5                       # 「数据统计」聊天指令冷却秒数(0=不冷却)

    @classmethod
    def from_dict(cls, config: Dict[str, Any]) -> "DataStatsConfig":
        platforms = config.get("event_capture_platforms", ["aiocqhttp", "webchat"])
        if isinstance(platforms, str):
            platforms = [x.strip() for x in platforms.split(",") if x.strip()]
        return cls(
            default_window=str(config.get("default_window", "1d") or "1d").strip() or "1d",
            enable_event_capture=_as_bool(config.get("enable_event_capture"), True),
            event_capture_platforms=list(platforms or ["aiocqhttp", "webchat"]),
            retention_days=_as_int(config.get("retention_days"), 365),
            max_model_rows=_as_int(config.get("max_model_rows"), 30),
            font_path=str(config.get("font_path", "") or "").strip(),
            deepseek_api_key=str(config.get("deepseek_api_key", "") or "").strip(),
            cost_adjust=_as_float(config.get("cost_adjust"), 1.0),
            capture_provider_calls=_as_bool(config.get("capture_provider_calls"), False),
            cooldown_seconds=_as_int(config.get("cooldown_seconds"), 5),
        )

    def validate(self) -> bool:
        if self.retention_days < 1:
            raise ValueError("数据保留天数不能小于 1 天")
        if self.max_model_rows < 0:
            raise ValueError("最大模型行数不能为负数")
        if self.cooldown_seconds < 0:
            raise ValueError("冷却秒数不能为负数")
        if self.default_window not in ("12h", "1d", "1w", "2w", "1m"):
            self.default_window = "1d"
        return True
