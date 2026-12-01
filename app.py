#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Nerfstudio 简易管理台：上传照片 → COLMAP 位姿 → Splatfacto 训练 → 在线查看 → 导出 ply

运行在 70 上，通过 docker exec 操作 nerfstudio 容器（GPU0）。
所有任务串行执行（同一时刻只跑一个 GPU 任务）。
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import List

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

BASE = Path("/opt/nerfstudio")
DATA = BASE / "data"
OUT = BASE / "outputs"
WEB = Path("/opt/nerfstudio-web")
LOGS = WEB / "logs"
CONTAINER = "nerfstudio"
VIEWER_PORT = 7007
NAME_RE = re.compile(r"^[\w一-龥-]{1,40}$")
IMG_EXT = {".jpg", ".jpeg", ".png", ".JPG", ".JPEG", ".PNG"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".m4v"}
ALLOWED_FORMATS = ("mov", "mp4", "matroska", "avi")   # ffprobe format_name 前缀白名单
MAX_FILE = 64 * 1024 * 1024       # 单张照片上限 64MB；总量不限制（磁盘够就行）
# ---- 视频抽帧：按时间间隔自适应，视频文件不限制大小（磁盘够就行） ----
FRAME_INTERVAL = 0.35             # 理想采样间隔（秒/帧）
FRAME_MIN = 60                    # 至少抽这么多帧
FRAME_MAX = 400                   # 最多抽这么多帧
FPS_MAX = 30                      # 采样帧率上限

DATA.mkdir(parents=True, exist_ok=True)
OUT.mkdir(parents=True, exist_ok=True)
LOGS.mkdir(parents=True, exist_ok=True)

# ---- 登录方式 ----
# AUTH_MODE=local（默认，账号密码） / sso（yz-login 统一登录）
AUTH_MODE = os.environ.get("AUTH_MODE", "local").strip().lower()
if AUTH_MODE not in ("local", "sso"):
    AUTH_MODE = "local"

# ---- yz-login 统一登录（作为可选入口，AUTH_MODE=sso 时默认使用） ----
YZ_LOGIN = os.environ.get("YZ_LOGIN_URL", "http://192.168.0.8").rstrip("/")
YZ_APP_ID = os.environ.get("YZ_APP_ID", "126")
YZ_APP_SECRET = os.environ.get("YZ_APP_SECRET", "").strip()
SESSION_SECRET = os.environ.get("SESSION_SECRET", "").strip()

# 没配 SESSION_SECRET 时自动生成并保存（固定假密钥会导致会话 Cookie 可被伪造）
if len(SESSION_SECRET) < 32:
    _secret_file = WEB / ".session_secret"
    _old = ""
    try:
        _old = _secret_file.read_text("utf-8").strip()
    except Exception:  # noqa: BLE001
        pass
    if len(_old) >= 32:
        SESSION_SECRET = _old
    else:
        SESSION_SECRET = secrets.token_hex(32)
        try:
            _secret_file.parent.mkdir(parents=True, exist_ok=True)
            _secret_file.write_text(SESSION_SECRET, "utf-8")
            os.chmod(_secret_file, 0o600)
        except Exception:  # noqa: BLE001
            pass

SSO_ON = bool(YZ_APP_SECRET)          # 是否配置了统一登录凭据
SSO_ENABLED = AUTH_MODE == "sso" and SSO_ON   # 未登录时是否直接跳 yz-login
TLS_ON = os.environ.get("TLS", "0") == "1"
TLS_CERT = os.environ.get("TLS_CERT", "/etc/nerfstudio-web/tls/ca.crt")   # 对外下载的是 CA 证书
REQUIRE_ADMIN = os.environ.get("REQUIRE_ADMIN", "0") == "1"   # 1 = 只有 is_admin 能删除/重启/看容器日志


def ensure_admin(request: Request):
    if not REQUIRE_ADMIN:
        return
    u = request.session.get("user") or {}
    if not u.get("is_admin"):
        raise HTTPException(403, "需要管理员权限")

APP_VERSION = "1.1.30"

app = FastAPI(title="Nerfstudio 管理台")
app.mount("/static", StaticFiles(directory=str(WEB / "static")), name="static")
app.mount("/outputs", StaticFiles(directory=str(OUT)), name="outputs")

SUPERSPLAT_DIR = Path("/opt/supersplat/dist")
SUPERSPLAT2_DIR = Path("/opt/supersplat2/dist")   # WebGL 版（2.x），给没有 WebGPU 的浏览器
if SUPERSPLAT_DIR.is_dir() and (SUPERSPLAT_DIR / "index.html").exists():
    app.mount("/supersplat", StaticFiles(directory=str(SUPERSPLAT_DIR), html=True), name="supersplat")
if SUPERSPLAT2_DIR.is_dir() and (SUPERSPLAT2_DIR / "index.html").exists():
    app.mount("/supersplat2", StaticFiles(directory=str(SUPERSPLAT2_DIR), html=True), name="supersplat2")


# ---- 本地账号（默认登录方式）：admin / admin，首次登录强制改密 ----
AUTH_FILE = WEB / "auth.json"
PWD_ITER = 200_000
_login_fails: dict = {}          # ip -> [失败时间, ...]
_login_lock = threading.Lock()


def _hash_password(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PWD_ITER).hex()


def _write_auth(data: dict) -> None:
    tmp = AUTH_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(data, ensure_ascii=False).encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, AUTH_FILE)
    os.chmod(AUTH_FILE, 0o600)


def read_auth() -> dict:
    try:
        d = json.loads(AUTH_FILE.read_text("utf-8"))
        if isinstance(d, dict) and d.get("salt") and d.get("hash"):
            return d
    except Exception:  # noqa: BLE001
        pass
    salt = secrets.token_bytes(16)
    d = {"username": "admin", "salt": salt.hex(), "hash": _hash_password("admin", salt),
         "must_change": True, "updated": int(time.time())}
    try:
        _write_auth(d)
    except Exception:  # noqa: BLE001
        pass
    return d


SETTINGS_FILE = WEB / "settings.json"


def read_settings() -> dict:
    d = {}
    try:
        d = json.loads(SETTINGS_FILE.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        pass
    if not isinstance(d, dict):
        d = {}
    try:
        d["gpu"] = int(d.get("gpu", 2))
    except (TypeError, ValueError):
        d["gpu"] = 2
    return d


def write_settings(d: dict) -> None:
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(d, ensure_ascii=False, indent=2).encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SETTINGS_FILE)
    os.chmod(SETTINGS_FILE, 0o600)


def gpu_list() -> list:
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=index,name,memory.used,memory.total,utilization.gpu",
                            "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
        out = []
        for line in r.stdout.splitlines():
            q = [x.strip() for x in line.split(",")]
            if len(q) >= 5:
                out.append({"index": int(q[0]), "name": q[1], "used": float(q[2]),
                            "total": float(q[3]), "util": float(q[4])})
        return out
    except Exception:  # noqa: BLE001
        return []


def check_password(username: str, password: str) -> bool:
    d = read_auth()
    if not hmac.compare_digest(username, str(d.get("username", ""))):
        return False
    try:
        salt = bytes.fromhex(d["salt"])
    except Exception:  # noqa: BLE001
        return False
    return hmac.compare_digest(_hash_password(password, salt), d["hash"])


def login_allowed(ip: str) -> bool:
    """同一 IP 5 分钟内最多 5 次失败"""
    now = time.time()
    with _login_lock:
        arr = [t for t in _login_fails.get(ip, []) if now - t < 300]
        _login_fails[ip] = arr
        return len(arr) < 5


def login_failed(ip: str) -> None:
    with _login_lock:
        _login_fails.setdefault(ip, []).append(time.time())


_AUTH_CSS = """
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0c0c0e;color:#e9e7e2;
 font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
 background-image:radial-gradient(800px 400px at 70% -10%,rgba(232,163,61,.12),transparent 60%),
                  radial-gradient(600px 320px at 10% 110%,rgba(76,201,192,.05),transparent 60%)}
.wrap{width:min(380px,92vw);background:#161619;border:1px solid #2a2a2f;border-radius:14px;padding:26px 24px}
.logo{width:26px;height:26px;border-radius:7px;background:linear-gradient(135deg,#e8a33d,#4cc9c0);margin-bottom:14px;box-shadow:0 0 16px rgba(232,163,61,.35)}
h1{font-size:18px;margin:0 0 2px}
.sub{font:12px ui-monospace,Menlo,monospace;color:#9a968e;letter-spacing:1.3px;text-transform:uppercase;margin-bottom:18px}
.tabs{display:flex;gap:8px;margin-bottom:16px}
.tab{flex:1;background:#1e1e22;border:1px solid #2a2a2f;color:#9a968e;border-radius:8px;padding:7px;font:inherit;cursor:pointer}
.tab.on{background:#2a2418;border-color:#e8a33d;color:#f5d9ac}
label{display:block;margin-bottom:12px;font-size:13.5px;color:#9a968e}
input{display:block;width:100%;margin-top:5px;background:#101012;border:1px solid #2a2a2f;color:#e9e7e2;border-radius:8px;padding:9px 11px;font:inherit}
input:focus{outline:2px solid #e8a33d;outline-offset:1px}
button.primary,a.primary{display:flex;align-items:center;justify-content:center;width:100%;background:#e8a33d;border:1px solid #e8a33d;color:#1b1409;font-weight:600;border-radius:8px;padding:10px;font:inherit;cursor:pointer;text-decoration:none}
button.primary:hover,a.primary:hover{background:#f2b355}
.err{color:#e06060;font-size:13.5px;margin-top:10px;min-height:18px}
.hint{color:#9a968e;font-size:13.5px;line-height:1.7}
"""


def _auth_doc(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{title} · Nerfstudio 管理台</title><style>" + _AUTH_CSS +
        "</style></head><body>" + body + "</body></html>")


def login_html(err: str = "") -> HTMLResponse:
    msgs = {"1": "用户名或密码不正确", "locked": "尝试次数过多，请 5 分钟后再试"}
    tabs = sso_pane = ""
    if SSO_ON:
        tabs = ('<div class="tabs">'
                '<button class="tab on" data-tab="local" type="button">账号密码</button>'
                '<button class="tab" data-tab="sso" type="button">统一登录</button></div>')
        sso_pane = ('<section id="pane-sso" hidden>'
                    '<p class="hint">使用单位统一登录（yz-login），账号与权限由统一登录管理。</p>'
                    '<a class="primary" href="/sso-login">前往统一登录</a></section>')
    body = f"""
<div class="wrap">
  <div class="logo"></div>
  <h1>Nerfstudio 管理台</h1>
  <div class="sub">3D Reconstruction</div>
  {tabs}
  <section id="pane-local">
    <form method="post" action="/login" autocomplete="on">
      <label>用户名<input name="username" value="admin" required autofocus></label>
      <label>密码<input name="password" type="password" required autocomplete="current-password"></label>
      <button class="primary" type="submit">登录</button>
      <div class="err">{msgs.get(err, "")}</div>
    </form>
    <p class="hint" style="margin-top:14px">首次登录使用 admin / admin，登录后必须修改密码。</p>
  </section>
  {sso_pane}
</div>
<script>
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>{{
  document.querySelectorAll('.tab').forEach(x=>x.classList.toggle('on',x===b));
  document.getElementById('pane-local').hidden = b.dataset.tab!=='local';
  document.getElementById('pane-sso').hidden = b.dataset.tab!=='sso';
}});
</script>"""
    return _auth_doc("登录", body)


