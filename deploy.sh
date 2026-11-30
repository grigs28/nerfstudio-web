#!/usr/bin/env bash
# 一条龙：升级版本号 → 本地校验 → 备份远端 → 部署到 70 → 重启 → 提交推送打标签
# 用法：
#   ./deploy.sh                      # SSH 密钥方式
#   SSHPASS='服务器密码' ./deploy.sh   # 密码方式（sshpass）
#   ./deploy.sh --no-bump            # 不升版本号
#   ./deploy.sh --no-push            # 只部署，不提交不推送
set -euo pipefail

BUMP=1
PUSH=1
for arg in "$@"; do
  case "$arg" in
    --no-bump) BUMP=0 ;;
    --no-push) PUSH=0 ;;
    *) echo "未知参数：$arg"; exit 2 ;;
  esac
done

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

if [ "$BUMP" = 1 ]; then
  VERSION="$(python3 "$HERE/bump_version.py")"
  echo "==> 版本升级到 v$VERSION"
else
  VERSION="$(python3 -c "import re,sys;print(re.search(r'APP_VERSION = \"([0-9.]+)\"',open(sys.argv[1]).read()).group(1))" "$HERE/app.py")"
  echo "==> 保持版本 v$VERSION"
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

if [ "$PUSH" = 1 ] && git -C "$HERE" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  if [ -n "$(git -C "$HERE" status --porcelain)" ]; then
    git -C "$HERE" add -A
    git -C "$HERE" -c user.name=grigs28 -c user.email=grigs28@126.com \
      commit -q -m "release: v$VERSION" \
      -m "Co-Authored-By: Claude Code <noreply@anthropic.com>"
    git -C "$HERE" push origin main
    git -C "$HERE" tag -a "v$VERSION" -m "release v$VERSION" 2>/dev/null || true
    git -C "$HERE" push origin "v$VERSION" 2>/dev/null || true
    echo "==> 已提交并推送 v$VERSION（含 tag）"
  else
    echo "==> 没有文件改动，跳过提交推送"
  fi
fi

echo "完成：v$VERSION → http://192.168.0.70:7010"
