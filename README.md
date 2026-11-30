# nerfstudio-web

A small web console for 3D Gaussian Splatting reconstruction:
upload photos / video → COLMAP camera poses → Splatfacto training → browser viewer → export `.ply` → built-in SuperSplat clean-up.

A single FastAPI file plus one static HTML page, meant for a trusted LAN.

---

## English

### Components & ports

| Component | Port | Service | Notes |
|---|---|---|---|
| Web console (FastAPI) | **7010** | `nerfstudio-web` | UI + API + embedded SuperSplat (`/supersplat/`) |
| Viser viewer | **7007** | started per job | Only exists while a training/viewer job is running |
| nerfstudio container | — | `nerfstudio` | Image `dromni/nerfstudio:1.1.5`, GPU 2 |
| yz-login SSO | 8080 | external | App ID 126 |

### Directory layout

```
/opt/nerfstudio-web/
  app.py               # backend (this repo: app.py)
  static/index.html    # frontend (single page)
  sso.env              # SSO/login secrets, chmod 600, never committed
  auth.json            # local account (PBKDF2 hash), mode 600, never committed
  .session_secret      # auto-generated cookie signing key, mode 600
  logs/                # legacy job logs (current jobs log under outputs/)
/opt/nerfstudio/
  data/<scene>/upload/    # original uploads
  data/<scene>/thumbs/    # 400px thumbnails
  data/<scene>/images/    # frames + downscaled copies from ns-process-data
  data/<scene>/hashes.json
  outputs/<scene>/logs/   # <job>-<action>.log / .exit
  outputs/<scene>/<time>/.../config.yml + nerfstudio_models/
/opt/supersplat/dist/     # SuperSplat 3.x build (WebGPU)
/opt/supersplat2/...      # SuperSplat 2.x build (WebGL, HTTP-safe)
```

### Features

- Photo and video upload (chunked; **no video size cap** beyond free disk). Before a video uploads, a dialog shows recommended frame-sampling settings (0.35 s/frame, 60–400 frames, ≤30 fps, blur threshold) which you can adjust; values are saved per scene. Extraction runs with a live progress bar.
- Duplicate detection by name + sha256; same name / different content asks before overwriting.
- Background jobs via `docker exec -d` + `.exit` sentinel; survives console restarts.
- One GPU job at a time, globally; other users see who is running what.
- Pose and training parameters are stored **per scene** on the server (`data/<scene>/params.json`), so every user and browser sees the same settings.
- Pose parameters: matching method, camera type, intrinsic refinement, crop, downscale levels.
- Training presets (fast / standard / HD / high quality / ultra) with per-field overrides.
- Per-scene thumbnails, single photo deletion, **clear scene** (deletes photos, thumbnails, source videos, COLMAP poses and all training outputs in one click; the scene and its parameters stay), scene deletion.
- Live job log, progress bar, embedded Viser viewer link.
- Built-in SuperSplat: 3.x (WebGPU) when available, 2.x (WebGL) otherwise.

### Install

1. **Container service** (`nerfstudio.service`): `docker run --gpus device=2`, mount `data/outputs/cache`, `TORCH_CUDA_ARCH_LIST=8.6`.
2. **SuperSplat** (source only, no official image):
   ```bash
   git clone --depth 1 https://github.com/playcanvas/supersplat.git /opt/supersplat-src
   docker run --rm --network host -v /opt/supersplat-src:/src -w /src node:20 \
     bash -lc "npm ci --registry=https://registry.npmmirror.com --replace-registry-host=always && npm run build"
   cp -r /opt/supersplat-src/dist /opt/supersplat
   ```
   If the build fails with `UNABLE_TO_VERIFY_LEAF_SIGNATURE`, mount the corporate root CA into the container (`NODE_EXTRA_CA_CERTS`); do not use `NODE_TLS_REJECT_UNAUTHORIZED=0` except for that one build.
3. **Web console**:
   ```bash
   mkdir -p /opt/nerfstudio-web/static
   cp app.py static/index.html ...
   # sso.env: copy sso.env.example; AUTH_MODE=local (default) or sso
   # first run creates admin/admin in auth.json — change it on first login
   systemctl enable --now nerfstudio-web
   ```
4. **Firewall**: `firewall-cmd --permanent --add-port=7010/tcp --add-port=7007/tcp && firewall-cmd --reload`

### Local development & deploy

The master copy is this repository. Edit `app.py` / `static/index.html`, then:

```bash
./deploy.sh                      # with SSH keys configured
SSHPASS='<root password>' ./deploy.sh   # password auth
```

`deploy.sh` bumps the patch version (`APP_VERSION`, e.g. v1.1.0 → v1.1.1), runs
`py_compile` + `node --check`, backs the remote up to `/opt/backup/`, copies the two
files to `/opt/nerfstudio-web/`, restarts `nerfstudio-web`, then commits, pushes `main`
and tags `v<version>`.

