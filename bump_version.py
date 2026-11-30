#!/usr/bin/env python3
"""把 app.py 的 APP_VERSION 补丁号 +1，并打印新版本号。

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
new = f"{m.group(1)}.{m.group(2)}.{int(m.group(3)) + 1}"
s = s[:m.start()] + f'APP_VERSION = "{new}"' + s[m.end():]
p.write_text(s)
print(new)