def change_password_html(err: str = "") -> HTMLResponse:
    msgs = {"old": "当前密码不正确", "short": "新密码至少 8 位",
            "match": "两次输入不一致", "same": "新密码不能是 admin"}
    body = f"""
<div class="wrap">
  <div class="logo"></div>
  <h1>修改初始密码</h1>
  <div class="sub">First login · change password</div>
  <form method="post" action="/change-password">
    <label>当前密码<input name="old" type="password" required autofocus autocomplete="current-password"></label>
    <label>新密码（至少 8 位）<input name="new" type="password" required minlength="8" autocomplete="new-password"></label>
    <label>确认新密码<input name="confirm" type="password" required minlength="8" autocomplete="new-password"></label>
    <button class="primary" type="submit">保存新密码</button>
    <div class="err">{msgs.get(err, "")}</div>
  </form>
</div>"""
    return _auth_doc("修改密码", body)


def verify_ticket(ticket: str) -> dict:
    params = {"ticket": ticket, "app_id": YZ_APP_ID}
    if YZ_APP_SECRET:
        params["app_secret"] = YZ_APP_SECRET
    url = f"{YZ_LOGIN}/api/ticket/verify?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        msg = e.read().decode("utf-8", "ignore")[:200]
        raise HTTPException(403, f"ticket 验证失败：{msg}")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"连接 yz-login 失败：{e!r}")


def do_callback(request: Request):
    ticket = request.query_params.get("ticket")
    retried = request.query_params.get("r") == "1"
    if not ticket:
        if request.session.get("user"):
            return RedirectResponse("/", status_code=302)
        return RedirectResponse("/login", status_code=302)
    try:
        data = verify_ticket(ticket)
        ok = bool(data.get("ok"))
        msg = data.get("msg") or "ticket 无效"
    except HTTPException as e:
        ok = False
        msg = str(e.detail)
    # 日志里不留票据明文：只记长度 + 哈希前缀，便于关联排查
    client = request.client.host if request.client else "-"
    th = hashlib.sha256(ticket.encode()).hexdigest()[:8]
    reason = "ok" if ok else ("verify_failed" if "ticket" in msg else "error")
    print(f"[sso] callback ip={client} ticket_len={len(ticket)} ticket_h={th} ok={ok} retried={retried} reason={reason}", flush=True)
    if not ok:
        # ticket 是一次性的：浏览器预取/重复打开常常导致"第一次就被用掉"。
        # 失败时自动回登录页重走一次（yz-login 已登录会立刻带新 ticket 回来），
        # 用 r=1 防止死循环。
        if not retried:
            return RedirectResponse("/login?r=1", status_code=302)
        raise HTTPException(403, f"{msg}（已重试过一次，请重新登录或联系管理员）")
    request.session["user"] = {k: data.get(k) for k in ("id", "username", "display_name", "is_admin")}
    return RedirectResponse("/", status_code=302)


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    # 登录相关入口与静态资源放行
    if path in ("/login", "/logout", "/sso-login") or path.startswith("/static"):
        return await call_next(request)
    # 只有首页带 ticket 才放行（由视图兑换）；/api、/media、/outputs 等一律要求会话，
    # 否则任何人加个 ?ticket=任意值就能绕过登录
    if path == "/callback" or (path == "/" and request.query_params.get("ticket") and SSO_ON):
        return await call_next(request)
    user = request.session.get("user")
    if not user:
        if path.startswith("/api/") or path.startswith("/outputs/"):
            return JSONResponse({"detail": "未登录"}, status_code=401)
        if SSO_ENABLED:
            return RedirectResponse(f"{YZ_LOGIN}/login?from=id:{YZ_APP_ID}", status_code=302)
        return RedirectResponse("/login", status_code=302)
    # 首次登录必须先改密码
    if user.get("must_change") and path != "/change-password":
        if path.startswith("/api/"):
            return JSONResponse({"detail": "请先修改初始密码"}, status_code=403)
        return RedirectResponse("/change-password", status_code=302)
    return await call_next(request)


def _csrf_ok(request: Request) -> bool:
    # 只接受同源（scheme+host+port 完全一致）；same-site / 同主机不同端口都不算
    site = (request.headers.get("sec-fetch-site") or "").lower()
    if site and site != "same-origin":
        return False
    origin = request.headers.get("origin")
    if origin:
        try:
            o = urllib.parse.urlsplit(origin)
        except Exception:  # noqa: BLE001
            return False
        u = request.url
        if not (o.scheme == u.scheme and o.netloc == u.netloc):
            return False
    return True


@app.middleware("http")
async def csrf_guard(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _csrf_ok(request):
        return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; connect-src 'self' blob:; worker-src 'self' blob:; "
        # 查看器（Viser）跑在 7007，是不同端口；frame-src 要显式放行，否则浏览器显示"内容被屏蔽"
        "frame-src 'self' http://*:7007; frame-ancestors 'self'")
    return resp


app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET or "sso-disabled",
                   same_site="lax", https_only=TLS_ON, max_age=8 * 3600,
                   session_cookie="nfs_session")   # 用新名字：https 时期留下的 Secure Cookie 会挡住同名 http Cookie

_lock = threading.Lock()
_jobs = {}          # job_id -> dict
_current: dict = {"id": None}
_restarting = {"on": False}


def scene_dir(sid: str) -> Path:
    return DATA / sid


def scene_meta_path(sid: str) -> Path:
    return scene_dir(sid) / "meta.json"


def scene_display(sid: str) -> str:
    try:
        return json.loads(scene_meta_path(sid).read_text("utf-8")).get("name") or sid
    except Exception:  # noqa: BLE001
        return sid


def write_meta(sid: str, name: str) -> None:
    try:
        scene_meta_path(sid).write_text(json.dumps({"name": name}, ensure_ascii=False), "utf-8")
        os.chmod(scene_meta_path(sid), 0o644)
    except Exception:  # noqa: BLE001
        pass


def slugify(name: str) -> str:
    """把显示名转成 ASCII 目录名；中文等无法转义时生成 scene-<时间>"""
    import unicodedata
    norm = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    slug = re.sub(r"[^A-Za-z0-9]+", "-", norm).strip("-").lower()
    if not slug or not re.search(r"[a-z0-9]", slug):
        slug = "scene-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    return slug[:40]


def out_dir(name: str) -> Path:
    return OUT / name


def container_running() -> bool:
    try:
        r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", CONTAINER],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() == "true"
    except Exception:
        return False


def gpu_ok() -> bool:
    """容器内 nvidia-smi 是否正常（能发现 NVML 掉线）"""
    try:
        r = subprocess.run(["docker", "exec", CONTAINER, "nvidia-smi", "-L"],
                           capture_output=True, text=True, timeout=10)
        return r.returncode == 0 and "GPU" in (r.stdout or "")
    except Exception:  # noqa: BLE001
        return False


def safe_filename(fn: str) -> str:
    """上传文件名清洗：只留中文/字母/数字/空格/._-()，防止 XSS 与路径问题"""
    fn = os.path.basename(fn or "")
    stem, ext = os.path.splitext(fn)
    stem = re.sub(r"[^\w\u4e00-\u9fa5 .()（）\-]", "_", stem)[:100].strip() or "photo"
    return stem + ext.lower()


def to_container(host_path: Path) -> str:
    p = str(host_path)
    if p.startswith(str(BASE)):
        return "/workspace" + p[len(str(BASE)):]
    raise ValueError(f"路径不在 {BASE} 下: {p}")


def latest_config(name: str):
    # nerfstudio 实际落盘是 outputs/<scene>/<ts>/<scene>/splatfacto/<run>/config.yml
    # 只认「有 checkpoint」的 run，避免选中被中途停掉、没存过权重的目录
    cfgs = []
    for p in out_dir(name).glob("**/config.yml"):
        ck = p.parent / "nerfstudio_models"
        if ck.is_dir() and any(ck.glob("step-*.ckpt")):
            cfgs.append(p)
    cfgs.sort(key=lambda p: p.stat().st_mtime)
    return cfgs[-1] if cfgs else None


def latest_ply(name: str):
    plys = sorted(out_dir(name).glob("**/*.ply"), key=lambda p: p.stat().st_mtime)
    return plys[-1] if plys else None


def job_summary(job):
    if not job:
        return None
    return {k: job.get(k) for k in ("id", "scene", "scene_name", "action", "status", "started",
                                    "ended", "returncode", "log", "message", "user")}


def hashes_path(name: str) -> Path:
    return scene_dir(name) / "hashes.json"