```bash
./deploy.sh              # bump + deploy + commit + push + tag
./deploy.sh --no-bump    # deploy only, keep the version
./deploy.sh --no-push    # deploy only, no git side effects
```

### Authentication

Two login modes, chosen with `AUTH_MODE` in `sso.env`:

| Mode | Behaviour |
|---|---|
| `local` (default) | Login page with username / password. Initial account **admin / admin**; the first login forces a password change (8+ characters). Credentials live in `/opt/nerfstudio-web/auth.json` (PBKDF2-SHA256, mode 600, never committed). |
| `sso` | Unauthenticated visitors are redirected to yz-login (app ID 126). The local login page stays available at `/login`. |

When `YZ_APP_SECRET` is set, the login page shows a **mode switch** (账号密码 / 统一登录), so both ways are usable; otherwise only the local form is shown. Failed logins are rate-limited to 5 per 5 minutes per IP. `SESSION_SECRET` is generated automatically (`/opt/nerfstudio-web/.session_secret`) if not provided.

### SSO

yz-login app **ID 126**, callback matched by origin (`http://<host>:7010`).
`/?ticket=` and `/callback` exchange the ticket; `/sso-login` starts the flow.
The auth middleware must let ticket-bearing requests through, or you get a redirect loop.

### Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `requires Triton` / `Unknown compute capability` / `Could not load tinycudann` | Container lost the GPU (NVML hiccup) | Restart the container from the console |
| `no kernel image is available` | Image built for sm_89, GPU is sm_86 | `TORCH_CUDA_ARCH_LIST=8.6`, clear `cache/torch_extensions` |
| Job stuck as running | Foreground `docker exec` died with the web process | `docker exec -d` + `.exit` sentinel + recovery on startup |
| Viewer loads a run without weights | Interrupted training run chosen | Only runs with `nerfstudio_models/step-*.ckpt` are listed |
| Training process never exits | `--vis viewer` keeps it alive | `--viewer.quit-on-train-completion True` |
| Duplicate uploads | — | Same name + same content skipped; same name / different content prompts |

### HTTPS / WebGL

Port 7010 currently runs over **HTTP**. `/supersplat/` uses WebGPU and needs a secure
context (HTTPS or localhost); `/supersplat2/` is the WebGL build and works over HTTP.
The frontend picks the build automatically. Under HTTPS the 7007 viewer cannot be
iframed (mixed content) and opens in a new window instead.

### Security

- Only `/` (with `?ticket=`) and `/callback` may redeem a ticket; every other path (`/api/*`, `/media/*`, `/outputs/*`, `/supersplat/*`, `/viewer`) requires a session.
- **Local login**: passwords are salted and hashed with PBKDF2-SHA256 (200k iterations); 5 failed attempts per IP / 5 minutes; the first login must change the password (everything except `/change-password` is blocked until then); `auth.json` is mode 600 and git-ignored.
- Upload file names are sanitized; the UI renders with `textContent` / DOM APIs, never string-built `innerHTML`.
- Security headers: CSP, `X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN`.
- Set `REQUIRE_ADMIN=1` in `sso.env` to restrict destructive actions (delete scene/photo, restart container, container logs) to `is_admin=1` users.
- Known limitation: yz-login's `/api/ticket/verify` only accepts GET query parameters, so `app_secret` travels in the URL over internal HTTP. Fixing it requires changes on the yz-login side.

### Ops

```bash
systemctl status nerfstudio-web nerfstudio
journalctl -u nerfstudio-web -n 100
docker exec nerfstudio nvidia-smi -L
curl -s http://127.0.0.1:7010/api/state   # requires a session
```

---

## 中文

### 它是什么

手机拍一组现场照片（或一段视频）→ 上传 → COLMAP 算相机位姿 → Splatfacto 训练 3DGS →
浏览器漫游查看 → 导出 `.ply` → 内置 SuperSplat 去噪/裁剪 → 用于数字展厅、网页或大屏。

### 组件与端口

| 组件 | 端口 | 服务名 | 说明 |
|---|---|---|---|
| 管理台（FastAPI） | **7010** | `nerfstudio-web` | 页面 + API + 内嵌 SuperSplat（`/supersplat/`） |
| Viser 查看器 | **7007** | 任务启动 | 训练中或点「查看」后才有进程 |
| nerfstudio 容器 | — | `nerfstudio` | 镜像 `dromni/nerfstudio:1.1.5`，GPU2 |
| yz-login 统一登录 | 8080 | 外部 | 应用 ID 126 |

### 目录

