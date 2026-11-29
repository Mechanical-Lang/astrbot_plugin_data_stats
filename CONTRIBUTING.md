# 参与贡献

这个插件是单人维护的小项目，欢迎提 issue 和 PR，但请先读下面三条。

## 提 issue 前

1. 先搜现有 issue，避免重复。
2. 用模板填：插件版本、AstrBot 版本、出问题的通道（聊天图片 / 网页仪表盘）、复现步骤。
3. 贴日志前脱敏：删掉 API Key、QQ 号、会话 ID、本机绝对路径。

漏洞与密钥泄露不要公开开 issue，走 Security 页的私密报告。

## 提 PR 前

- 先开 issue 说明要改什么，避免大改后方向不对。
- 一个 PR 只做一件事，别顺手重排无关代码。
- 计费相关改动必读 `docs/billing.md`：价格按官方账单逐条算，**不要引入取整**。
- 隐私红线：不要提交真实配置、`data/`、测试生成的 `.db` / `.png`、本机路径。

## 本地自检（与 CI 同款）

```bash
python -m compileall -q .
python tests/test_capture.py
python tests/test_render.py
python tools/scan_secrets.py .
```

四项全过再提 PR。涉及运行时改动的，请在自己环境里重载插件后确认日志无 ERROR。

## 代码风格

- 跟随现有文件的写法，中文注释、句末不加句号以外的花样标点。
- `core/` 里新增模块尽量不 import astrbot，方便离线测试；确需依赖时写清注释。
- 改口径（命中/未命中/输出/总消耗）时，同步更新 `README.md`、`CHANGELOG.md` 与 `docs/`。