def load_hashes(name: str) -> dict:
    try:
        return json.loads(hashes_path(name).read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_hashes(name: str, h: dict) -> None:
    try:
        tmp = hashes_path(name).with_suffix(".tmp")
        tmp.write_text(json.dumps(h, ensure_ascii=False), "utf-8")
        os.replace(tmp, hashes_path(name))
        os.chmod(hashes_path(name), 0o644)
    except Exception:  # noqa: BLE001
        pass


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def source_dir(name: str) -> Path:
    """用户上传的原始照片目录：有 upload/ 就用它（哪怕是空的），老场景回落到 images/"""
    up = scene_dir(name) / "upload"
    if up.exists():
        return up
    return scene_dir(name) / "images"


THUMB_MAX = 400


def thumbs_dir(name: str) -> Path:
    d = scene_dir(name) / "thumbs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def make_thumb(name: str, img: Path):
    """生成 400px 缩略图，失败时返回 None（前端回退到原图）"""
    try:
        from PIL import Image, ImageOps
        out = thumbs_dir(name) / (img.stem + ".jpg")
        with Image.open(img) as im:
            try:
                im.draft("RGB", (THUMB_MAX * 2, THUMB_MAX * 2))   # 大图解码时就降采样，省内存
            except Exception:  # noqa: BLE001
                pass
            im = ImageOps.exif_transpose(im)
            im = im.convert("RGB")
            im.thumbnail((THUMB_MAX, THUMB_MAX))
            im.save(out, "JPEG", quality=78, optimize=True)
        os.chmod(out, 0o644)
        try:
            os.chown(out, 1000, 1000)
        except PermissionError:
            pass
        return out
    except Exception:
        return None


def list_images(name: str):
    d = source_dir(name)
    if not d.exists():
        return []
    out = []
    for p in sorted(d.iterdir()):
        if not p.is_file() or p.suffix.lower() not in IMG_EXT:
            continue
        # images/ 里 ns-process-data 复制的 frame_* 是管线副本，不算用户照片
        if d.name == "images" and p.name.startswith("frame_"):
            continue
        out.append(p)
    return out


def scene_params_path(name: str) -> Path:
    return scene_dir(name) / "params.json"


def read_scene_params(name: str) -> dict:
    """场景级参数（训练 + 生成位姿），不存在返回空对象"""
    p = scene_params_path(name)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def validate_scene_params(payload) -> dict:
    """只接受白名单字段，全部按类型/范围严格校验，非法直接 400"""
    if not isinstance(payload, dict):
        raise HTTPException(400, "参数必须是对象")
    out = {}
    t = payload.get("train")
    if t is not None:
        if not isinstance(t, dict):
            raise HTTPException(400, "train 必须是对象")
        quality = str(t.get("quality") or "hd").lower()
        if quality not in ("std", "hd", "full"):
            raise HTTPException(400, "quality 只能是 std / hd / full")
        try:
            steps = int(t.get("steps") or 30000)
        except (TypeError, ValueError):
            raise HTTPException(400, "steps 必须是整数")
        if not (500 <= steps <= 200000):
            raise HTTPException(400, "steps 需在 500~200000 之间")
        model = str(t.get("model") or "splatfacto").lower()
        if model not in ("splatfacto", "splatfacto-big"):
            raise HTTPException(400, "model 只能是 splatfacto / splatfacto-big")
        out["train"] = {
            "quality": quality, "steps": steps, "model": model,
            "cull": bool(t.get("cull", True)),
            "scale_reg": bool(t.get("scale_reg", True)),
        }
    pr = payload.get("process")
    if pr is not None:
        if not isinstance(pr, dict):
            raise HTTPException(400, "process 必须是对象")
        match = str(pr.get("match") or "auto").lower()
        if match not in ("auto", "vocab_tree", "exhaustive", "sequential"):
            raise HTTPException(400, "match 只能是 auto / vocab_tree / exhaustive / sequential")
        camera = str(pr.get("camera") or "perspective").lower()
        if camera not in ("perspective", "fisheye", "equirectangular", "pinhole", "simple_pinhole"):
            raise HTTPException(400, "camera 类型不支持")
        crop = pr.get("crop") or [0, 0, 0, 0]
        if not isinstance(crop, list) or len(crop) != 4:
            raise HTTPException(400, "crop 必须是 4 个数字")
        try:
            crop = [float(x) for x in crop]
        except (TypeError, ValueError):
            raise HTTPException(400, "crop 必须是 4 个数字")
        if any(v < 0 or v > 0.4 for v in crop):
            raise HTTPException(400, "crop 每项需在 0~0.4 之间")
        try:
            downscales = int(pr.get("downscales", 3))
        except (TypeError, ValueError):
            raise HTTPException(400, "downscales 必须是整数")
        if not (0 <= downscales <= 6):
            raise HTTPException(400, "downscales 需在 0~6 之间")
        try:
            blur = float(pr.get("blur", 100))
        except (TypeError, ValueError):
            raise HTTPException(400, "blur 必须是数字")
        if not (0 <= blur <= 1000):
            raise HTTPException(400, "blur 需在 0~1000 之间")
        try:
            interval = float(pr.get("interval", 0.35))
        except (TypeError, ValueError):
            raise HTTPException(400, "interval 必须是数字")
        if not (0.1 <= interval <= 5):
            raise HTTPException(400, "interval 需在 0.1~5 秒之间")
        try:
            min_frames = int(pr.get("min_frames", 60))
        except (TypeError, ValueError):
            raise HTTPException(400, "min_frames 必须是整数")
        if not (10 <= min_frames <= 500):
            raise HTTPException(400, "min_frames 需在 10~500 之间")
        try:
            max_frames = int(pr.get("max_frames", 400))
        except (TypeError, ValueError):
            raise HTTPException(400, "max_frames 必须是整数")
        if not (10 <= max_frames <= 2000) or max_frames < min_frames:
            raise HTTPException(400, "max_frames 需在 10~2000 且不小于 min_frames")
        out["process"] = {
            "match": match, "camera": camera,
            "refine": bool(pr.get("refine", True)),
            "crop": crop, "downscales": downscales, "blur": blur,
            "interval": interval, "min_frames": min_frames, "max_frames": max_frames,
            "gpu": bool(pr.get("gpu", True)),
        }
    return out


def read_pose_info(name: str):
    """位姿产物的摘要：采用帧数、稀疏点云点数、生成时间"""
    t = scene_dir(name) / "transforms.json"
    if not t.exists():
        return None
    try:
        frames = len(json.loads(t.read_text("utf-8")).get("frames", []))
    except Exception:  # noqa: BLE001
        return None
    points = None
    ply = scene_dir(name) / "sparse_pc.ply"
    try:
        head = ply.read_text("utf-8", "ignore")[:2000]
        m = re.search(r"element vertex (\d+)", head)
        if m:
            points = int(m.group(1))
    except Exception:  # noqa: BLE001
        pass
    try:
        mtime = int(t.stat().st_mtime)
    except OSError:
        mtime = None
    return {"frames": frames, "points": points, "mtime": mtime}


def scene_info(name: str):
    d = scene_dir(name)
    imgs = list_images(name)
    n_img = len(imgs)
    cfg = latest_config(name)
    ply = latest_ply(name)
    cover = f"/media/{name}/thumb/{urllib.parse.quote(imgs[0].name)}" if imgs else None
    return {
        "id": name,
        "name": scene_display(name),
        "images": n_img,
        "cover": cover,
        "params": read_scene_params(name),
        "processed": (d / "transforms.json").exists(),
        "pose": read_pose_info(name),
        "has_checkpoint": cfg is not None,
        "config": to_container(cfg) if cfg else None,
        "ply": str(ply.relative_to(OUT)) if ply else None,
        "ply_size": (ply.stat().st_size // 1024 // 1024) if ply else None,
        "ply_mtime": int(ply.stat().st_mtime) if ply else None,
    }


@app.get("/")
def index(request: Request):
    # 兼容「回调地址配成首页」：/ ?ticket=xxx 直接走兑换
    if request.query_params.get("ticket"):
        return do_callback(request)
    return FileResponse(str(WEB / "static" / "index.html"))


@app.get("/callback")
def callback(request: Request):
    return do_callback(request)


@app.get("/login")
def login(request: Request):
    user = request.session.get("user")
    if user:
        if user.get("must_change"):
            return RedirectResponse("/change-password", status_code=302)
        return RedirectResponse("/", status_code=302)
    return login_html(request.query_params.get("err", ""))


@app.post("/login")
def login_submit(request: Request, username: str = Form(""), password: str = Form("")):
    ip = request.client.host if request.client else "-"
    if not login_allowed(ip):
        return RedirectResponse("/login?err=locked", status_code=302)
    if not check_password(username.strip(), password):
        login_failed(ip)
        return RedirectResponse("/login?err=1", status_code=302)
    d = read_auth()
    request.session.clear()          # 防会话固定：登录成功换新会话
    request.session["user"] = {"id": "local", "username": d.get("username", "admin"),
                               "display_name": d.get("username", "admin"),
                               "is_admin": True, "auth": "local",
                               "must_change": bool(d.get("must_change"))}
    if d.get("must_change"):
        return RedirectResponse("/change-password", status_code=302)
    return RedirectResponse("/", status_code=302)


@app.get("/sso-login")
def sso_login():
    if not SSO_ON:
        raise HTTPException(404, "未配置统一登录")
    return RedirectResponse(f"{YZ_LOGIN}/login?from=id:{YZ_APP_ID}", status_code=302)


@app.get("/change-password")
def change_password(request: Request):
    user = request.session.get("user") or {}
    if not user:
        return RedirectResponse("/login", status_code=302)
    return change_password_html(request.query_params.get("err", ""))


@app.post("/change-password")
def change_password_submit(request: Request, old: str = Form(""), new: str = Form(""),
                           confirm: str = Form("")):
    user = request.session.get("user") or {}
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not check_password(user.get("username", ""), old):
        return RedirectResponse("/change-password?err=old", status_code=302)
    if len(new) < 8:
        return RedirectResponse("/change-password?err=short", status_code=302)
    if new != confirm:
        return RedirectResponse("/change-password?err=match", status_code=302)
    if new == "admin":
        return RedirectResponse("/change-password?err=same", status_code=302)
    d = read_auth()
    salt = secrets.token_bytes(16)
    d["salt"] = salt.hex()
    d["hash"] = _hash_password(new, salt)
    d["must_change"] = False
    d["updated"] = int(time.time())
    _write_auth(d)
    request.session["user"]["must_change"] = False
    return RedirectResponse("/", status_code=302)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    if SSO_ENABLED:
        return RedirectResponse(f"{YZ_LOGIN}/logout?from=id:{YZ_APP_ID}", status_code=302)
    return RedirectResponse("/login", status_code=302)


EDITOR_PAGE = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>SuperSplat 编辑</title>
<style>
body{margin:0;height:100vh;background:#05070A;color:#E4F4FF;font:14px/1.6 "PingFang SC",system-ui,sans-serif;overflow:hidden}
iframe{width:100%;height:100%;border:0;display:block;background:#05070A}
#pill{position:fixed;left:14px;top:14px;z-index:5;background:rgba(10,16,22,.92);border:1px solid rgba(0,240,255,.35);
  color:#9fd7e6;padding:8px 14px;border-radius:8px;font-family:ui-monospace,monospace;font-size:13px;max-width:70vw}
#pill b{color:#fff}
#log{position:fixed;left:14px;bottom:14px;right:14px;max-height:38vh;overflow:auto;z-index:6;display:none;
  background:rgba(8,12,17,.96);border:1px solid rgba(255,46,77,.5);color:#ffd7dd;
  padding:10px 12px;border-radius:8px;font-family:ui-monospace,monospace;font-size:12.5px;white-space:pre-wrap}
#log.on{display:block}
#log .t{color:#FF2E88}
</style></head><body>
<iframe id="f" src="about:blank"
        sandbox="allow-scripts allow-same-origin allow-forms allow-downloads"></iframe>
<div id="pill">准备加载…</div>
<div id="log"></div>
<script>
const q = new URLSearchParams(location.search);
const ALLOWED_BASE = ['/supersplat/', '/supersplat2/'];
let base = q.get('base') || '/supersplat2/';
if (!ALLOWED_BASE.includes(base)) base = '/supersplat2/';
function safePly(v) {
  if (!v || v.length > 512) return '';
  if (v.startsWith('/outputs/')) v = v.slice('/outputs/'.length);   // 兼容直接粘贴 /outputs/... 的写法
  if (v.startsWith('/') || v.includes(String.fromCharCode(92)) || v.includes('://')) return '';
  const segs = v.split('/');
  if (segs.some(x => x === '' || x === '.' || x === '..')) return '';
  if (!/\.(ply|splat|sog|ksplat|spz)$/i.test(v)) return '';
  return v;
}
const PREPLY = '';   // 由服务端按 ?scene= 注入
const ply = safePly(q.get('ply') || PREPLY || '');
const PLY_VER = q.get('v') || '';
const f = document.getElementById('f');
const pill = document.getElementById('pill');
const logBox = document.getElementById('log');
const messages = [];

function addMsg(kind, text) {
  const line = document.createElement('div');
  line.innerHTML = '<span class="t">[' + kind + ']</span> ' +
    String(text).replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
  logBox.append(line);
  logBox.classList.add('on');
  logBox.scrollTop = logBox.scrollHeight;
}

if (!ply) {
  pill.innerHTML = '<b>缺少或非法的模型路径</b>，请回管理台重新点「SuperSplat 编辑」';
} else {
  const name = ply.split('/').pop() || 'splat.ply';
  const srcUrl = '/outputs/' + ply + (PLY_VER ? '?v=' + encodeURIComponent(PLY_VER) : '');
  const esc = s => String(s).replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
  const loadUrl = new URL(base, location.origin);
  loadUrl.searchParams.set('filename', name);
  let hooked = false, t0 = 0;

  function hookConsole() {
    if (hooked) return;
    try {
      const w = f.contentWindow;
      if (w && w.document && w.location.pathname.startsWith(base)) {
        hooked = true;
        w.addEventListener('error', e => addMsg('error', (e.message || '') + ' @ ' + (e.filename || '') + ':' + (e.lineno || '')));
        w.addEventListener('unhandledrejection', e => addMsg('promise', (e.reason && (e.reason.message || e.reason)) || 'unknown'));
        const origErr = w.console.error, origWarn = w.console.warn;
        w.console.error = function (...a) { addMsg('console', a.map(String).join(' ')); origErr.apply(w.console, a); };
        w.console.warn = function (...a) { addMsg('warn', a.map(String).join(' ')); origWarn.apply(w.console, a); };
        addMsg('info', '已挂上控制台监听');
      }
    } catch (e) {}
  }

  // 先在包装页把模型下载下来（带会话），再用 blob URL 交给编辑器，
  // 避免编辑器内部 fetch 走不通，同时能看到下载进度。
  async function load() {
    try {
      pill.innerHTML = '下载 <b>' + esc(name) + '</b> …';
      const resp = await fetch(srcUrl, { credentials: 'same-origin' });
      if (!resp.ok) throw new Error('HTTP ' + resp.status + (resp.status === 401 ? '（会话过期，请重新登录管理台）' : ''));
      const total = Number(resp.headers.get('content-length')) || 0;
      let received = 0;
      const chunks = [];
      const reader = resp.body.getReader();
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        chunks.push(value); received += value.length;
        if (total) {
          const pct = Math.round(received / total * 100);
          pill.innerHTML = '下载 <b>' + esc(name) + '</b> · ' + (received / 1048576).toFixed(1) +
            ' / ' + (total / 1048576).toFixed(1) + ' MB（' + pct + '%）';
        } else {
          pill.innerHTML = '下载 <b>' + esc(name) + '</b> · ' + (received / 1048576).toFixed(1) + ' MB';
        }
      }
      const blob = new Blob(chunks);
      const burl = URL.createObjectURL(blob);
      loadUrl.searchParams.set('content', burl);
      pill.innerHTML = '已下载 ' + (received / 1048576).toFixed(1) + ' MB，正在解码… <a href="' + srcUrl + '" download="' + esc(name) + '" style="color:#00F0FF">下载文件</a>';
      f.src = loadUrl.href;
      t0 = Date.now();
      setInterval(() => {
        hookConsole();
        const sec = Math.round((Date.now() - t0) / 1000);
        if (sec > 120 && !logBox.classList.contains('on')) addMsg('info', '120 秒仍未见画面；下方会显示编辑器报错');
      }, 1000);
    } catch (e) {
      pill.innerHTML = '<b>加载失败</b>：' + esc(e.message);
      addMsg('error', e.message);
    }
  }
  load();}
</script></body></html>"""


@app.get("/editor", response_class=HTMLResponse)
def editor_page(request: Request):
    q = request.query_params
    html = EDITOR_PAGE
    scene = q.get("scene") or ""
    if scene:
        if not NAME_RE.match(scene) or not scene_dir(scene).exists():
            raise HTTPException(404, "场景不存在")
        ply = latest_ply(scene)
        if not ply:
            raise HTTPException(400, "这个场景还没有导出 ply")
        rel = str(ply.relative_to(OUT))
        html = html.replace("const PREPLY = '';", "const PREPLY = " + json.dumps(rel) + ";")
    return html


@app.get("/api/settings")
def get_settings(request: Request):
    if not (request.session.get("user") or {}):
        raise HTTPException(401, "未登录")
    s = read_settings()
    return {"gpu": s.get("gpu", 2),
            "gpus": [g for g in gpu_list() if g["index"] in (0, 1, 2)]}


@app.put("/api/settings")
def put_settings(payload: dict, request: Request):
    if not (request.session.get("user") or {}):
        raise HTTPException(401, "未登录")
    try:
        gpu = int(payload.get("gpu", 2))
    except (TypeError, ValueError):
        raise HTTPException(400, "gpu 必须是数字")
    if gpu not in (0, 1, 2):
        raise HTTPException(400, "GPU 只能是 0 / 1 / 2")
    s = read_settings()
    s["gpu"] = gpu
    write_settings(s)
    return {"ok": True, "gpu": gpu}


@app.post("/api/account/password")
def change_my_password(payload: dict, request: Request):
    user = request.session.get("user") or {}
    if not user:
        raise HTTPException(401, "未登录")
    if user.get("auth") != "local":
        raise HTTPException(403, "统一登录用户请到 yz-login 修改密码")
    old = payload.get("old") or ""
    new = payload.get("new") or ""
    if not check_password(user.get("username", ""), old):
        raise HTTPException(400, "当前密码不正确")
    if len(new) < 8:
        raise HTTPException(400, "新密码至少 8 位")
    d = read_auth()
    salt = secrets.token_bytes(16)
    d["salt"] = salt.hex()
    d["hash"] = _hash_password(new, salt)
    d["must_change"] = False
    d["updated"] = int(time.time())
    _write_auth(d)
    request.session["user"]["must_change"] = False
    return {"ok": True}


@app.get("/api/me")
def me(request: Request):
    u = request.session.get("user")
    return {"user": u, "sso": SSO_ON, "sso_enabled": SSO_ENABLED, "mode": AUTH_MODE,
            "must_change": bool((u or {}).get("must_change")),
            "app_id": YZ_APP_ID, "version": APP_VERSION}


VIEWER_PAGE = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>3D 查看器</title>
<style>
body{margin:0;font:15px/1.6 -apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:#0f1115;color:#e6e9ef}
header{padding:10px 16px;border-bottom:1px solid #262b36;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
a{color:#4c8dff}.hint{color:#9aa4b2;font-size:13px}
iframe{width:100%;height:calc(100vh - 56px);border:0;display:block;background:#000}
code{background:#171a21;padding:1px 5px;border-radius:4px}
#down{display:none;padding:60px 24px;text-align:center;color:#cfd6e4}
#down h2{font-size:19px;margin:0 0 10px;color:#fff}
#down p{margin:6px 0}
</style></head><body>
<header>
  <b>3D 查看器（Viser）</b>
  <span class="hint">左键拖拽旋转 · 右键拖拽平移 · 滚轮缩放 · 右侧面板可调渲染参数</span>
  <a href="/">← 返回管理台</a>
  <span id="st" class="hint"></span>
</header>
<div id="up" style="display:none;padding:60px 24px;text-align:center">
  <h2>查看器运行中</h2>
  <p class="hint">当前页面是 HTTPS，浏览器不允许嵌入 HTTP 的查看器（混合内容），请在新窗口打开。</p>
  <p><a id="ext" href="#" target="_blank" rel="noopener" style="display:inline-block;margin-top:10px;padding:10px 18px;background:#4c8dff;color:#fff;border-radius:8px;text-decoration:none;font-weight:600">打开查看器（新窗口）</a></p>
</div>
<div id="down">
  <h2>查看器当前没有运行</h2>
  <p class="hint">查看器（7007）只在「训练中」或点了「查看」之后才会启动。</p>
  <p><a href="/">回到管理台</a> → 进入场景 → 点「<b>训练</b>」或「<b>查看</b>」</p>
  <p class="hint" id="retry">5 秒后自动重试…</p>
</div>
<iframe id="v" src="about:blank" style="display:none"></iframe>
<script>
const qs = new URLSearchParams(location.search);
const scene = qs.get('scene') || '';
let autoStarted = false;

async function check() {
  try {
    const r = await fetch('/api/viewer-status');
    if (r.status === 401) { location.href = '/login'; return; }
    const d = await r.json();
    if (d.running) {
      document.getElementById('down').style.display = 'none';
      if (location.protocol === 'https:') {
        document.getElementById('up').style.display = 'block';
        document.getElementById('ext').href = location.protocol.replace('https', 'http') + '//' + location.hostname + ':7007/';
        document.getElementById('st').textContent = '运行中';
        setTimeout(check, 30000);
        return;
      }
      const f = document.getElementById('v');
      if (f.style.display === 'none') { f.src = location.protocol + '//' + location.hostname + ':7007/'; f.style.display = 'block'; }
      document.getElementById('st').textContent = '运行中';
      setTimeout(check, 30000);
    } else {
      document.getElementById('v').style.display = 'none';
      document.getElementById('down').style.display = 'block';
      document.getElementById('st').textContent = '未运行';
      if (scene && !autoStarted) {
        autoStarted = true;
        const box = document.getElementById('down');
        const btn = document.createElement('button');
        btn.textContent = '启动查看器（' + scene + '）';
        btn.style.cssText = 'margin-top:12px;padding:8px 18px;background:#1F5AE0;color:#fff;border:0;border-radius:8px;cursor:pointer;font:inherit';
        btn.onclick = async () => {
          btn.disabled = true;
          document.getElementById('retry').textContent = '正在启动查看器…';
          try {
            const r2 = await fetch('/api/scenes/' + encodeURIComponent(scene) + '/run/viewer', { method: 'POST' });
            if (!r2.ok) {
              const e = await r2.json().catch(() => ({}));
              document.getElementById('retry').textContent = '启动失败：' + (e.detail || r2.status);
              btn.disabled = false;
            }
          } catch (e) {
            document.getElementById('retry').textContent = '启动失败：' + e.message;
            btn.disabled = false;
          }
        };
        box.append(btn);
      }
      setTimeout(check, 5000);
    }
  } catch (e) { setTimeout(check, 5000); }
}
check();
</script>
</body></html>"""


@app.get("/api/container-log")
def container_log(request: Request, tail: int = 300):
    ensure_admin(request)
    """容器整体日志（docker logs），用于看容器启动/所有进程的输出"""
    try:
        r = subprocess.run(["docker", "logs", "--tail", str(max(10, min(tail, 2000))), CONTAINER],
                           capture_output=True, text=True, timeout=15)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"读取容器日志失败：{e!r}")
    out = (r.stdout or "") + (r.stderr or "")
    return PlainTextResponse(out)


@app.get("/api/viewer-status")
def viewer_status():
    # 注意：不能只做 TCP connect —— docker-proxy 会接受连接，即使容器内没进程监听
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{VIEWER_PORT}/", timeout=2) as r:
            return {"running": r.status == 200}
    except Exception:
        return {"running": False}


@app.get("/viewer", response_class=HTMLResponse)
def viewer_page():
    return VIEWER_PAGE


@app.get("/api/state")
def state():
    with _lock:
        cur = job_summary(_jobs.get(_current["id"]))
        joblist = [job_summary(j) for j in
                   sorted(_jobs.values(), key=lambda j: j.get("started") or 0, reverse=True)[:20]]
    scenes = []
    if DATA.exists():
        for d in sorted(DATA.iterdir()):
            if d.is_dir() and ((d / "upload").exists() or (d / "images").exists()):
                scenes.append(scene_info(d.name))
    return {"container_running": container_running(), "gpu_ok": gpu_ok(),
            "supersplat": SUPERSPLAT_DIR.is_dir() and (SUPERSPLAT_DIR / "index.html").exists(),
            "supersplat2": SUPERSPLAT2_DIR.is_dir() and (SUPERSPLAT2_DIR / "index.html").exists(),
            "viewer": f"http://{{host}}:{VIEWER_PORT}",
            "current": cur, "jobs": joblist, "scenes": scenes}


@app.post("/api/scenes")
def create_scene(payload: dict):
    payload = payload or {}
    display = (payload.get("name") or "").strip()
    sid = (payload.get("id") or "").strip()
    if sid and not NAME_RE.match(sid):
        raise HTTPException(400, "目录名只能用字母/数字/下划线/短横线（≤40）")
    if not sid:
        sid = slugify(display)
    if not display:
        display = sid
    if not display:
        raise HTTPException(400, "请填写项目名称")
    d = scene_dir(sid)
    if d.exists():
        raise HTTPException(409, f"目录 {sid} 已存在")
    (d / "upload").mkdir(parents=True)
    os.chown(d, 1000, 1000)
    write_meta(sid, display)
    return scene_info(sid)


@app.delete("/api/scenes/{name}")
def delete_scene(name: str, request: Request):
    ensure_admin(request)
    if not NAME_RE.match(name):
        raise HTTPException(400, "非法名字")
    if not scene_dir(name).exists():
        raise HTTPException(404, "场景不存在")
    with _lock:
        busy = [j for j in _jobs.values()
                if j.get("scene") == name and j.get("status") in ("starting", "running")]
        if busy:
            raise HTTPException(409, "该场景有任务在跑，先等它结束")
    for p in (scene_dir(name), out_dir(name)):
        if p.exists():
            shutil.rmtree(p)
    # 旧版任务日志（/opt/nerfstudio-web/logs/<场景>-<动作>-<jid>.log），只删属于本场景的
    for f in LOGS.glob(f"{name}-*"):
        if not f.is_file():
            continue
        stem = f.name.rsplit(".", 1)[0]
        if stem.split("-", 1)[0] == name:
            try:
                f.unlink()
            except OSError:
                pass
    # 内存里的任务历史移除；若当前任务正指向被删场景，清空当前
    with _lock:
        for jid, j in list(_jobs.items()):
            if j.get("scene") == name:
                _jobs.pop(jid, None)
        if _current["id"] not in _jobs:
            _current["id"] = None
    return {"ok": True}


@app.post("/api/scenes/{name}/conflicts/resolve")
def resolve_conflicts(name: str, payload: dict):
    if not NAME_RE.match(name):
        raise HTTPException(400, "非法名字")
    token = (payload or {}).get("token", "")
    action = (payload or {}).get("action", "rename")   # overwrite | rename | skip
    if not token or "/" in token or ".." in token:
        raise HTTPException(400, "非法 token")
    stash = scene_dir(name) / ".pending" / token
    if not stash.is_dir():
        raise HTTPException(404, "没有待处理的冲突")
    up = scene_dir(name) / "upload"
    hashes = load_hashes(name)
    res = {"overwritten": 0, "renamed": 0, "skipped": 0}
    for p in sorted(stash.iterdir()):
        if not p.is_file():
            continue
        fn = p.name
        dst = up / fn
        if action == "skip":
            p.unlink(missing_ok=True)
            res["skipped"] += 1
            continue
        if action == "overwrite" or not dst.exists():
            os.replace(p, dst)
            hashes[fn] = sha256_file(dst)
            make_thumb(name, dst)
            res["overwritten"] += 1
        else:
            base, ext = os.path.splitext(fn)
            k = 2
            while (up / f"{base}_{k}{ext}").exists():
                k += 1
            nd = up / f"{base}_{k}{ext}"
            os.replace(p, nd)
            hashes[nd.name] = sha256_file(nd)
            make_thumb(name, nd)
            res["renamed"] += 1
    shutil.rmtree(stash, ignore_errors=True)
    save_hashes(name, hashes)
    return res


@app.get("/api/scenes/{name}/params")
def get_scene_params(name: str):
    if not NAME_RE.match(name):
        raise HTTPException(400, "非法名字")
    if not scene_dir(name).exists():
        raise HTTPException(404, "没有这个场景")
    return {"params": read_scene_params(name)}


@app.put("/api/scenes/{name}/params")
def put_scene_params(name: str, payload: dict):
    """场景级参数：随场景保存，多人/多浏览器看到的是同一份"""
    if not NAME_RE.match(name):
        raise HTTPException(400, "非法名字")
    if not scene_dir(name).exists():
        raise HTTPException(404, "没有这个场景")
    data = validate_scene_params(payload)
    # 只合并本次提交的部分（例如只改位姿参数时不动训练参数）
    merged = {**read_scene_params(name), **data}
    p = scene_params_path(name)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, json.dumps(merged, ensure_ascii=False, indent=2).encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, p)
    return {"ok": True, "params": merged}