```
/opt/nerfstudio-web/
  app.py               # 后端（本仓库 app.py）
  static/index.html    # 前端（单页）
  sso.env              # 登录配置与密钥，600 权限，不入库
  auth.json            # 本地账号（PBKDF2 哈希），600 权限，不入库
  .session_secret      # 自动生成的会话签名密钥，600 权限
  logs/                # 旧版任务日志（现在任务日志在 outputs/<场景>/logs/）
/opt/nerfstudio/
  data/<场景>/upload/  # 用户上传的原图
  data/<场景>/thumbs/  # 400px 缩略图
  data/<场景>/images/  # ns-process-data 生成的 frame_* 与降采样目录
  data/<场景>/hashes.json  # 同名判重用的 sha256 索引
  outputs/<场景>/logs/ # 任务日志与退出码（<jid>-<action>.log/.exit）
  outputs/<场景>/<时间>/.../config.yml + nerfstudio_models/
/opt/supersplat/dist/  # SuperSplat 3.x 构建产物（WebGPU）
/opt/supersplat2/      # SuperSplat 2.x 构建产物（WebGL，HTTP 下可用）
```

### 功能

- 照片与视频上传（分块，**视频大小不限**，只受磁盘限制）。上传视频前会弹出抽帧设置（推荐 0.35 秒/帧、60~400 帧、≤30fps、模糊阈值），可调整并保存到场景；抽帧有实时进度条。
- 同名 + sha256 判重；同名不同内容弹窗选择覆盖 / 另存 / 跳过。
- 后台任务（`docker exec -d` + `.exit` 哨兵），管理台重启不丢任务。
- 同一时间全局只跑一个 GPU 任务，其他人能看到谁在跑什么。
- 位姿与训练参数**跟随场景保存**（服务端 `data/<场景>/params.json`），换浏览器、换人打开都是同一份。
- 位姿参数：匹配方式、相机类型、内参优化、边缘裁剪、降采样层数。
- 训练一键预设（极速 / 标准 / 高清 / 高质量 / 超清），每项都可再改。
- 场景封面缩略图、单张删除；**一键清空场景**（照片、缩略图、源视频、COLMAP 位姿、全部训练结果一次清掉，保留场景与参数）；场景删除。
- 实时任务日志、进度条、查看器入口。
- 内置 SuperSplat：有 WebGPU 用 3.x，否则自动退回 2.x（WebGL）。

### 部署步骤（从零到可用）

1. **容器服务**：`nerfstudio.service`（`docker run --gpus device=2`，挂载 data/outputs/cache，`TORCH_CUDA_ARCH_LIST=8.6`）
2. **SuperSplat**（只要源码，无官方镜像）：
   ```bash
   git clone --depth 1 https://github.com/playcanvas/supersplat.git /opt/supersplat-src
   docker run --rm --network host \
     -v /opt/supersplat-src:/src -w /src node:20 \
     bash -lc "npm ci --registry=https://registry.npmmirror.com --replace-registry-host=always && npm run build"
   cp -r /opt/supersplat-src/dist /opt/supersplat
   ```
   若容器内报 `UNABLE_TO_VERIFY_LEAF_SIGNATURE`，优先把企业根证书挂进容器（`NODE_EXTRA_CA_CERTS`）；不要用 `NODE_TLS_REJECT_UNAUTHORIZED=0`，除非仅此一次构建。
3. **管理台**：
   ```bash
   mkdir -p /opt/nerfstudio-web/static
   cp app.py /opt/nerfstudio-web/
   cp static/index.html /opt/nerfstudio-web/static/
   # sso.env：参考 sso.env.example；AUTH_MODE=local（默认）或 sso
   # 首次启动自动创建 admin/admin，首次登录必须改密
   systemctl enable --now nerfstudio-web
   ```
4. **防火墙**：`firewall-cmd --permanent --add-port=7010/tcp --add-port=7007/tcp && firewall-cmd --reload`

### 本地开发与一键部署

主副本就是本仓库，改完执行：

```bash
./deploy.sh                              # 已配置 SSH 密钥
SSHPASS='<70 的 root 密码>' ./deploy.sh   # 密码方式
```

脚本会：**补丁版本号 +1**（`APP_VERSION`，如 v1.1.0 → v1.1.1）→ 本地 `py_compile` +
`node --check` 校验 → 备份远端旧版到 `/opt/backup/` → scp `app.py` 与 `static/index.html`
到 `/opt/nerfstudio-web/` → 重启 `nerfstudio-web` → 提交并推送 `main`、打标签 `v<版本>`。

```bash
./deploy.sh              # 升级 + 部署 + 提交 + 推送 + 打标签
./deploy.sh --no-bump    # 只部署，不升版本号
./deploy.sh --no-push    # 只部署，不动 git
```

### 登录方式

`sso.env` 里的 `AUTH_MODE` 决定登录方式：

