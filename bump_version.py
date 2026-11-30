#!/usr/bin/env python3
"""把 app.py 的 APP_VERSION 升级一位，并打印新版本号。

规则（99 进位）：
  1.1.98 → 1.1.99
  1.1.99 → 1.2.0
  1.99.99 → 2.0.0

用法：python3 bump_version.py
"""
import pathlib
import re
import sys

p = pathlib.Path(__file__).with_name("app.py")
s = p.read_text()
m = re.search(r'^APP_VERSION = "(\d+)\.(\d+)\.(\d+)"', s, re.M)
if not m:
    sys.exit("未找到 APP_VERSION")
major, minor, patch = (int(x) for x in m.groups())
patch += 1
if patch > 99:          # 补丁位满 99 进位到次版本
    patch = 0
    minor += 1
    if minor > 99:      # 次版本满 99 进位到主版本
        minor = 0
        major += 1
new = f"{major}.{minor}.{patch}"
s = s[:m.start()] + f'APP_VERSION = "{new}"' + s[m.end():]
p.write_text(s)
print(new)