@app.get("/api/scenes/{name}/images")
def scene_images(name: str):
    if not NAME_RE.match(name):
        raise HTTPException(400, "非法名字")
    if not scene_dir(name).exists():
        raise HTTPException(404, "没有这个场景")
    items = []
    for p in list_images(name):
        st = p.stat()
        qn, qf = urllib.parse.quote(name), urllib.parse.quote(p.name)
        items.append({"name": p.name, "size": st.st_size,
                      "url": f"/media/{qn}/{qf}",
                      "thumb": f"/media/{qn}/thumb/{qf}"})
    return {"count": len(items), "images": items}


def clear_scene_data(name: str) -> dict:
    """清空场景的素材与结果：照片、缩略图、源视频、位姿产物、训练输出、临时 stage。
    保留：场景目录本身、meta.json（显示名）、params.json（参数）、空的 logs/。"""
    d = scene_dir(name)
    stats = {"photos": 0, "videos": 0, "runs": 0}

    def count_files(p: Path) -> int:
        try:
            return sum(1 for f in p.iterdir() if f.is_file())
        except OSError:
            return 0

    if (d / "upload").is_dir():
        stats["photos"] = len(list_images(name))
    if (d / "videos").is_dir():
        stats["videos"] = count_files(d / "videos")

    # 照片/缩略图/视频/位姿目录整体清掉，再建空目录（上传与任务路径继续可用）
    for sub in ("upload", "thumbs", "videos", "images", "images_2", "images_4",
                "images_8", "colmap"):
        p = d / sub
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            try:
                p.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
    for fn in ("transforms.json", "sparse_pc.ply", "dataparser_transforms.json", "hashes.json"):
        try:
            (d / fn).unlink(missing_ok=True)
        except OSError:
            pass

    # 训练用的临时数据目录 data/_train/<场景>-<时间>
    stage_root = DATA / "_train"
    if stage_root.is_dir():
        for p in stage_root.glob(name + "-*"):
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)

    # 训练结果：outputs/<场景>/<时间>/（模型、ply、导出）；logs 目录保留但清空
    o = out_dir(name)
    if o.is_dir():
        for p in o.iterdir():
            if p.name == "logs":
                continue
            if p.is_dir():
                stats["runs"] += 1
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    p.unlink()
                except OSError:
                    pass
        lg = o / "logs"
        if lg.is_dir():
            for f in lg.iterdir():
                if f.is_file():
                    try:
                        f.unlink()
                    except OSError:
                        pass
    return stats