| 模式 | 行为 |
|---|---|
| `local`（默认） | 账号密码登录页。初始账号 **admin / admin**，首次登录**强制修改密码**（至少 8 位）。密码以 PBKDF2-SHA256 存在 `/opt/nerfstudio-web/auth.json`（600 权限，不入库）。 |
| `sso` | 未登录直接跳 yz-login（应用 126）；本地账号登录页仍保留在 `/login`。 |

配置了 `YZ_APP_SECRET` 时，登录页会显示**选择框**（账号密码 / 统一登录），两种方式都能用；没配置就只显示账号密码。登录失败限速为每 IP 5 次 / 5 分钟；`SESSION_SECRET` 没配时自动生成到 `/opt/nerfstudio-web/.session_secret`。

### SSO 配置

在 yz-login 后台注册的应用 **ID=126**，回调按 origin 匹配（`http://<主机>:7010`）。
`/?ticket=` 与 `/callback` 兑换会话，`/sso-login` 发起登录；`/logout` 清理会话。
**关键**：鉴权中间件必须放行带 `ticket` 的请求，否则会无限跳转。

### 已踩过的坑

| 现象 | 根因 | 处理 |
|---|---|---|
| `requires Triton` / `Unknown compute capability` / `Could not load tinycudann` | 容器刚创建或运行中 NVML 掉线，**容器看不到 GPU** | 点右上角「重启容器」 |
| 训练报 `no kernel image is available` | 镜像按 sm_89 编译，3090 是 sm_86 | 单元里 `TORCH_CUDA_ARCH_LIST=8.6`，并清 `cache/torch_extensions` |
| 任务永远 running / 按钮不变 | 前台 `docker exec` 卡住；容器进程变孤儿 | 已改为 `docker exec -d` + `.exit` 退出码 + 服务重启后自动恢复 |
| 查看器选到没权重的目录 | 选了被中断的训练 run | 只认 `nerfstudio_models/step-*.ckpt` 存在的 run |
| 训练完进程不退 | `--vis viewer` 挂着看板 | 加 `--viewer.quit-on-train-completion True` |
| 上传重复照片 | — | 同名+内容相同跳过；同名不同内容弹窗选覆盖/另存/跳过 |

### HTTPS / WebGL 说明（当前：**HTTP**）

- 7010 目前走 **HTTP**；证书文件仍保留在 `/etc/nerfstudio-web/tls/` 供以后启用
- **SuperSplat 双版本**：
  - `/supersplat/`：3.x（WebGPU，需要 HTTPS 或 localhost 才是安全上下文）
  - `/supersplat2/`：2.x（WebGL，HTTP 下可用，功能相同）
  - 前端自动判断：`'gpu' in navigator` 为真用 3.x，否则用 2.x
- 若要重新上 HTTPS：unit 加回
  `--ssl-certfile /etc/nerfstudio-web/tls/fullchain.crt --ssl-keyfile /etc/nerfstudio-web/tls/server.key`
  并设 `Environment=TLS=1`；同时把 yz-login 应用 126 的 URL 改成 https
- HTTPS 下 7007 查看器不能 iframe（混合内容），前端会自动改成新窗口打开

### 安全说明

- **鉴权边界**：只有 `/`（带 `?ticket=`）和 `/callback` 会把 ticket 交给视图兑换；其余所有路径（`/api/*`、`/media/*`、`/outputs/*`、`/supersplat/*`、`/viewer`）都要求会话。**不要**改成「有 ticket 就放行整站」。
- **本地登录**：密码 PBKDF2-SHA256（20 万次迭代）加盐存储；每 IP 5 次失败 / 5 分钟限速；首次登录必须改密（改密前除 `/change-password` 外全部拦截）；`auth.json` 600 权限且被 `.gitignore` 排除。
- **上传文件名清洗**：只保留中文/字母/数字/空格/`._-()`，其余字符替换为 `_`；前端渲染一律用 `textContent`/DOM API，不拼 `innerHTML`。
- **安全响应头**：`Content-Security-Policy`、`X-Content-Type-Options: nosniff`、`X-Frame-Options: SAMEORIGIN`。
- **管理员限制（可选）**：`sso.env` 里设 `REQUIRE_ADMIN=1` 后，删除场景/照片、重启容器、看容器日志只允许 `is_admin=1` 的用户；默认 `0` = 所有登录用户都能操作。
- **已知限制**：yz-login 的 `/api/ticket/verify` 只接受 GET 查询参数，`app_secret` 只能放在 URL 里（平台接口约定），且 `YZ_LOGIN_URL` 是内网 HTTP。若要消除该风险，需要 yz-login 侧支持 POST/HTTPS。

### 运维命令

```bash
systemctl status nerfstudio-web nerfstudio
journalctl -u nerfstudio-web -n 100
docker exec nerfstudio nvidia-smi -L          # 容器是否看得到 GPU
curl -s http://127.0.0.1:7010/api/state        # 需要登录态
```

---

## License

Internal tool — use as you like.
