# 安全策略

## 报告漏洞

请不要开公开 issue 描述漏洞细节。用 GitHub 的**私密漏洞报告**：

> 仓库页 → **Security** → **Report a vulnerability**

只有维护者能看到内容，修好并发布后再一起公开。也可以在 issue 里只写一句"有安全问题，请开私密通道"，不写复现细节。

## 我们会处理什么

| 类型 | 说明 |
| --- | --- |
| 数据越权 | 页面 API（`/page/stats`、`/page/balance`）把明细回给了不该拿到的请求 |
| 凭据泄露 | 仓库、日志、截图或 Release 产物里出现真实 `deepseek_api_key`、token、个人标识 |
| 输入注入 | SQL / 路径拼接可被外部输入操纵（统计只接受固定窗口枚举，正常不应出现） |
| 依赖风险 | `matplotlib` / `quart` 被替换成带后门的包 |

## 设计取舍（不算漏洞）

- 统计数据全程在本机 SQLite（AstrBot 主库 + 插件兜底库），插件不上传任何数据。
- `deepseek_api_key` 存于 AstrBot 插件配置，随 AstrBot 自身权限保护；插件只把它用于官方余额接口。
- 聊天指令「数据统计」默认普通成员可见，是否对群内公开属于使用侧的配置选择。

## 不在范围内

- AstrBot 框架自身的问题，请报给 AstrBot 上游。
- 需要物理接触机器、或自行改 `data/data_v4.db` 才能触发的场景。

## 响应节奏

单人维护，通常 **7 天内**给出首次回复；确认后按严重程度安排修复，修好会在 `CHANGELOG.md` 与 Release 里说明（不写可利用细节）。

## 版本说明

只对**最新 Release** 提供修复。旧版本请先升级：https://github.com/Mechanical-Lang/astrbot-plugin-data-stats/releases