@app.delete("/api/scenes/{name}/images")
def delete_all_images(name: str, request: Request):
    """清空场景：照片、源视频、位姿（COLMAP）、训练结果全部删除；场景与参数保留"""
    ensure_admin(request)
    if not NAME_RE.match(name):
        raise HTTPException(400, "非法名字")
    if not scene_dir(name).exists():
        raise HTTPException(404, "没有这个场景")
    # 有任务在跑或正在上传/抽帧时不清理，避免删一半
    with _lock:
        busy = any(j.get("status") == "running" and j.get("scene") == name
                   for j in _jobs.values())
    if busy:
        raise HTTPException(409, "这个场景有任务在运行，先停止再清空")
    up = scene_dir(name) / "upload"
    if up.is_dir() and any(p.name.startswith(".ingest-") for p in up.iterdir()):
        raise HTTPException(409, "这个场景正在上传/抽帧，完成后再清空")

    stats = clear_scene_data(name)
    return {"ok": True, "deleted": stats["photos"], "videos": stats["videos"],
            "runs": stats["runs"], "images": 0, "processed": False}


@app.delete("/api/scenes/{name}/images/{fname}")
def delete_image(name: str, fname: str, request: Request):
    ensure_admin(request)
    if not NAME_RE.match(name) or "/" in fname or ".." in fname:
        raise HTTPException(400, "非法路径")
    p = source_dir(name) / os.path.basename(fname)
    if not p.is_file() or p.suffix.lower() not in IMG_EXT:
        raise HTTPException(404, "照片不存在")
    p.unlink()
    hh = load_hashes(name)
    if hh.pop(p.name, None) is not None:
        save_hashes(name, hh)
    return {"ok": True, "images": len(list_images(name)),
            "processed": (scene_dir(name) / "transforms.json").exists()}


@app.get("/media/{name}/thumb/{fname}")
def media_thumb(name: str, fname: str):
    if not NAME_RE.match(name) or "/" in fname or ".." in fname:
        raise HTTPException(400, "非法路径")
    src = source_dir(name) / os.path.basename(fname)
    if not src.is_file():
        raise HTTPException(404, "图片不存在")
    t = thumbs_dir(name) / (src.stem + ".jpg")
    if not t.exists():
        make_thumb(name, src)          # 老场景首次访问时补生成
    return FileResponse(str(t if t.exists() else src))


@app.get("/media/{name}/{fname}")
def media(name: str, fname: str):
    if not NAME_RE.match(name) or "/" in fname or ".." in fname:
        raise HTTPException(400, "非法路径")
    p = source_dir(name) / os.path.basename(fname)
    if not p.is_file():
        raise HTTPException(404, "图片不存在")
    return FileResponse(str(p))


def _ffprobe_info(container_path: str):
    """返回 (format_name, duration)，格式不认识就抛 ValueError"""
    try:
        r = subprocess.run(["docker", "exec", CONTAINER, "ffprobe", "-v", "error",
                            "-show_entries", "format=format_name,duration", "-of", "json", container_path],
                           capture_output=True, text=True, timeout=30)
        info = json.loads(r.stdout or "{}").get("format", {})
        fmt = (info.get("format_name") or "").lower()
        dur = float(info.get("duration") or 0)
    except Exception:  # noqa: BLE001
        raise ValueError("无法解析视频")
    if not any(fmt.startswith(x) for x in ALLOWED_FORMATS):
        raise ValueError(f"不支持的视频格式：{fmt or 'unknown'}")
    if not (0.5 <= dur <= 6 * 3600):
        raise ValueError("视频时长异常")
    return fmt, dur


def _video_blur_var(path: Path) -> float:
    try:
        from PIL import Image, ImageFilter
        Image.MAX_IMAGE_PIXELS = 60_000_000
        im = Image.open(path).convert("L")
        im.thumbnail((800, 800))
        lap = im.filter(ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0], scale=1))
        px = list(lap.getdata())
        m = sum(px) / len(px)
        return sum((v - m) ** 2 for v in px) / len(px)
    except Exception:  # noqa: BLE001
        return 999.0


# ---- 视频抽帧进度（前端轮询） ----
_ingest_prog: dict = {}          # token -> {stage, name, done, total, pct, ts}
_ingest_lock = threading.Lock()


def _ingest_set(token: str, **kw) -> None:
    if not token:
        return
    now = time.time()
    with _ingest_lock:
        # 顺手清掉 10 分钟前的旧条目
        for k in [k for k, v in _ingest_prog.items() if now - v.get("ts", 0) > 600]:
            _ingest_prog.pop(k, None)
        p = _ingest_prog.setdefault(token, {})
        p.update(kw)
        p["ts"] = now


def _ingest_video(sid: str, src: Path, cfg: dict, token: str = ""):
    """抽帧到独立临时目录，过滤后按唯一名移入 upload/，最后删除临时目录。

    帧数按时间间隔自适应（interval/min_frames/max_frames 来自场景参数），
    采样帧率不超过 FPS_MAX。短视频不再被拒绝。
    """
    up = scene_dir(sid) / "upload"
    up.mkdir(parents=True, exist_ok=True)
    try:
        interval = float(cfg.get("interval", FRAME_INTERVAL))
        fmin = int(cfg.get("min_frames", FRAME_MIN))
        fmax = int(cfg.get("max_frames", FRAME_MAX))
        blur_thresh = float(cfg.get("blur", 100))
    except (TypeError, ValueError):
        interval, fmin, fmax, blur_thresh = FRAME_INTERVAL, FRAME_MIN, FRAME_MAX, 100.0
    _ingest_set(token, stage="读取视频信息", name=src.name, pct=1, done=0, total=0)
    try:
        _, dur = _ffprobe_info(to_container(src))
    except ValueError as e:
        _ingest_set(token, stage="失败", name=src.name, pct=0, error=str(e))
        return {"name": src.name, "error": str(e)}
    if dur <= 0.1:
        _ingest_set(token, stage="失败", name=src.name, pct=0, error="视频时长无效")
        return {"name": src.name, "error": "视频时长无效"}
    frames_target = int(round(max(fmin, min(fmax, dur / interval))))
    fps = frames_target / dur
    if fps > FPS_MAX:                 # 短视频：帧率封顶，实际帧数相应减少
        fps = FPS_MAX
        frames_target = max(1, int(round(fps * dur)))
    if fps < 0.01:
        _ingest_set(token, stage="失败", name=src.name, pct=0, error="视频太长，无法抽帧")
        return {"name": src.name, "error": "视频太长，无法抽帧"}
    tmp = up / (".ingest-" + uuid.uuid4().hex[:8])
    tmp.mkdir()
    try:
        pattern = tmp / "f_%05d.jpg"
        cmd = ["docker", "exec", CONTAINER, "ffmpeg", "-nostdin", "-y",
               "-protocol_whitelist", "file", "-i", to_container(src),
               "-vf", f"fps={fps:.4f}", "-frames:v", str(frames_target),
               "-q:v", "2", "-progress", "pipe:1", "-nostats", to_container(pattern)]
        _ingest_set(token, stage="抽取帧", name=src.name, pct=2, done=0, total=frames_target)
        errfile = tmp / "ffmpeg.log"
        started = time.time()
        with open(errfile, "w") as ef:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=ef, text=True)
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    line = line.strip()
                    if line.startswith("frame="):
                        try:
                            done = int(line.split("=", 1)[1])
                        except ValueError:
                            continue
                        pct = 2 + 53 * min(1.0, done / max(1, frames_target))
                        _ingest_set(token, stage="抽取帧", name=src.name, done=done,
                                    total=frames_target, pct=round(pct, 1))
                    if time.time() - started > 1800:
                        proc.kill()
                        break
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
        rc = proc.wait()
        files = sorted(tmp.glob("f_*.jpg"))
        if rc != 0 or not files:
            tail = ""
            try:
                tail = errfile.read_text("utf-8", "ignore")[-200:]
            except Exception:  # noqa: BLE001
                pass
            _ingest_set(token, stage="失败", name=src.name, pct=0,
                        error="抽帧超时" if time.time() - started > 1800 else "ffmpeg 抽帧失败")
            return ({"name": src.name, "error": "抽帧超时"} if time.time() - started > 1800
                    else {"name": src.name, "error": "未抽出帧", "ffmpeg": tail})
        kept = blurred = 0
        for idx, f in enumerate(files, 1):
            if _video_blur_var(f) < blur_thresh:
                blurred += 1
            else:
                base = f"{src.stem}_{idx:05d}"
                dst = up / f"{base}.jpg"
                k = 1
                while dst.exists():
                    dst = up / f"{base}_{k}.jpg"; k += 1
                shutil.move(str(f), str(dst))
                try: os.chmod(dst, 0o644); os.chown(dst, 1000, 1000)
                except PermissionError: pass
                make_thumb(sid, dst)
                kept += 1
            _ingest_set(token, stage="过滤模糊帧", name=src.name, done=idx, total=len(files),
                        pct=round(56 + 42 * idx / max(1, len(files)), 1))
        _ingest_set(token, stage="完成", name=src.name, done=len(files), total=len(files), pct=100)
        return {"name": src.name, "duration": round(dur, 1), "fps": round(fps, 2),
                "frames": len(files), "kept": kept, "blurred": blurred}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@app.get("/api/ingest-progress/{token}")
