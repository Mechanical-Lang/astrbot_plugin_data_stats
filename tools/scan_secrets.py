# -*- coding: utf-8 -*-
"""敏感串扫描（本地与 CI 共用同一套规则）。

规则只认"会泄露的身份信息"，不追求覆盖所有密钥类型：
- 本机账户路径、非示例内网 IP（192.168.x.10 是文档占位，放行）
- 常见云密钥前缀 / 私钥头 / 安卓签名口令
- 数字 QQ 邮箱

本机专属目录名不进公开仓库，改用环境变量传入：
  set SCAN_EXTRA_ROOTS=D:\某个内部目录;D:\另一个
CI 只跑通用规则。

用法：python tools/scan_secrets.py [根目录，默认仓库根]
命中即打印并返回 1。
"""
import os
import re
import sys

ROOT = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), ".."))

RULES = [
    ("本机账户路径", re.compile(r"C:\\Users\\(?!user)[^\\\s\"']+")),
    ("非示例内网 IP", re.compile(r"192\.168\.\d+\.(?!10\b)\d+")),
    ("云密钥(OpenAI 风格)", re.compile(r"sk-[A-Za-z0-9]{12,}")),
    ("云密钥(GitHub)", re.compile(r"ghp_[A-Za-z0-9]{20,}")),
    ("私钥头", re.compile(r"BEGIN [A-Z ]*PRIVATE KEY")),
    ("安卓签名口令", re.compile("store" + "Password")),
    ("数字 QQ 邮箱", re.compile(r"\b[1-9]\d{4,10}\b@qq\.com")),
]

# 额外要拦的“我本机的目录”：由环境变量提供，逗号分隔；仓库里不写具体路径
for _extra in filter(None, (x.strip() for x in os.environ.get("SCAN_EXTRA_ROOTS", "").replace(";", ",").split(","))):
    RULES.append(("内部目录(%s)" % _extra, re.compile(re.escape(_extra), re.I)))

SKIP_DIRS = {".git", ".github", "__pycache__", "bin", "obj", "dist", "node_modules"}
SKIP_EXT = {".pyc", ".exe", ".dll", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".ico", ".bundle"}
SELF = os.path.abspath(__file__)

hits = []
for base, dirs, files in os.walk(ROOT):
    dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
    for name in files:
        path = os.path.join(base, name)
        if os.path.abspath(path) == SELF or os.path.splitext(name)[1].lower() in SKIP_EXT:
            continue
        try:
            text = open(path, encoding="utf-8", errors="ignore").read()
        except OSError:
            continue
        for label, rx in RULES:
            m = rx.search(text)
            if m:
                line = text[: m.start()].count("\n") + 1
                hits.append(f"{os.path.relpath(path, ROOT)}:{line}  [{label}] {m.group(0)[:60]}")
                break

if hits:
    print(f"发现 {len(hits)} 处敏感内容：")
    for h in hits:
        print("  ✗", h)
    sys.exit(1)
print(f"敏感串扫描：0 命中（规则 {len(RULES)} 条，跳过 .git/.github/构建产物）")
