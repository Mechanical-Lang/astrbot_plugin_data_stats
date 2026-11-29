## 改了什么

<!-- 一句话说明，关联 issue 用 #编号 -->

## 怎么验证的

- [ ] `python -m compileall -q .`
- [ ] `python tests/test_capture.py`
- [ ] `python tests/test_render.py`
- [ ] `python tools/scan_secrets.py .`
- [ ] 线上重载后看过日志（涉及运行时改动时）

## 注意

- 改计费/口径请先读 `docs/billing.md`，价格与聚合方式以官方账单为准，不要引入取整。
- 不要提交真实配置、API Key、QQ 号或本机路径；CI 会跑敏感串扫描。