def ingest_progress(token: str):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", token or ""):
        raise HTTPException(400, "非法 token")
    with _ingest_lock:
        p = _ingest_prog.get(token)
        return dict(p) if p else {"stage": "等待中", "pct": 0}


@app.post("/api/scenes/{name}/upload")
def upload(name: str, files: List[UploadFile] = File(...), on_conflict: str = Form("rename"),
           ingest_token: str = Form("")):
    if not NAME_RE.match(name):
        raise HTTPException(400, "非法名字")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", ingest_token or ""):
        ingest_token = ""
    d = scene_dir(name) / "upload"
    d.mkdir(parents=True, exist_ok=True)
    hashes = load_hashes(name)
    batch_token = uuid.uuid4().hex[:10]
    saved = 0
    total = 0
    existing = []
    renamed = []
    conflicts = []
    skipped = []
    videos = []
    # 抽帧参数跟随场景（上传前弹窗里可调），默认 0.35s/帧、60~400 帧、模糊阈值 100
    proc_cfg = read_scene_params(name).get("process") or {}
    try:
        frame_cfg = {
            "interval": float(proc_cfg.get("interval", FRAME_INTERVAL)),
            "min_frames": int(proc_cfg.get("min_frames", FRAME_MIN)),
            "max_frames": int(proc_cfg.get("max_frames", FRAME_MAX)),
            "blur": float(proc_cfg.get("blur", 100)),
        }
    except (TypeError, ValueError):
        frame_cfg = {"interval": FRAME_INTERVAL, "min_frames": FRAME_MIN,
                     "max_frames": FRAME_MAX, "blur": 100.0}
    frame_cfg["interval"] = max(0.1, min(5.0, frame_cfg["interval"]))
    frame_cfg["min_frames"] = max(10, min(500, frame_cfg["min_frames"]))
    frame_cfg["max_frames"] = max(frame_cfg["min_frames"], min(2000, frame_cfg["max_frames"]))
    frame_cfg["blur"] = max(0.0, min(1000.0, frame_cfg["blur"]))
    for f in files:
        fn = safe_filename(f.filename or "")
        ext = Path(fn).suffix.lower()
        if ext in VIDEO_EXT:
            vdir = scene_dir(name) / "videos"
            vdir.mkdir(parents=True, exist_ok=True)
            dstv = vdir / fn
            size = 0
            with open(dstv, "wb") as out:
                while True:
                    chunk = f.file.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    out.write(chunk)
            try: os.chown(dstv, 1000, 1000)
            except PermissionError: pass
            res = _ingest_video(name, dstv, frame_cfg, token=ingest_token)
            videos.append(res)
            saved += int(res.get("kept") or 0)
            total += size
            continue
        if ext not in IMG_EXT:
            skipped.append(fn)
            continue
        dst = d / fn
        part = d / (fn + ".part")
        fsize = 0
        oversize = False
        h = hashlib.sha256()
        try:
            with open(part, "wb") as out:
                while True:
                    chunk = f.file.read(1024 * 1024)
                    if not chunk:
                        break
                    fsize += len(chunk)
                    total += len(chunk)
                    if fsize > MAX_FILE:
                        oversize = True
                        break
                    h.update(chunk)
                    out.write(chunk)
        except Exception:
            part.unlink(missing_ok=True)
            skipped.append(fn)
            continue
        if oversize:
            part.unlink(missing_ok=True)
            skipped.append(fn + "（超过 64MB）")
            continue
        digest = h.hexdigest()
        if dst.exists():
            # 同名：用内容哈希判断，完全一样就跳过；内容不同则另存为 xxx_2.jpg
            old_hash = hashes.get(fn)
            if not old_hash:
                old_hash = sha256_file(dst)
                hashes[fn] = old_hash
            if old_hash == digest:
                part.unlink(missing_ok=True)
                existing.append(fn)
                continue
            if on_conflict == "ask":
                # 先收进暂存区，等前端问用户「覆盖 / 保留两者 / 跳过」
                stash = scene_dir(name) / ".pending" / batch_token
                stash.mkdir(parents=True, exist_ok=True)
                os.replace(part, stash / fn)
                conflicts.append({"name": fn, "token": batch_token})
                continue
            if on_conflict == "overwrite":
                os.replace(part, dst)
                hashes[fn] = digest
                make_thumb(name, dst)
                saved += 1
                continue
            base, ext = os.path.splitext(fn)
            k = 2
            while (d / f"{base}_{k}{ext}").exists():
                k += 1
            new_name = f"{base}_{k}{ext}"
            dst = d / new_name
            renamed.append({"from": fn, "to": new_name})
        os.chmod(part, 0o644)
        os.chown(part, 1000, 1000)
        os.replace(part, dst)
        hashes[dst.name] = digest
        make_thumb(name, dst)
        saved += 1
    os.chown(d, 1000, 1000)
    save_hashes(name, hashes)
    return {"saved": saved, "existing": existing, "renamed": renamed, "conflicts": conflicts,
            "skipped": skipped, "videos": videos, "bytes": total, "images": scene_info(name)["images"]}


@app.post("/api/scenes/{name}/run/{action}")
def run(action: str, request: Request, name: str, payload: dict | None = None):
    if not NAME_RE.match(name):
        raise HTTPException(400, "非法名字")
    if action not in ("process", "train", "viewer", "export"):
        raise HTTPException(400, "action 只能是 process/train/viewer/export")
    if _restarting["on"]:
        raise HTTPException(503, "容器正在重启，稍等十几秒再试")
    if not container_running():
        raise HTTPException(503, "nerfstudio 容器没在运行：systemctl start nerfstudio")
    if not gpu_ok():
        raise HTTPException(503, "容器看不到 GPU（NVML 异常），点右上角「重启容器」后再试")
    payload = payload or {}
    sdir = scene_dir(name)
    log_path: Path | None = None
    if action in ("process", "train") and not list_images(name):
        raise HTTPException(400, "还没有上传照片")
    if action in ("train", "viewer", "export") and not (sdir / "transforms.json").exists():
        raise HTTPException(400, "还没做 COLMAP 位姿处理（先跑 process）")

    if action == "process":
        inner = None    # 清理旧产物必须等并发检查通过后、持锁再做，见下方 with _lock
    elif action == "train":
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        steps = int(payload.get("steps") or 30000)
        quality = (payload.get("quality") or "hd").lower()   # std / hd / full
        if quality not in ("std", "hd", "full"):
            raise HTTPException(400, "quality 只能是 std / hd / full")
        if not (500 <= steps <= 200000):
            raise HTTPException(400, "steps 需在 500~200000 之间")
        model_name = (payload.get("model") or "splatfacto").lower()
        if model_name not in ("splatfacto", "splatfacto-big"):
            raise HTTPException(400, "model 只能是 splatfacto / splatfacto-big")
        extra_args = ""
        if payload.get("cull", True):
            extra_args += " --pipeline.model.cull-alpha-thresh 0.005 --pipeline.model.continue-cull-post-densification False"
        if payload.get("scale_reg", True):
            extra_args += " --pipeline.model.use-scale-regularization True"
        if quality == "std":
            data_root = sdir
        else:
            # 通过"临时数据目录 + 符号链接"控制 nerfstudio 的自动降采样档位：
            # 只有 images/           → 原图（full）
            # images/ + images_2/    → 1/2（hd）
            stage = DATA / "_train" / f"{name}-{ts}"
            if stage.exists():
                shutil.rmtree(stage)
            stage.mkdir(parents=True)
            shutil.copy2(sdir / "transforms.json", stage / "transforms.json")
            # 用相对符号链接（容器里挂载点是 /workspace，绝对路径会失效）
            os.symlink(Path("..") / ".." / name / "images", stage / "images")
            if quality == "hd" and (sdir / "images_2").exists():
                os.symlink(Path("..") / ".." / name / "images_2", stage / "images_2")
            for extra in ("sparse_pc.ply", "dataparser_transforms.json"):
                if (sdir / extra).exists():
                    shutil.copy2(sdir / extra, stage / extra)
            data_root = stage
        inner = (f"ns-train {model_name} --data {shlex.quote(to_container(data_root))} "
                 f"--output-dir {shlex.quote(to_container(out_dir(name) / ts))} "
                 f"--max-num-iterations {steps}{extra_args} "
                 f"--viewer.quit-on-train-completion True --vis viewer")
    elif action == "viewer":
        cfg = latest_config(name)
        if not cfg:
            raise HTTPException(400, "还没有训练结果")
        log_path = out_dir(name) / "viewer.log"
        inner = (f"exec ns-viewer --load-config {shlex.quote(to_container(cfg))} "
                 f"> {shlex.quote(to_container(log_path))} 2>&1")
    else:  # export
        cfg = latest_config(name)
        if not cfg:
            raise HTTPException(400, "还没有训练结果")
        inner = (f"ns-export gaussian-splat --load-config {shlex.quote(to_container(cfg))} "
                 f"--output-dir {shlex.quote(to_container(cfg.parent / 'export'))}")

    if action == "process":
        src = source_dir(name)
        pargs = []
        match = (payload.get("match") or "auto").lower()
        if match == "auto":
            # 有视频抽帧的场景用 sequential（有序帧），否则 vocab_tree
            match = "sequential" if (sdir / "videos").exists() else "vocab_tree"
        if match in ("sequential", "exhaustive", "vocab_tree"):
            pargs += ["--matching-method", match]
        cam = (payload.get("camera") or "perspective").lower()
        if cam in ("perspective", "fisheye", "equirectangular", "pinhole", "simple_pinhole"):
            pargs += ["--camera-type", cam]
        if payload.get("refine") is False:
            pargs.append("--no-refine-intrinsics")
        crop = payload.get("crop") or []
        if isinstance(crop, list) and len(crop) == 4:
            try:
                vals = [float(x) for x in crop]
            except (TypeError, ValueError):
                raise HTTPException(400, "crop 必须是 4 个 0~0.4 的数字")
            # 越界直接拒绝，不悄悄截断——截断会让用户以为参数生效了，实际被改了值
            if any(v < 0 or v > 0.4 for v in vals):
                raise HTTPException(400, "crop 每项需在 0~0.4 之间（即最多裁 40%）")
            if any(vals):
                pargs += ["--crop-factor"] + [f"{v:.3f}" for v in vals]
        try:
            ds = int(payload.get("downscales") or 3)
        except (TypeError, ValueError):
            raise HTTPException(400, "downscales 必须是整数")
        if not (0 <= ds <= 6):
            raise HTTPException(400, "downscales 需在 0~6 之间")
        pargs += ["--num-downscales", str(ds)]
        if payload.get("gpu") is False:
            pargs.append("--no-gpu")
        inner = (f"ns-process-data images --data {shlex.quote(to_container(src))} "
                 f"--output-dir {shlex.quote(to_container(sdir))} "
                 + " ".join(shlex.quote(a) for a in pargs))
    gpu = read_settings().get("gpu", 2)
    cmd = ["docker", "exec", "-d", "-e", f"CUDA_VISIBLE_DEVICES={gpu}", CONTAINER, "sh", "-c", inner]

    u = request.session.get("user") or {}
    who = u.get("display_name") or u.get("username") or "管理员"
    ACT_CN = {"process": "生成位姿", "train": "训练", "viewer": "查看", "export": "导出"}

    with _lock:
        cur_id = _current["id"]
        cur = _jobs.get(cur_id) if cur_id else None
        # 查看器不占「单任务」位：只有生成位姿/训练/导出互斥
        if action != "viewer" and cur and cur.get("status") == "running" and cur.get("action") != "viewer":
            raise HTTPException(
                409,
                f"{cur.get('user') or '有人'} 正在跑「{ACT_CN.get(cur['action'], cur['action'])} · {cur['scene']}」，"
                f"同一时间只能跑一个训练类任务，请等他结束（或让他点「停止」）")
        if action == "process":
            _cleanup_previous_outputs(name)
        # 启动训练类任务前，让独立的查看器让位，把 7007 留给训练自带的查看器
        viewers_to_stop = []
        if action != "viewer":
            for j in _jobs.values():
                if j.get("action") == "viewer" and j.get("status") == "running":
                    j["stopped"] = True
                    j["status"] = "stopped"
                    j["message"] = "已让位给新的训练任务"
                    viewers_to_stop.append(j)
        jid = uuid.uuid4().hex[:12]
        exit_path = None
        if action != "viewer":
            jd = out_dir(name) / "logs"
            jd.mkdir(parents=True, exist_ok=True)
            try:
                os.chown(jd, 1000, 1000)
            except PermissionError:
                pass
            log_path = jd / f"{jid}-{action}.log"
            exit_path = jd / f"{jid}-{action}.exit"
            try:
                (jd / f"{jid}.owner").write_text(who, "utf-8")
            except OSError:
                pass
        job = {"id": jid, "scene": name, "scene_name": scene_display(name), "action": action, "status": "starting",
               "log": str(log_path), "cmd": cmd, "started": time.time(), "ended": None,
               "returncode": None, "message": "", "user": who}
        _jobs[jid] = job
        if action != "viewer":
            _current["id"] = jid

    if viewers_to_stop:
        _stop_standalone_viewers()
    if action == "viewer":
        if _viewer_up():
            with _lock:
                job["status"] = "failed"
                job["message"] = "查看器已在运行（可能由训练任务提供），直接打开即可"
                job["ended"] = time.time()
            return job_summary(job)
        _start_viewer(job, log_path)
    else:
        _start_detached(job, inner, log_path, exit_path)
    return job_summary(job)


