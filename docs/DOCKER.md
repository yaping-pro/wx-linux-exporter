# Docker 部署与家庭服务器编排指南

本文档介绍如何在家庭服务器（Homelab / Linux 主机）上通过 Docker 与 Docker Compose 部署 `wx-linux-exporter`。

---

## 核心安全设计约束

1. **最小权限细粒度挂载**：容器采用按目录最小授权原则，严格分离只读快照输入与可写状态输出，绝不将整个 Vault 目录整盘赋予写权限：
   - 敏感只读项（`:ro`）：`decrypted/`、`config/`（防止微信历史快照被篡改）；
   - 业务可写项（`:rw`，仅限 Worker 服务）：`state/`、`media/`、`exports/`、`staging/`；
   - `api` 导出服务维持全只读挂载（`:ro`）。
2. **非 Root 运行**：镜像默认采用 UID 1000（`USER 1000:1000`），可通过环境变量 `PUID`/`PGID` 自定义映射。配合 `read_only: true` 只读根文件系统与内存级 `tmpfs: /tmp`。
3. **密钥零落盘**：鉴权 Token 严格通过环境变量 `WECHAT_TOKEN` 显式注入；Docker Compose 配置使用 `${WECHAT_TOKEN:?}` 强校验，未配置拒绝启动。
4. **监听回环绑定**：容器内部监听 `0.0.0.0:8765`，宿主机端口严格绑定为 `127.0.0.1:8765:8765`，防止暴露到局域网或公网。
5. **极简轻量镜像**：基于 `python:3.12-slim` 多阶段构建，仅安装必需运行时依赖（`pycryptodome`、`zstandard`）；OCR（RapidOCR + ONNXRuntime）支持按需构建。
6. **无外部定时依赖**：媒体富化 Worker 使用轻量 shell 循环（`sleep 300`），无隐藏失败吞噬，标准输出明确打印 `exit=$?` 状态。
---

## ⚡ 三步极速跑起来

### 步骤 1：准备 Token 与环境变量

在运行目录下生成安全 Token 并写入环境变量（或保存为 `.env` 文件，注意权限）：

```bash
# 生成 32 字节高强度随机 Token
export WECHAT_TOKEN=$(openssl rand -hex 32)
echo "生成的 Token: ${WECHAT_TOKEN}"

# （可选）若微信数据不在 ${HOME}/.local/share/wechat-vault，指定宿主机路径：
export WECHAT_VAULT_HOST_DIR="${HOME}/.local/share/wechat-vault"

### 步骤 2：启动 API 导出服务

```bash
# 仅启动导出 API 服务（api profile，自动从 GHCR 拉取预构建镜像）
docker compose --profile api up -d
```

### 步骤 3：验证运行状态

```bash
# 1. 验证健康检查端点（无需鉴权）
curl -s http://127.0.0.1:8765/health
# 预期输出: {"status":"ok"}

# 2. 验证加密导出接口（需 Bearer 鉴权）
curl -s -H "Authorization: Bearer ${WECHAT_TOKEN}" \
  "http://127.0.0.1:8765/api/wechat/export?limit=5" | head -n 20
```

---

## 镜像来源与更新 (GHCR)

项目通过 GitHub Container Registry (GHCR) 提供官方自动化构建的多架构镜像：

```
ghcr.io/yaping-pro/wx-linux-exporter:latest
```

### 1. 多架构支持
每批次镜像均由 CI 基于原生/QEMU 环境交叉编译，同时发布并验证两种硬件架构：
- `linux/amd64`：标准 x86_64 服务器与 PC
- `linux/arm64`：ARM64 设备（如树莓派 4/5、Apple Silicon Docker 主机、甲骨文 ARM 实例等）

直接执行 `docker pull` 会由 Docker 根据宿主机内核自动拉取对应架构的分层。

### 2. 手动拉取镜像
```bash
docker pull ghcr.io/yaping-pro/wx-linux-exporter:latest
```

### 3. 一键拉取与平滑升级路径
在 `docker-compose.yml` 所在目录直接执行：
```bash
# 1. 拉取 GHCR 远端最新镜像
docker compose pull

