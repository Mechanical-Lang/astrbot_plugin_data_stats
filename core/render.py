"""
数据统计 · 渲染层(matplotlib,不依赖 astrbot)

将 StatsReport 渲染为一张 PNG 图片:
- 汇总卡片:全部模型总消耗 / 命中缓存 / 未命中输入 / 输出 / 调用次数
- 分模型明细表格:命中缓存(绿)、未命中输入(橙)、输出(紫)、总消耗(蓝)分色显示
- 时段堆叠条形图:展示窗口内每个时段(小时/天)的消耗构成
"""
from __future__ import annotations

import os
from typing import Optional

from .stats import StatsReport, ModelStat

# 颜色方案:命中缓存=绿,未命中输入=橙,输出=紫,总消耗=蓝
COLOR_CACHED = "#1e8e3e"     # 命中缓存(绿)
COLOR_OTHER = "#e8710a"      # 未命中输入(橙)
COLOR_OUTPUT = "#7d3c98"     # 输出(紫)
COLOR_TOTAL = "#1565c0"      # 总消耗(蓝)

# 表格单元格浅色背景
BG_CACHED = "#e6f4ea"
BG_OTHER = "#fdeedd"
BG_OUTPUT = "#f3e8f7"
BG_TOTAL = "#e3f0fb"
BG_HEAD = "#37474f"

_FONT_CANDIDATES = [
    # 用户显式指定
    # Windows
    "C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf", "C:/Windows/Fonts/simsun.ttc",
    "C:/Windows/Fonts/Deng.ttf", "C:/Windows/Fonts/msyhl.ttc",
    # Linux
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    # macOS
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
]

_registered_font_name: str = ""


def setup_chinese_font(font_path: str = "") -> str:
    """注册一个可用的中文字体,返回字体名;找不到返回空字符串"""
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import font_manager, pyplot as plt
    from matplotlib.font_manager import FontProperties

    global _registered_font_name
    if _registered_font_name:
        return _registered_font_name

    candidates: list[str] = []
    if font_path:
        candidates.append(font_path)
    candidates.extend(_FONT_CANDIDATES)

    for path in candidates:
        if not path or not os.path.exists(path):
            continue
        try:
            font_manager.fontManager.addfont(path)
            name = FontProperties(fname=path).get_name()
            plt.rcParams["font.sans-serif"] = [name] + list(plt.rcParams.get("font.sans-serif", []))
            plt.rcParams["axes.unicode_minus"] = False
            _registered_font_name = name
            return name
        except Exception:
            continue

    # 回退:扫描 matplotlib 已注册字体中带 CJK 的
    for f in font_manager.fontManager.ttflist:
        upper = f.name.upper()
        if any(k in upper for k in ("CJK", "YAHEI", "SIMHEI", "PINGFANG", "WQY", "NOTO", "HEITI", "SONG", "MICROSOFT")):
            plt.rcParams["font.sans-serif"] = [f.name] + list(plt.rcParams.get("font.sans-serif", []))
            plt.rcParams["axes.unicode_minus"] = False
            _registered_font_name = f.name
            return f.name
    return ""


def _fmt(n: int) -> str:
    return f"{int(n or 0):,}"