def _start_detached(job, inner: str, log_path: Path, exit_path: Path):
    """在容器内以后台方式执行（docker exec -d），关浏览器/重启 web 都不影响任务"""
    sh = (f"{inner} > {shlex.quote(to_container(log_path))} 2>&1; "
          f"echo $? > {shlex.quote(to_container(exit_path))}")
    job["status"] = "running"
    gpu = read_settings().get("gpu", 2)   # 设置里选的 GPU（默认 2）
    try:
        subprocess.run(["docker", "exec", "-d", "-e", f"CUDA_VISIBLE_DEVICES={gpu}", CONTAINER, "sh", "-c", sh],
                       capture_output=True, text=True, timeout=30, check=True)
    except Exception as e:  # noqa: BLE001
        job["status"] = "failed"
        job["message"] = f"启动失败：{e!r}"[:300]
        job["ended"] = time.time()
        with _lock:
            if _current["id"] == job["id"]:
                _current["id"] = None
        return

    threading.Thread(target=_watch_detached, args=(job, exit_path), daemon=True).start()


def check_process_quality(name: str) -> tuple[bool, str]:
    """COLMAP 退出码 0 不代表位姿可用：检查 transforms.json 实际匹配帧数。
    低于照片数的 20%（至少 10 张）判为失败，避免界面误报「已完成」。"""
    t = scene_dir(name) / "transforms.json"
    if not t.exists():
        return False, "没有生成 transforms.json，位姿失败"
    try:
        n = len(json.loads(t.read_text("utf-8")).get("frames", []))
    except Exception:  # noqa: BLE001
        return False, "transforms.json 无法解析"
    photos = len(list_images(name))
    need = max(10, int(photos * 0.2)) if photos else 10
    if n < need:
        return False, f"COLMAP 只匹配到 {n}/{photos} 张（需 ≥{need}），位姿不可用，请检查素材或换匹配方式"
    return True, f"匹配 {n}/{photos} 张"


def _watch_detached(job, exit_path: Path):
    for _ in range(30):
        time.sleep(1)
        if job.get("stopped") or exit_path.exists():
            break
    missing_since = None
    while not job.get("stopped") and not exit_path.exists():
        st = _proc_state(job)
        if st is False:
            missing_since = missing_since or time.time()
            if time.time() - missing_since > 15:
                # 进程没了也没写退出码：容器被重启 / 被杀
                job["ended"] = time.time()
                job["status"] = "failed"
                job["message"] = "任务进程已消失（未写退出码，可能容器被重启）"
                with _lock:
                    if _current["id"] == job["id"]:
                        _current["id"] = None
                return
        else:
            missing_since = None
        time.sleep(3)
    rc = None
    try:
        rc = int(exit_path.read_text().strip())
    except Exception:  # noqa: BLE001
        pass
    # 注意：.exit 要保留，作为「这个任务已结束」的持久标记；
    # 删掉的话，服务重启时会把旧日志当成还在跑的任务复活
    job["ended"] = time.time()
    job["returncode"] = rc
    if job.get("stopped"):
        job["status"] = "stopped"
        job["message"] = "已手动停止"
    elif rc == 0:
        if job.get("action") == "process":
            ok, msg = check_process_quality(job.get("scene") or "")
            job["status"] = "succeeded" if ok else "failed"
            job["message"] = msg
        else:
            job["status"] = "succeeded"
    else:
        job["status"] = "failed"
        job["message"] = f"退出码 {rc}"
    with _lock:
        if _current["id"] == job["id"]:
            _current["id"] = None


PATTERNS = {"train": "[n]s-train", "process": "[n]s-process-data|[c]olmap", "export": "[n]s-export"}


def _cleanup_previous_outputs(name: str) -> None:
    """重新生成位姿前，把上一次产物挪到 _old/，避免旧照片混进新的 COLMAP。
    只挪生成物：只有存在 upload/ 时，images/ 才是 ns-process-data 的副本。"""
    sdir = scene_dir(name)
    subs = ["colmap", "transforms.json", "images_2", "images_4", "images_8",
            "dataparser_transforms.json"]
    if (sdir / "upload").exists():
        subs.insert(0, "images")
    old_dir = sdir / "_old" / ("process-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    moved = False
    for sub in subs:
        src = sdir / sub
        if src.exists():
            old_dir.mkdir(parents=True, exist_ok=True)
            try:
                shutil.move(str(src), str(old_dir / sub))
                moved = True
            except OSError:
                pass
    if moved:
        try:
            subprocess.run(["chown", "-R", "1000:1000", str(old_dir)], timeout=30)
        except Exception:  # noqa: BLE001
            pass


def _proc_state(job):
    """True=这个任务还有活进程；False=确认没有；None=无法判断（容器没起来/超时）

    按 job 的 jid 过滤命令行：命令行里带 <jid>-<action>.log，避免不同场景的任务互相干扰。
    """
    if isinstance(job, dict):
        action, jid = job.get("action"), job.get("id")
    else:
        action, jid = job, None
    pat = PATTERNS.get(action) if action else None
    if not pat:
        return False
    if not container_running():
        return None
    try:
        # 注意：pgrep 也会匹配到僵尸进程（Z），必须过滤掉，否则会把结束的任务当成在跑
        if jid:
            cmd = f"ps -eo stat=,args= | grep -F '{jid}-{action}' | grep -v '^Z' | grep -q ."
        else:
            cmd = f"ps -eo stat=,args= | grep -E '{pat}' | grep -v '^Z' | grep -q ."
        r = subprocess.run(["docker", "exec", CONTAINER, "sh", "-c", cmd],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            return True
        if r.returncode == 1:
            return False
        return None
    except Exception:  # noqa: BLE001
        return None


def _recover_jobs():
    """服务重启后，把仍在容器里跑的任务认回来（日志已落盘，只看有没有 .exit）"""
    for sc in OUT.glob("*"):
        ld = sc / "logs"
        if not ld.is_dir():
            continue
        for logf in ld.glob("*.log"):
            base = logf.stem
            if "-" not in base:
                continue
            jid, action = base.split("-", 1)
            exitf = ld / (base + ".exit")
            if exitf.exists():
                continue
            try:
                mt = logf.stat().st_mtime
            except OSError:
                continue
            if time.time() - mt > 12 * 3600:
                continue
            state = _proc_state({"action": action, "id": jid})
            if state is not True:
                continue            # 只认领确认还在跑的进程；历史/僵尸日志一律不恢复
            with _lock:
                if jid in _jobs:
                    continue        # 已经恢复过，别重复
            try:
                owner = (ld / f"{jid}.owner").read_text("utf-8").strip() or "（重启前发起）"
            except Exception:  # noqa: BLE001
                owner = "（重启前发起）"
            job = {"id": jid, "scene": sc.name, "action": action, "status": "running",
                   "log": str(logf), "cmd": [], "started": mt, "ended": None,
                   "returncode": None, "message": "（服务重启后恢复）", "user": owner}
            with _lock:
                _jobs[jid] = job
                if _current["id"] is None:
                    _current["id"] = jid
            threading.Thread(target=_watch_detached, args=(job, exitf), daemon=True).start()


def _recover_loop():
    # 启动时 docker 可能还没就绪，定期再扫一遍；_recover_jobs 内部按 jid 去重
    while True:
        time.sleep(120)
        try:
            _recover_jobs()
        except Exception:  # noqa: BLE001
            pass


def _stop_standalone_viewers() -> None:
    """停掉独立查看器进程（训练自带的 viewer 由 ns-train 提供，不受影响）"""
    try:
        subprocess.run(["docker", "exec", CONTAINER, "sh", "-c", "pkill -f '[b]in/ns-viewer'"],
                       capture_output=True, text=True, timeout=10)
    except Exception:  # noqa: BLE001
        pass


def _viewer_up() -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{VIEWER_PORT}/", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def _start_viewer(job, log_path: Path):
    """分离模式启动 ns-viewer，并用探针跟踪 7007 的存活状态"""
    job["status"] = "running"
    try:
        subprocess.run(job["cmd"], capture_output=True, text=True, timeout=30, check=True)
    except Exception as e:  # noqa: BLE001
        job["status"] = "failed"
        job["message"] = f"启动失败：{e!r}"[:300]
        job["ended"] = time.time()
        with _lock:
            if _current["id"] == job["id"]:
                _current["id"] = None
        return

    def watch():
        up = False
        for _ in range(60):
            time.sleep(1)
            if job.get("stopped"):
                break
            if _viewer_up():
                up = True
                break
        while not job.get("stopped") and _viewer_up():
            time.sleep(3)
        job["ended"] = time.time()
        if job.get("stopped"):
            job["status"] = "stopped"
            job["message"] = "查看器已停止"
        else:
            job["status"] = "succeeded" if up else "failed"
            job["message"] = "查看器已退出"
        with _lock:
            if _current["id"] == job["id"]:
                _current["id"] = None

    threading.Thread(target=watch, daemon=True).start()


def _worker(job, cmd, log_path: Path):
    try:
        job["status"] = "running"
        with open(log_path, "wb") as f:
            f.write(("$ " + " ".join(cmd) + "\n\n").encode())
            f.flush()
            p = subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
            job["pid"] = p.pid
            job["_proc"] = p
            rc = p.wait()
        job["returncode"] = rc
        job["status"] = "succeeded" if rc == 0 else "failed"
        if job.get("stopped"):
            job["status"] = "stopped"
            job["message"] = "已手动停止"
    except Exception as e:  # noqa: BLE001
        job["status"] = "failed"
        job["message"] = repr(e)[:300]
    finally:
        job["ended"] = time.time()
        with _lock:
            if _current["id"] == job["id"]:
                _current["id"] = None


@app.get("/api/jobs/{jid}")
def job(jid: str):
    with _lock:
        j = _jobs.get(jid)
    if not j:
        raise HTTPException(404, "没有这个任务")
    return job_summary(j)


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
TRAIN_STEP_RE = re.compile(r"^\s*(\d+)\s+\((\d+(?:\.\d+)?)%\)", re.M)
PROC_STAGES = [
    ("Done refining intrinsics", 95.0, "精化相机内参"),
    ("Done COLMAP bundle adjustment", 85.0, "光束法平差"),
    ("Done matching COLMAP features", 60.0, "特征匹配"),
    ("Done extracting COLMAP features", 35.0, "特征提取"),
    ("Copying images", 10.0, "复制照片"),
]


def _tail_text(path: Path, limit: int = 200_000) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - limit))
            return ANSI_RE.sub("", f.read().decode("utf-8", "ignore"))
    except Exception:  # noqa: BLE001
        return ""