# 2. 重启服务（若镜像有更新会自动重建容器，数据卷及挂载不受影响）
docker compose --profile api up -d
```

### 4. 版本锁定与固定版本运行
`docker-compose.yml` 采用环境变量插值 `${WXLE_IMAGE:-ghcr.io/yaping-pro/wx-linux-exporter:latest}`。若生产环境需要固定特定发布版本（如 `1.4.0`）：

```bash
# 方式 A：临时环境变量指定
WXLE_IMAGE=ghcr.io/yaping-pro/wx-linux-exporter:1.4.0 docker compose --profile api up -d

# 方式 B：在当前目录 .env 中持久化
echo "WXLE_IMAGE=ghcr.io/yaping-pro/wx-linux-exporter:1.4.0" >> .env
docker compose --profile api up -d
```

### 5. 本地构建回退 (Local Build)
若你需要定制源代码或自行构建镜像，有两种方式：
1. **解注释构建块**：编辑 `docker-compose.yml`，解开 `api`/`worker` 下的 `build:` 块注释，然后执行 `docker compose --profile api up -d --build`；
2. **指定本地镜像名**：先执行 `docker build -t wx-linux-exporter:local .`，然后通过 `WXLE_IMAGE=wx-linux-exporter:local docker compose --profile api up -d` 启动。


## 服务编排 Profile

`docker-compose.yml` 提供了两种 Profile，可按需启动：

| Profile | 服务名称 | 说明 | 启动命令 |
| :--- | :--- | :--- | :--- |
| `api` | `wx-exporter-api` | 提供 HTTP 导出与检索接口 | `docker compose --profile api up -d` |
| `worker` | `wx-exporter-worker` | 周期性执行媒体扫描与富化解析（每 5 分钟） | `docker compose --profile worker up -d` |

同时启动 API 与 Worker：
```bash
docker compose --profile api --profile worker up -d
```

---

## 目录权限与细粒度挂载规范

针对只读根文件系统（`read_only: true`）与非 Root 运行约束，Docker Compose 严格拆分为 6 个子目录挂载点：

| 容器内路径 | 宿主机对应路径 | 访问权限 (API) | 访问权限 (Worker) | 用途说明 |
| :--- | :--- | :--- | :--- | :--- |
| `/vault/decrypted` | `$VAULT/decrypted` | **只读 (`:ro`)** | **只读 (`:ro`)** | 微信解密 SQLite 数据库快照与 WAL |
| `/vault/config` | `$VAULT/config` | **只读 (`:ro`)** | **只读 (`:ro`)** | `media_policy.json` 媒体富化与群白名单策略 |
| `/vault/state` | `$VAULT/state` | **只读 (`:ro`)** | **读写 (`:rw`)** | 互斥锁 (`media.lock`)、图片密钥缓存与进度账本 (`media_ledger.json`) |
| `/vault/media` | `$VAULT/media` | **只读 (`:ro`)** | **读写 (`:rw`)** | 供 API 端点读取的原图与视频物化文件 |
| `/vault/exports` | `$VAULT/exports` | *(未挂载)* | **读写 (`:rw`)** | 按日期归档的媒体快照 (`exports/media/<date>/<asset_id>/`) |
| `/vault/staging` | `$VAULT/staging` | *(未挂载)* | **读写 (`:rw`)** | 媒体解密过程中的临时附件解密缓存 |

### 1. 宿主机预建目录
在初次启动容器前，必须在宿主机上创建对应的目录结构，避免 Docker 守护进程以 `root` 权限自动新建空目录：
```bash
VAULT_DIR="${WECHAT_VAULT_HOST_DIR:-${HOME}/.local/share/wechat-vault}"
mkdir -p "${VAULT_DIR}"/{decrypted,config,state,media,exports,staging}
```

### 2. PUID/PGID 与目录属主对齐
容器内以非 Root 用户运行（默认为 1000:1000）。请确保宿主机上可写目录的属主与传入的 `PUID`/`PGID` 匹配：
```bash
# 修正目录属主（若当前用户不是 1000）
sudo chown -R $(id -u):$(id -g) "${VAULT_DIR}"/{state,media,exports,staging}
```

### 3. Worker 退出码排查
Worker 服务在每轮执行结束后会打印退出码，例如：
```text
[2026-10-27T10:00:00Z] Running wxmedia sync...
[2026-10-27T10:00:01Z] exit=1 — sleeping 300s
```
若日志中出现 **`exit=1`**，请优先排查：
1. `/vault/state` 是否具有读写权限（若无写权限，首行尝试获取 `/vault/state/media.lock` 将抛出 `PermissionError` 并退出）；
2. `/vault/decrypted/current` 是否存在有效且可读的解密数据库。
---

## PUID / PGID 权限定制

如果宿主机微信数据目录属于非 1000 的特定用户，可以通过环境变量传递当前用户的 UID 与 GID：

```bash
PUID=$(id -u) PGID=$(id -g) WECHAT_TOKEN="<你的Token>" docker compose --profile api up -d
```

---

## OCR 可选构建

默认构建不包含体积较大的 ONNX 运行时与 OCR 模型。若需开启本地离线 OCR 富化功能：

```bash
# 构建带 OCR 支持的镜像
docker build --build-arg INSTALL_OCR=1 -t wx-linux-exporter:ocr .