def _short(text: str, limit: int = 26) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def render_report(report: StatsReport, out_path: str, font_path: str = "", max_rows: int = 30) -> str:
    """
    渲染统计报告为 PNG 图片并保存,返回图片路径。
    max_rows <= 0 表示不限制行数。
    """
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import pyplot as plt

    setup_chinese_font(font_path)

    models = list(report.models)
    if max_rows and max_rows > 0 and len(models) > max_rows:
        models = models[:max_rows]
        truncated = len(report.models) - len(models)
    else:
        truncated = 0

    grand = report.grand
    n_rows = max(len(models), 1)

    # 动态画布高度:标题 + 汇总 + 表格 + 时段图
    fig_h = 1.7 + n_rows * 0.42 + 3.6
    fig = plt.figure(figsize=(15.5, fig_h), dpi=150)
    gs = fig.add_gridspec(3, 1, height_ratios=[1.0, n_rows * 0.42 + 0.35, 3.6],
                          left=0.045, right=0.985, top=0.955, bottom=0.04,
                          hspace=0.35)

    # ---------- 标题与汇总 ----------
    ax_title = fig.add_subplot(gs[0])
    ax_title.axis("off")
    ax_title.text(0.0, 0.94, "数据统计", fontsize=21, fontweight="bold", color="#1a1a2e", transform=ax_title.transAxes)
    ax_title.text(0.0, 0.52,
                  f"{report.window_label}  ·  {report.start_label} ~ {report.end_label}",
                  fontsize=13, color="#555555", transform=ax_title.transAxes)
    source_txt = "主库 provider_stats" if report.source == "provider_stats" else "本地事件捕获(兜底)"
    sup = getattr(report, "supplement", None) or {}
    if sup.get("calls"):
        src_detail = "＋".join(list((sup.get("channels") or {}).keys())[:3])
        source_txt += f" ＋ 直接调用补充 {sup.get('calls')} 次"
        if src_detail:
            source_txt += f"({src_detail})"
    ax_title.text(0.0, 0.14, f"数据源:{source_txt}", fontsize=11, color="#888888", transform=ax_title.transAxes)

    # 汇总卡片(右侧)
    card_x = 0.53
    card_w = 0.094
    cards = [
        ("全部模型总消耗", grand.total, COLOR_TOTAL, "#e8f1fb"),
        ("命中缓存", grand.input_cached, COLOR_CACHED, "#e6f4ea"),
        ("未命中输入", grand.input_other, COLOR_OTHER, "#fdeedd"),
        ("输出", grand.output, COLOR_OUTPUT, "#f3e8fd"),
        ("调用次数", grand.call_count, "#607d8b", "#eceff1"),
    ]
    for i, (label, value, color, bg) in enumerate(cards):
        x = card_x + i * card_w
        ax_title.add_patch(plt.Rectangle((x, 0.16), card_w - 0.012, 0.78,
                                         transform=ax_title.transAxes, facecolor=bg,
                                         edgecolor="none", zorder=2))
        ax_title.text(x + (card_w - 0.012) / 2, 0.66, label, ha="center", va="center",
                      fontsize=9.5, color="#666666", transform=ax_title.transAxes, zorder=3)
        ax_title.text(x + (card_w - 0.012) / 2, 0.38, _fmt(value), ha="center", va="center",
                      fontsize=13, fontweight="bold", color=color, transform=ax_title.transAxes, zorder=3)

    # ---------- 分模型明细表格 ----------
    ax_table = fig.add_subplot(gs[1])
    ax_table.axis("off")
    ax_table.set_title("模型消耗明细(Token)", fontsize=13, fontweight="bold", color="#1a1a2e", pad=10)

    if not models:
        ax_table.text(0.5, 0.5, "暂无数据,请确认已发生模型调用", ha="center", va="center",
                      fontsize=13, color="#999999", transform=ax_table.transAxes)
    else:
        headers = ["模型", "提供商", "调用次数", "命中缓存", "未命中输入", "输出", "总消耗", "占比"]
        cell_text: list[list[str]] = []
        cell_colors: list[list[str]] = []
        for m in models:
            pct = f"{m.total / grand.total * 100:.1f}%" if grand.total > 0 else "-"
            cell_text.append([
                _short(m.model_name), _short(m.provider_name, 18), _fmt(m.call_count),
                _fmt(m.input_cached), _fmt(m.input_other), _fmt(m.output), _fmt(m.total), pct,
            ])
            cell_colors.append([
                "#ffffff", "#ffffff", "#ffffff",
                BG_CACHED, BG_OTHER, BG_OUTPUT, BG_TOTAL, "#ffffff",
            ])

        tbl = ax_table.table(
            cellText=cell_text, colLabels=headers, cellColours=cell_colors,
            colWidths=[0.26, 0.16, 0.10, 0.11, 0.11, 0.09, 0.11, 0.06],
            loc="upper center", cellLoc="center",
        )
        tbl.auto_set_font_size(False)
        tbl.set_fontsize(10.5)
        tbl.scale(1, 1.5)

        for (row, col), cell in tbl.get_celld().items():
            if row == 0:
                cell.set_facecolor(BG_HEAD)
                cell.set_text_props(color="white", fontweight="bold", fontsize=10.5)
            else:
                cell.set_edgecolor("#dfe3e8")
                val = cell.get_text().get_text()
                if col == 3:      # 命中缓存(绿)
                    cell.get_text().set_color(COLOR_CACHED)
                    cell.get_text().set_fontweight("bold")
                elif col == 4:    # 未命中输入(橙)
                    cell.get_text().set_color(COLOR_OTHER)
                elif col == 5:    # 输出(紫)
                    cell.get_text().set_color(COLOR_OUTPUT)
                elif col == 6:    # 总消耗(蓝)
                    cell.get_text().set_color(COLOR_TOTAL)
                    cell.get_text().set_fontweight("bold")
                if val == "-":
                    cell.get_text().set_color("#aaaaaa")
        ax_table.text(0.0, -0.06,
                      "注:总消耗 = 命中缓存 + 未命中输入 + 输出  ·  命中缓存、未命中输入、输出、总消耗分别以绿 / 橙 / 紫 / 蓝区分"
                      + (f"  ·  仅显示前 {max_rows} 个模型,其余 {truncated} 个模型未列出" if truncated else ""),
                      fontsize=9.5, color="#888888", transform=ax_table.transAxes)

    # ---------- 时段消耗堆叠图 ----------
    ax_chart = fig.add_subplot(gs[2])
    buckets = report.buckets
    labels = [b.label for b in buckets]
    cached = [b.input_cached for b in buckets]
    other = [b.input_other for b in buckets]
    output = [b.output for b in buckets]

    x = range(len(labels))
    b1 = ax_chart.bar(x, cached, label="命中缓存", color=COLOR_CACHED, width=0.72)
    b2 = ax_chart.bar(x, other, bottom=cached, label="未命中输入", color=COLOR_OTHER, width=0.72)
    b3 = ax_chart.bar(x, output, bottom=[c + o for c, o in zip(cached, other)],
                      label="输出", color=COLOR_OUTPUT, width=0.72)

    ax_chart.set_title("各时段 Token 消耗", fontsize=13, fontweight="bold", color="#1a1a2e", pad=12)
    ax_chart.set_ylabel("Token", fontsize=11)
    ax_chart.set_xlabel(f"时段({'每小时' if report.granularity == 'hour' else '每天'})", fontsize=11)
    ax_chart.grid(axis="y", linestyle="--", alpha=0.35)
    ax_chart.set_axisbelow(True)

    # x 轴标签间隔显示,避免拥挤
    step = max(1, (len(labels) + 11) // 12)
    ax_chart.set_xticks(list(x)[::step])
    ax_chart.set_xticklabels([labels[i] for i in range(0, len(labels), step)], rotation=30, ha="right", fontsize=8.5)

    # 峰值标注
    totals = [c + o + p for c, o, p in zip(cached, other, output)]
    if totals:
        peak_i = max(range(len(totals)), key=lambda i: totals[i])
        if totals[peak_i] > 0:
            ax_chart.annotate(f"峰值 {_fmt(totals[peak_i])}",
                              xy=(peak_i, totals[peak_i]), xytext=(peak_i, totals[peak_i] * 1.04),
                              ha="center", fontsize=9, color="#c62828", fontweight="bold")

    ax_chart.legend(loc="upper right", fontsize=10, framealpha=0.9)
    ax_chart.margins(x=0.01)

    fig.savefig(out_path, dpi=150, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out_path
