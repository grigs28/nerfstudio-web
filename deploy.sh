#!/usr/bin/env bash
# 本地改完 → 推送到 70 → 重启管理台
# 用法：
#   ./deploy.sh                    # 用当前 SSH 密钥/已保存的密码
#   SSHPASS='服务器密码' ./deploy.sh   # 密码方式（sshpass）
set -euo pipefail

HOST="${DEPLOY_HOST:-root@192.168.0.70}"
REMOTE="${DEPLOY_REMOTE:-/opt/nerfstudio-web}"
HERE="$(cd "$(dirname "$0")" && pwd)"

SSH=(ssh -o StrictHostKeyChecking=no)
SCP=(scp -o StrictHostKeyChecking=no)
if [ -n "${SSHPASS:-}" ]; then
  command -v sshpass >/dev/null || { echo "缺少 sshpass：sudo dnf install -y sshpass"; exit 1; }
  SSH=(sshpass -e "${SSH[@]}")
  SCP=(sshpass -e "${SCP[@]}")
fi

echo "==> 本地校验"
python3 -m py_compile "$HERE/app.py"
if command -v node >/dev/null; then
  TMPJS="$(mktemp /tmp/nsweb-XXXXXX.js)"
  python3 - "$HERE/static/index.html" "$TMPJS" <<'PY'
import re, sys, pathlib
html = pathlib.Path(sys.argv[1]).read_text()
js = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
pathlib.Path(sys.argv[2]).write_text(js)
PY
  node --check "$TMPJS"
  rm -f "$TMPJS"
fi

echo "==> 备份远端当前版本"
"${SSH[@]}" "$HOST" "mkdir -p /opt/backup && tar czf /opt/backup/nerfstudio-web-\$(date +%Y%m%d-%H%M%S).tar.gz -C /opt nerfstudio-web --exclude=__pycache__ 2>/dev/null || true"

echo "==> 推送 app.py / static/index.html"
"${SCP[@]}" "$HERE/app.py" "$HOST:$REMOTE/app.py"
"${SCP[@]}" "$HERE/static/index.html" "$HOST:$REMOTE/static/index.html"

echo "==> 重启服务"
"${SSH[@]}" "$HOST" "systemctl restart nerfstudio-web && sleep 2 && systemctl is-active nerfstudio-web"

echo "完成：http://192.168.0.70:7010"