# 或在 compose 启动时覆盖构建参数
INSTALL_OCR=1 docker compose --profile api up -d --build
```

---

## 常见故障排查 (Troubleshooting)

### 1. `WECHAT_TOKEN: WECHAT_TOKEN environment variable must be explicitly set`
- **原因**：Compose 启用了强制变量校验，防止无 Token 导致接口裸奔或启动失败。
- **解决**：在终端执行 `export WECHAT_TOKEN="<your_token>"`，或在同级目录下建立 `.env` 文件。

### 2. 挂载目录权限问题 (`Permission denied`)
- **原因**：宿主机的解密目录对容器内用户不可读。
- **解决**：
  1. 检查宿主机目录权限：`ls -ld ~/.local/share/wechat-vault/decrypted/current`
  2. 启动时传入匹配宿主机目录属主的 `PUID`/`PGID`：
     ```bash
     PUID=$(id -u) PGID=$(id -g) docker compose --profile api up -d
     ```

### 3. 数据为空或提示路径不存在
- **原因**：宿主机路径映射未对齐或未声明。
- **解决**：默认挂载 `${WECHAT_VAULT_HOST_DIR:-${HOME}/.local/share/wechat-vault}`。确保宿主机目录结构包含 `decrypted/current/`，或显式设置 `WECHAT_VAULT_HOST_DIR` 环境变量指向真实路径（Worker 服务强制要求显式提供环境变量）。

---

## 可选叠加：VPS 全栈微信客户端 (`deploy/compose.selkies.yml`)

若需要在 VPS / 无头主机上同时运行微信 Linux 客户端（WebRTC 浏览器访问 + 可选 Pelorus API），可在根目录 `docker-compose.yml` 之上叠加 [`deploy/compose.selkies.yml`](../deploy/compose.selkies.yml)，不影响原有 `api` / `worker` 的只读与非 root 约束：

```bash
export WECHAT_TOKEN=$(openssl rand -hex 32)
export SELKIES_PASSWORD=$(openssl rand -hex 24)
export PUID=$(id -u)
export PGID=$(id -g)

# 仅做配置校验
docker compose -f docker-compose.yml -f deploy/compose.selkies.yml --profile api --profile client config -q

# 启动（3000/3001 仅绑定 127.0.0.1，请通过 Tailscale / SSH 隧道访问）
docker compose -f docker-compose.yml -f deploy/compose.selkies.yml --profile api --profile client up -d
```

安全边界说明：
- **禁止暴露公网**：`3000/3001` 默认强制绑定 `127.0.0.1`，且 `/api/pelorus/` 与 Web 桌面共用 `CUSTOM_USER` / `PASSWORD`。
- **不给常驻容器 `CAP_SYS_PTRACE`**：WCDB 密钥提取应在首次登录或换号时按需执行并缓存至 `keys/all_keys.json`。
- **不递归 `chown` 挂载卷**：沿用原容器 `PUID`/`PGID`，避免破坏既有数据目录权限。
- **读写分离**：全量历史检索走 `wx-exporter-api` / `wechat_mcp.py`；仅在显式开启 `--enable-pelorus-write` 时允许 Agent 调用 `/api/pelorus/`，详见 [`skills/wechat-operator/SKILL.md`](../skills/wechat-operator/SKILL.md)。