@app.get("/api/jobs/{jid}/progress")
def job_progress(jid: str):
    with _lock:
        j = _jobs.get(jid)
    if not j:
        raise HTTPException(404, "没有这个任务")
    action, status = j.get("action"), j.get("status")
    txt = _tail_text(Path(j["log"]))
    pct, stage = None, ""
    if action == "train":
        hits = TRAIN_STEP_RE.findall(txt)
        if hits:
            step, p = hits[-1]
            pct, stage = float(p), f"第 {step} 步"
        elif txt:
            if "Caching / undistorting" in txt:
                # 403 张大图去畸变要几分钟且没有百分比输出，按时间给个感知
                elapsed = time.time() - (j.get("started") or time.time())
                pct = min(12.0, 2.0 + max(0.0, elapsed) / 60.0)
                mm, ss = divmod(int(max(0, elapsed)), 60)
                stage = f"缓存 / 去畸变图像（CPU，已运行 {mm} 分 {ss} 秒）"
            else:
                pct, stage = 2.0, "加载模型 / 初始化"
    elif action == "export":
        if "Writing" in txt or "writing" in txt or "Exporting" in txt:
            pct, stage = 80.0, "写入 ply 文件"
        elif "Done loading checkpoint" in txt:
            pct, stage = 55.0, "已加载权重，准备导出"
        elif "Loading latest checkpoint" in txt or txt:
            pct, stage = 20.0, "加载模型权重"
        else:
            pct, stage = 5.0, "准备中"
    elif action == "process":
        phases = [("Copying images", 2.0, 10.0, "复制照片"),
                  ("Extracting features", 10.0, 22.0, "特征提取"),
                  ("Downloading vocab tree", 22.0, 55.0, "特征匹配"),
                  ("Matching", 22.0, 55.0, "特征匹配"),
                  ("Mapping", 50.0, 82.0, "稀疏重建"),
                  ("bundle adjustment", 82.0, 90.0, "光束法平差"),
                  ("refining intrinsics", 90.0, 96.0, "内参精化")]
        best = None
        for key, lo, hi, name in phases:
            pos = txt.rfind(key)
            if pos >= 0 and (best is None or pos > best[0]):
                best = (pos, lo, hi, name)
        if best:
            pos, lo, hi, name = best
            tail = txt[pos:]
            ps = re.findall(r"(\d{1,3})%", tail)
            if ps:
                p = min(99.0, float(ps[-1]))
                pct = lo + (hi - lo) * p / 100.0
                stage = f"{name} {p:.0f}%"
            else:
                pct, stage = lo, name
        if "All DONE" in txt:
            pct, stage = 100.0, "位姿完成"
        elif "Done matching COLMAP features" in txt and status == "running":
            # 建图 / 平差阶段 COLMAP 不输出百分比，按运行时间估算，至少让进度在走
            elapsed = time.time() - (j.get("started") or time.time())
            pct = min(95.0, 60.0 + elapsed / 12.0)
            mm, ss = divmod(int(max(0, elapsed)), 60)
            stage = f"建图 / 光束法平差（CPU，已运行 {mm} 分 {ss} 秒）"
        elif pct is None:
            pct, stage = 1.0, "启动中"
        if stage and "匹配" in stage:
            try:
                import sqlite3
                db = scene_dir(j.get("scene") or "") / "colmap" / "database.db"
                if db.exists():
                    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
                    n = con.execute("select count(*) from two_view_geometries").fetchone()[0]
                    con.close()
                    stage += f"（已匹配 {n:,} 对）"
            except Exception:  # noqa: BLE001
                pass
        m = re.search(r"Colmap matched (\d+) images", txt)
        if m and pct and pct >= 50:
            stage += f"（匹配 {m.group(1)} 张）"
    if status == "succeeded":
        pct = 100.0
        stage = stage or "完成"
    elif status == "stopped":
        stage = "已手动停止"
    elif status == "failed":
        stage = j.get("message") or "失败"
    return {"action": action, "status": status, "percent": pct, "stage": stage}


@app.get("/api/jobs/{jid}/log", response_class=PlainTextResponse)
def job_log(jid: str, tail: int = 300):
    with _lock:
        j = _jobs.get(jid)
    if not j:
        raise HTTPException(404, "没有这个任务")
    p = Path(j["log"])
    if not p.exists():
        return ""
    lines = p.read_text("utf-8", "ignore").splitlines()
    return "\n".join(lines[-tail:])


@app.post("/api/jobs/{jid}/stop")
def stop_job(jid: str):
    with _lock:
        j = _jobs.get(jid)
    if not j:
        raise HTTPException(404, "没有这个任务")
    j["stopped"] = True     # 先打标记，watch 线程收尾时不要写成 succeeded
    act = j.get("action")
    jid = j.get("id") or ""
    scene = j.get("scene") or ""
    # 只杀这个任务自己的进程（命令行里带 <jid>-<action>），避免误杀别的场景正在跑的任务
    kills = []
    if jid:
        kills.append(f"pkill -f '{jid}-{act}'")          # 带日志名的外层 sh
    if scene:
        # 真正干活的进程命令行里没有 jid，只有场景路径，需要单独匹配
        if act == "train":
            kills.append(f"pkill -f 'ns-train.*/outputs/{scene}/'")
        elif act == "export":
            kills.append(f"pkill -f 'ns-export.*/outputs/{scene}/'")
        elif act == "viewer":
            kills.append(f"pkill -f 'ns-viewer.*/outputs/{scene}/'")
        elif act == "process":
            kills.append(f"pkill -f '[c]olmap.*{scene}'")
            kills.append(f"pkill -f 'ns-process-data.*{scene}'")
    else:
        pat = {"viewer": "'[b]in/ns-viewer'",
               "train": "'[n]s-train'",
               "process": "'[n]s-process-data'; pkill -f '[c]olmap'",
               "export": "'[n]s-export'"}.get(act)
        if pat:
            kills.append(f"pkill -f {pat}")
    for k in kills:
        try:
            subprocess.run(["docker", "exec", CONTAINER, "sh", "-c", k],
                           capture_output=True, text=True, timeout=20)
        except Exception:  # noqa: BLE001
            pass
    p = j.get("_proc")
    if p and p.poll() is None:
        try:
            os.killpg(os.getpgid(p.pid), 15)
            time.sleep(1)
            if p.poll() is None:
                os.killpg(os.getpgid(p.pid), 9)
        except ProcessLookupError:
            pass
    if j.get("status") in ("succeeded", "failed"):
        j["status"] = "stopped"
        j["message"] = "已手动停止"
    return {"ok": True, "status": "stopped"}


@app.post("/api/admin/restart-nerfstudio")
def restart_nerfstudio(request: Request):
    ensure_admin(request)
    """重启 nerfstudio 容器（systemctl restart nerfstudio），用于 NVML/CUDA 偶发故障"""
    viewer_job = None
    with _lock:
        cur = _jobs.get(_current["id"]) if _current["id"] else None
        if cur and cur.get("status") == "running":
            if cur.get("action") != "viewer":
                # 训练/位姿有进度会丢，必须让用户先停
                raise HTTPException(409, f"有任务在跑（{cur['scene']} / {cur['action']}），先停止任务再重启容器")
            # 查看器是一次性的：先把它真的杀掉并确认端口释放，再改任务状态
            viewer_job = cur

    if viewer_job:
        try:
            subprocess.run(["docker", "exec", CONTAINER, "sh", "-c", "pkill -f '[b]in/ns-viewer'"],
                           capture_output=True, text=True, timeout=20)
        except Exception:  # noqa: BLE001
            pass
        for _ in range(20):
            if not _viewer_up():
                break
            time.sleep(0.5)
        if _viewer_up():
            raise HTTPException(409, "查看器没能停掉（7007 还在响应），请稍后再试")
        with _lock:
            viewer_job["stopped"] = True
            viewer_job["status"] = "stopped"
            viewer_job["message"] = "容器重启前已关闭查看器"
    _restarting["on"] = True
    try:
        r = subprocess.run(["systemctl", "restart", "nerfstudio"],
                           capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        _restarting["on"] = False
        raise HTTPException(504, "systemctl restart 超时")
    finally:
        _restarting["on"] = False
    if r.returncode != 0:
        raise HTTPException(500, f"重启失败：{(r.stderr or r.stdout)[:300]}")
    ok = False
    for _ in range(30):
        time.sleep(1)
        if container_running():
            ok = True
            break
    return {"ok": ok, "message": "容器已重启并就绪" if ok else "重启命令已执行，但容器 30 秒内未就绪"}


@app.get("/api/scenes/{name}")
def one(name: str):
    if not NAME_RE.match(name) or not scene_dir(name).exists():
        raise HTTPException(404, "没有这个场景")
    return scene_info(name)


# 按用户要求：重启后不再认领任何历史任务，内存任务状态直接清空。
# 仍在容器里跑的训练/位姿会继续执行，但界面不再跟踪它（避免历史任务"复活"搞乱列表）。
# _recover_jobs() 保留函数定义以备手动排查，但不在启动时调用。
if os.environ.get("RECOVER_JOBS", "0") == "1":
    _recover_jobs()
    threading.Thread(target=_recover_loop, daemon=True).start()
