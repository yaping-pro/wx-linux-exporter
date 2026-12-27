# WeChat Linux Exporter (`wx-linux-exporter`)

> **每天几千条微信消息，真正需要你处理的可能只有十几条。**  
> **Safe, Read-Only Linux WeChat 4.x Decrypt, Archive & 10-Tool MCP Server for AI Agents** (`MCP · RAG · Personal AI Memory · Self-hosted`).
>
> **不伪造协议、不发包、不改原库**——保留官方 Linux 微信 4.x，只读拷贝 WCDB + WAL 合并解密，原子切快照给你的 AI 助理消费。  
> **顺带一个天然优点**：Linux 微信本身没有支付、红包和转账——**AI 碰不到钱，从客户端层就把金融误操作风险挡在门外。**
>
> 👉 **快速上手**: [`docs/QUICKSTART.md`](docs/QUICKSTART.md) \| **MCP & Agent 接入**: [`docs/INTEGRATIONS.md`](docs/INTEGRATIONS.md) \| **双通道互操作**: [`docs/AGENT_WECHAT_INTEROP.md`](docs/AGENT_WECHAT_INTEROP.md) \| **安全与威胁模型**: [`SECURITY.md`](SECURITY.md)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/yaping-pro/wx-linux-exporter?color=brightgreen)](https://github.com/yaping-pro/wx-linux-exporter/releases/latest)
[![CI & Release](https://github.com/yaping-pro/wx-linux-exporter/actions/workflows/ci.yml/badge.svg)](https://github.com/yaping-pro/wx-linux-exporter/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/)

[中文](#中文) | [English](#english)

---

### 一眼看懂：它能帮你干什么？

- **降噪与早报**：每 5 分钟增量解密最新聊天（含 WAL 未刷盘帧），让 AI 先替你读一遍群聊，提炼重点、待办和需要回复的人。
- **即插即用 AI 工具面**：内置纯标准库 **10 工具 stdio MCP 服务**（会话/消息/单会话收敛检索/联系人/朋友圈/收藏/群公告/诊断/存储审计）+ Bearer 鉴权 HTTP API / Webhook。
- **实测可靠，不是玩具**：提炼自家庭服务器连续稳定运行的生产流水线——**18,402** 张图片实测解密、**146/146** 视频明文提取、**194** 项单测与 **7/7** 语义变异拦截。
- **克制、专注、不贪大**：MIT 协议、零前端构建、低配 Homelab 可常驻运行；需要**主动发消息**或**离线精装 HTML 气泡/年报/Excel**，直接对接生态互补项目即可（见下表）。

### 为什么选 `wx-linux-exporter`？

| 方案路线 | 封号风险 | 依赖官方客户端 | 能力定位 | 适用账号 |
| :--- | :---: | :---: | :--- | :--- |
| **`wx-linux-exporter`（本项目）** | **极低（只读解密）** | 是（Linux 4.x） | 自动化归档 / 媒体富化 / HTTP API / **MCP** | **主力大号长期记忆** |
| 非官方协议客户端（如 `agent-wechat`） | 较高（协议风控） | 否 | 完整客户端 / 主动收发 / 语音通话 | 小号 / Bot / 测试号 |
| 桌面美化导出（如 `Moect`） | 极低（读已解密备份） | 否（读导出库） | 离线 HTML 气泡 / 年报 / Excel | 偶尔翻阅与纪念导出 |
| GUI RPA / 屏幕点击脚本 | 中低（易脆弱） | 是 | 模拟点击、脆弱易随升级失效 | 临时自动化 |

> **生态互补（零代码负担）**：  
> - 主力大号只读归档 + 小号主动发消息 → [`docs/AGENT_WECHAT_INTEROP.md`](docs/AGENT_WECHAT_INTEROP.md)  
> - 把本仓库产出的 `decrypted/current/` 直接交给 [`mofan6/Moect`](https://github.com/mofan6/Moect)（GPL-3.0）Linux 版 → 离线 HTML 气泡、年报、Excel 导出

### 架构一览

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-dark.svg" />
  <img src="docs/assets/architecture-light.svg" alt="wx-linux-exporter Architecture" width="100%" />
</picture>

<details><summary>查看 Mermaid 源码</summary>

```mermaid
flowchart LR
  subgraph Main["Main Account (Read-Only)"]
    WX(["Linux WeChat 4.x"]) -->|read-only copy| DEC["Decrypt + WAL"]
    DEC -->|atomic swap| SNAP[("Snapshot")]
  end
  subgraph Serve["Export & AI Layer"]
    SNAP --> API["HTTP API :8765"]
    SNAP --> MCP["MCP Server (10)"]
    API --> WH["Webhook / RAG"]
    MCP --> AGENT["AI Agents"]
  end
  subgraph Alt["Optional Bot ID"]
    BOT(["agent-wechat"]) -.->|isolated| AGENT
  end
```

</details>

### 30 秒免微信体验（Offline Fixture Demo）

无需登录微信或准备真实数据库，克隆仓库后即可用合成数据启动完整的 10 工具 MCP 服务：

```bash
git clone https://github.com/yaping-pro/wx-linux-exporter.git && cd wx-linux-exporter
pip3 install pycryptodome zstandard
python3 -c "
import json, subprocess, sys, tempfile
from pathlib import Path
from tests.e2e.fixtures_builder import build_synthetic_vault
with tempfile.TemporaryDirectory() as d:
    vault = build_synthetic_vault(Path(d), include_packed_info_data=True).vault_dir / 'decrypted' / 'current'
    req = json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/list'}) + '\n'
    out = subprocess.check_output([sys.executable, 'bin/wechat_mcp.py', '--vault-dir', str(vault)], input=req, text=True)
    print('MCP tools:', [t['name'] for t in json.loads(out)['result']['tools']])
"
```

---


## 中文

### 目录
- [⚡ 5 分钟极速上手 (Quickstart)](docs/QUICKSTART.md)
- [⚡ 30 秒快捷归档体验](#-30-秒极速上手-quickstart)
- [⚠️ 运行环境真实性验证声明 (Homelab vs VPS)](#️-运行环境真实性验证声明-homelab-vs-vps)
- [🤖 交给你的 AI Agent (Autonomous Agent Runbook)](#-交给你的-ai-agent-autonomous-agent-runbook)
- [💡 项目定位与核心特性](#-项目定位与核心特性)
- [🧩 媒体富化能力矩阵（图片 / 视频 / 语音 / 文件）](#-媒体富化能力矩阵图片--视频--语音--文件)
- [🛠️ 从源码安装与构建](#️-从源码安装与构建)
- [⚙️ 服务编排与 Systemd 配置](#️-服务编排与-systemd-配置)
- [🐳 容器化部署 (Docker & Compose)](docs/DOCKER.md)
- [🤖 接入个人 AI 助理 (Muse 早报 / Webhook)](#-接入个人-ai-助理-muse-早报--webhook)
- [📊 数据契约与导出 Schema](#-数据契约与导出-schema)
- [❓ 常见问题与排错指南 (FAQ)](#-常见问题与排错指南-faq)
- [🔒 安全政策与免责声明](#-安全政策与免责声明)
- [📄 开源许可证](#-开源许可证)
---

### ⚡ 30 秒极速上手 (Quickstart)

推荐直接从 [GitHub Releases](https://github.com/yaping-pro/wx-linux-exporter/releases/latest) 下载打包好的便携归档：

```bash
# 1. 下载并解压最新发布包
TAG=$(curl -s https://api.github.com/repos/yaping-pro/wx-linux-exporter/releases/latest | grep -Po '"tag_name": "\K.*?(?=")')
wget "https://github.com/yaping-pro/wx-linux-exporter/releases/download/${TAG}/wx-linux-exporter-${TAG}.tar.gz"
mkdir -p ~/.local/share/wechat-vault
tar -xzf "wx-linux-exporter-${TAG}.tar.gz" -C ~/.local/share/wechat-vault/

# 2. 生成安全 Token 并初始化配置
cd ~/.local/share/wechat-vault
TOKEN=$(openssl rand -hex 32)
sed -i "s/REPLACE_WITH_YOUR_AUTH_TOKEN/${TOKEN}/g" config/export_service.json

# 3. 运行自检
bash scripts/selfcheck.sh

# 4. 启动只读 API 服务 (默认绑定 127.0.0.1:8765)
python3 bin/wechat_export_api.py --config config/export_service.json
```

---

### ⚠️ 运行环境真实性验证声明 (Homelab vs VPS)

> **【极其重要：诚实性与边界声明】**
> 本仓库代码**提取自一套已在家庭服务器（Homelab）上连续、长效运行的真实生产流水线**（decrypt → publish → serve 全链路已稳定运行数周，正是当前向你个人 AI 助理持续供数的那套系统）。发布版本已对路径、IP、鉴权 Token 等个人标识做了脱敏（scrub）处理，逻辑与线上一致。
> **唯一未经充分验证的维度是「部署到远程 VPS / 不同 Linux 发行版」**：代码逻辑本身已在生产环境被持续运行验证，绝非未经测试的 prototype。

如果你计划在远程 VPS 上部署本服务，请务必特别注意以下潜在风险与技术挑战：
1. **Systemd 与无头显示环境**：VPS 通常无物理显示输出，必须依赖 `Xvfb :99` 提供虚拟显示缓冲；部分轻量容器型 VPS（如 OpenVZ / LXC）可能缺少完整的 systemd 用户会话支持。
2. **磁盘 I/O 与解密负载**：解密全量 WCDB 数据库及二进制合并 WAL 日志属于高 I/O 密集型操作，低配置 VPS 可能会遭遇 I/O 挤压。
3. **网络安全与端口暴露**：服务默认**仅监听 `127.0.0.1`**。严禁将 `8765` 端口直接暴露在公网！在 VPS 上访问建议严格通过 Tailscale、WireGuard 虚拟私网或 SSH 本地端口转发 (`ssh -L 8765:127.0.0.1:8765`)。
4. **内存与 Swap 空间**：解密大容量消息数据库时需要足够的空闲内存（建议物理内存 ≥ 4GB），否则可能触发 OOM 导致微信或解密脚本崩溃。
5. **权限与 UID**：GDB 附加微信进程提取密钥需要 `ptrace` 权限（`CAP_SYS_PTRACE` 或调整 `kernel.yama.ptrace_scope`）。

---

### 🤖 交给你的 AI Agent (Autonomous Agent Runbook)

如果你使用的是 AI 辅助编码或自动化运维智能体（如 Pi / omp、Claude Code、Codex、Cursor 等），**你可以直接将部署全权交给 Agent 执行**。

详细的确定性运行手册、硬门禁与回滚机制详见：  
👉 **[`AGENT.md`](AGENT.md)**

```bash
# 直接对你的 AI Agent 下达指令
"请阅读 AGENT.md，在当前 Linux 主机上全自动部署 wx-linux-exporter 并完成健康检查。"
```

---

### 💡 项目定位与核心特性

- **纯标准库与无侵入只读**：不修改微信原库，只读拷贝副本解密，彻底杜绝数据损坏风险。
- **WAL 帧无损合并**：原生实现 `wechat_wal.py` 帧解析与内存合并，离线导出即可捕获最新实时消息。
- **原子版本发布**：采用 `<UTC_TS>-<PID>` 版本树，经 `os.replace` 原子切换 `current` 软链接，支持毫秒级一键回滚 (`vault-rollback.sh`)。
- **双端同构数据契约**：与手机端 `wx-pad-exporter` 共享相同的 `export.schema.json` 规范与 SHA-256 数据防篡改签名。
- **🧩 媒体富化（可选层，默认关闭）**：把媒体占位符变成可读内容——**文件附件**（pdf/docx/xlsx/pptx/html）走 MinerU 解析，**语音**直接读取微信客户端自带的语音转文字结果（零成本、无网络）。让下游 AI 助理不只知道"这里有个文件/语音"，而是真的读到内容。

---

### 🛠️ 从源码安装与构建

```bash
git clone https://github.com/yaping-pro/wx-linux-exporter.git
cd wx-linux-exporter

# 安装 Python 依赖
pip3 install pycryptodome zstandard

# 运行语法与规范检查
bash scripts/selfcheck.sh
```

---

### 🧩 媒体富化能力矩阵（图片 / 视频 / 语音 / 文件）

> **默认关闭**。富化后在保持结构兼容的前提下，把纯占位符拓展为可读、可取的媒体元数据。开启前请查阅 [`docs/DATA_CONTRACT.md`](docs/DATA_CONTRACT.md) 与 [`docs/MEDIA_ENRICHMENT.md`](docs/MEDIA_ENRICHMENT.md)。

| 媒体类型 | 状态 | 实现 | 验证证据 |
| :--- | :--- | :--- | :--- |
| **图片** | ✅ 完全支持 | 本地解密原图落盘 + 绝对路径 `media_url_abs` + 可选 RapidOCR 文本投影 | 实机 18,402 样本全解（V2 三段式 / kvcomm 离线推导；jpg 80.65% / wxgf 11.75% / png 7.60%，画质 hd 16.07% / full 29.42% / 仅缩略图 54.51%）；E2E `test_01_worker_to_ledger` / `test_03_media_endpoints`；7 项语义变异 100% 被 E2E 捕获（表见 docs/E2E_TESTING.md §6） |
| **视频** | ✅ 落盘 + 元数据 | 扫描本地硬链接提取 MP4、时长与封面 (`poster`)；`ftyp` 明文容器，无加密 | 实机 146/146 样本头部为 `ftyp`（明文 MP4），未观测加密容器；E2E `test_01`（`duration_s>0` 断言）/ `test_03`（Range 206 + Content-Range） |
| **语音** | ✅ 完全支持 | 纯读本地 `packed_info_data` 提取微信客户端自带转文字 | 零网络、无模型；E2E `test_01`（`kind=voice` 入账本）；7 项语义变异 100% 被 E2E 捕获（表见 docs/E2E_TESTING.md §6） |
| **文件附件** | ✅ 可选支持 | MinerU agent 免费通道 (≤10MB) / precise 通道 (≤200MB) | E2E `test_01`（fixtures 内置 `local_type=49` 文件消息，worker 入 ledger）走合成文件资产；7 项语义变异 100% 被 E2E 捕获（表见 docs/E2E_TESTING.md §6） |
```bash
# 1) 生成策略（默认 enabled=false）
cp config/media_policy.example.json config/media_policy.json
# 2) 填会话白名单（用 xxx@chatroom / wxid_xxx 稳定 ID），设 enabled=true
# 3) 干跑：只列清单，不上传、不花钱
python3 bin/wechat_media.py --policy config/media_policy.json --dry-run -v
# 4) 放行
sudo systemctl enable --now wechat-media.timer
```

> 「验证证据」列指向可复现的测试或实测样本数；`pytest tests -q` → 194 passed，`python3 tests/test_e2e_pipeline.py` 可离线独立运行。

### 质量门禁

- **CI 强制项**：4 个 Python 版本（3.10 / 3.11 / 3.12 / 3.13）×（编译 `py_compile` / lint `flake8` / schema 校验 / shell 语法 / webhook 字段映射回归 / E2E / probe 自检）+ `docker-check`（compose 双 profile `api`/`worker` 校验 + 镜像构建）+ compose 挂载权限校验（`test_compose_mounts.py`）。
- **分支保护**：`main` 要求 status check 全过方可合并（实际门禁由 `lint-and-test` 矩阵 4 个 Python 版本 job 与 `docker-check` job 构成，详见 `.github/workflows/ci.yml`）。
- **变异测试**：7 项语义变异 100% 被 E2E 捕获（表见 [`docs/E2E_TESTING.md` §6](docs/E2E_TESTING.md)），执行日期 2026-10-27、commit `9fa66bd`。

**三层闸**：会话白名单 → 类型/扩展名 → 日预算 + md5 去重。任一不过就不花钱，且跳过原因全部记入 `state/media_ledger.json` 的 `deny_reason` 供审计。

**凭据**：agent 通道**无需任何凭据**；仅 precise 通道需要 MinerU token，通过 `systemd-creds` 加密凭据 / 0600 文件 / 环境变量在本机注入。**本仓库不含任何令牌。**

---

### ⚙️ 服务编排与 Systemd 配置

本项目提供了一套开箱即用的 systemd 服务单元（位于 `deploy/systemd/`）：
- `wechat-xvfb.service`：维持 `:99` 虚拟帧缓冲。
- `wechat-runner.service`：保持原生 Linux 微信常驻。
- `wechat-decrypt.timer`：每 5 分钟触发一次 `wechat-sync.sh` 执行增量解密与原子发布（`OnCalendar=*:0/5`；**不要**改用 `OnUnitActiveSec` 单触发，重启后它会失去基准而永久静默，见 `docs/OPS.md` §7）。
- `wechat-export-api.service`：以不可变方式只读提供 HTTP 查询快照。

```bash
# Canonical one-shot install: copies the units, substitutes __WXUSER__/__WXHOME__,
# and enables + starts the services. Run as root (it resolves the target user).
sudo ./deploy/install-systemd.sh
# Or target a specific user/home:
# sudo ./deploy/install-systemd.sh --user wechat --home /home/wechat
```

> The units ship with install-time placeholders `__WXUSER__` / `__WXHOME__`
> (system-scope units can't use `%h`, which expands to `/root`). The script
> above substitutes both and aborts if any placeholder or `%h`/`%I` survives,
> so a raw `cp` of an unrendered unit can never reach systemd.

<details><summary>Manual steps (equivalent to the script)</summary>

```bash
USER=$(whoami)
HOME_DIR="$HOME"
sudo cp deploy/systemd/wechat-*.service /etc/systemd/system/
sudo cp deploy/systemd/wechat-*.timer /etc/systemd/system/
# Render the install-time placeholders (__WXUSER__ -> login user, __WXHOME__ -> real home).
# These units are SYSTEM scope, so they previously broke by expanding %h to /root.
sudo sed -i "s|__WXUSER__|$USER|g; s|__WXHOME__|$HOME_DIR|g" /etc/systemd/system/wechat-*.service

sudo systemctl daemon-reload
sudo systemctl enable --now wechat-xvfb wechat-runner wechat-decrypt.timer wechat-export-api
```

</details>
- 生产发布（家服 systemd 主机）采用**快照式原子部署**：`scripts/deploy-snapshot.sh` 建时间戳快照目录、原子切软链接、重启并做健康断言，失败时自动回滚。详见 [docs/DEPLOY.md](docs/DEPLOY.md)。

### 🐳 容器化部署 (Docker & Compose)

针对 Homelab / 家庭服务器环境，项目提供了开箱即用的只读容器编排配置（支持 `api` 与 `worker` 两种 Profile）：

```bash
# 0. 拉取预构建多架构镜像（亦可在 compose up 时由 Docker 自动拉取）
docker pull ghcr.io/yaping-pro/wx-linux-exporter:latest

# 1. 设置安全 Token
export WECHAT_TOKEN=$(openssl rand -hex 32)

# 2. 启动只读 API 导出服务
docker compose --profile api up -d

# 3. 验证健康状态
curl -s http://127.0.0.1:8765/health
```

完整只读挂载规范、非 Root 运行机制、PUID/PGID 自定义及 OCR 构建说明，详见完整文档：[**Docker 部署指南 (docs/DOCKER.md)**](docs/DOCKER.md)。

---

### 🤖 接入个人 AI 助理 (Muse 早报 / Webhook / MCP)

通过仓库自带的客户端脚本与 stdio MCP 服务，可轻松将解密流接入下游消费系统：
- **Muse 早报模式**：`python3 clients/fetch_export.py`（基于游标单调推进，提取最新未读聊天生成早报）。
- **Webhook 模式**：`python3 clients/assistant_webhook.py`（将增量快照推送到飞书、Dify 或自定义 Webhook 端点）。
- **只读 stdio MCP 服务**（纯标准库，`bin/wechat_mcp.py`）：内置 **10 个只读工具**——`get_status`、`list_conversations`、`read_messages`、`search_messages`（支持可选 `chat_id` 收敛搜索）、`list_contacts`、`search_sns`、`list_favorites`、`list_group_announcements`、`list_sns_notifications`、`get_storage_summary`，默认开启 `allow_chats` 白名单隔离、噪音群过滤与非信任数据（prompt-injection）防护声明。

### 🔎 扩展只读 API 与诊断工具（均需 Bearer 鉴权）

除 `/health`（无鉴权轻量探活）和 `/api/wechat/export` 外，现已提供以下只读增量端点与同名 CLI 工具：

| 端点 | 对应模块 / CLI | 说明 |
| :--- | :--- | :--- |
| `GET /api/wechat/status` | `bin/wx_doctor.py --json` | 快照可读性、新鲜度、`PRAGMA quick_check(1)`、WAL/HMAC 状态与媒体账本摘要（绝不回显密钥） |
| `GET /api/wechat/storage` | `bin/wx_storage_audit.py --json` | 只读占盘审计（硬链接 `(st_dev, st_ino)` 去重，绝不删除文件） |
| `GET /api/wechat/favorites` | `bin/wx_extras.py favorites` | 收藏检索（Linux 4.x 实测 `favorite.db` → `fav_db_item`） |
| `GET /api/wechat/announcements` | `bin/wx_extras.py announcements` | 群公告检索（Linux 4.x 实测 `contact.db` → `chat_room_info_detail`） |
| `GET /api/wechat/sns/notifications` | `bin/wx_extras.py sns-notifications` | 朋友圈互动通知（Linux 4.x 实测 `sns.db` → `SnsMessage_tmp3`，自适应 `SnsMessage*`） |

另外提供 `bin/wx_schema_probe.py --json`（纯元数据只读探针，零行数据泄露）用于新版本微信 4.x 的表结构核对；`bin/wechat_publish.py` 已支持流式 WAL 帧补丁（`merge_into_file`）及 `--hmac {off,warn,strict}` 逐页 SQLCipher 4 HMAC-SHA512 校验（默认 `warn` 非阻断观测）。

详见 [docs/INTEGRATIONS.md](docs/INTEGRATIONS.md)。

---

### 📊 数据契约与导出 Schema

本项目与兄弟项目 `wx-pad-exporter` 100% 共享相同的数据契约规范：
- JSON Schema 校验文件：[`schema/export.schema.json`](schema/export.schema.json)
- 数据格式标准定义：[`docs/DATA_CONTRACT.md`](docs/DATA_CONTRACT.md)

---

### 🤝 兄弟项目 (Sibling Projects)

本项目是微信个人知识库与 AI 助理导出家族的三部曲之一：
1. **[`yaping-pro/wx-tablet-mode`](https://github.com/yaping-pro/wx-tablet-mode)** (GPL-3.0) — 安卓微信平板模式登录资格赋予与外观伪装 Xposed 模块。
2. **[`yaping-pro/wx-pad-exporter`](https://github.com/yaping-pro/wx-pad-exporter)** (MIT) — 手机/平板端微信实时聊天流只读导出守护进程 + Webhook 桥接（数据出口格式与本项目 100% 保持一致）。
3. **`yaping-pro/wx-linux-exporter`** (MIT, 本仓库) — **Linux / Homelab 原生微信定时解密、WAL 二进制合并、原子版本发布与只读快照导出服务（基准参考实现）**。

### 💬 交流群 / Community

欢迎加入社区交流（探讨 Homelab 微信常驻、AI 助理搭建、数据管道等）：

> 💡 **唯一入口**：微信群二维码 7 天即过期，已下线不再维护。请使用 Telegram 群组 👉 **[t.me/WeChatExporter](https://t.me/WeChatExporter)**（长期稳定）。
> 🐞 问题反馈：直接开 [GitHub Issue](https://github.com/yaping-pro/wx-linux-exporter/issues) 即可。

---

### 🔒 安全政策与免责声明

- 本项目遵循 [SECURITY.md](SECURITY.md) 安全披露规范。
- 完整使用边界与合规说明详见 [DISCLAIMER.md](DISCLAIMER.md)。

---

### 📄 开源许可证

本项目基于 [MIT License](LICENSE) 开源发布。

---

## English

### ✨ Recent Read-Only Capabilities
- **Streaming WAL & SQLCipher 4 HMAC verification**: `bin/wechat_wal.py` (`merge_into_file`) and `bin/wechat_publish.py` (`--hmac {off,warn,strict}`, default `warn`).
- **Diagnostics & storage audit (read-only)**: `bin/wx_doctor.py` and `bin/wx_storage_audit.py` (hardlink-deduplicated, never deletes files), exposed via Bearer-authenticated `GET /api/wechat/status` and `GET /api/wechat/storage`.
- **WeChat 4.x extras (schema-adaptive, probe-verified on Linux 4.x)**: favorites (`fav_db_item`), group announcements (`chat_room_info_detail`), and Moments notifications (`SnsMessage_tmp3`) via `bin/wx_extras.py`, `bin/wx_schema_probe.py` (metadata-only), and Bearer-authenticated `/api/wechat/{favorites,announcements,sns/notifications}`.
- **Read-only stdio MCP server (`bin/wechat_mcp.py`)**: pure stdlib, exposing **10 bounded read-only tools** (`get_status`, `list_conversations`, `read_messages`, `search_messages` with optional `chat_id`, `list_contacts`, `search_sns`, `list_favorites`, `list_group_announcements`, `list_sns_notifications`, `get_storage_summary`) with `allow_chats` isolation, noisy-group filtering, and untrusted-data prompt-injection notices.
- **Dual-channel & viewer interop**: see [`docs/AGENT_WECHAT_INTEROP.md`](docs/AGENT_WECHAT_INTEROP.md) for safely pairing a read-only main account (`wx-linux-exporter`) with an optional secondary/bot account (`thisnick/agent-wechat`). For rich offline HTML chat bubbles, annual reports, or Excel exports, open this repo's `decrypted/current/` snapshot directly in [`mofan6/Moect`](https://github.com/mofan6/Moect) (GPL-3.0) for Linux.

### 🤝 Sibling Projects
- **[`yaping-pro/wx-tablet-mode`](https://github.com/yaping-pro/wx-tablet-mode)** (GPL-3.0) — WeChat Android Tablet-mode login & disguise hook.
- **[`yaping-pro/wx-pad-exporter`](https://github.com/yaping-pro/wx-pad-exporter)** (MIT) — Real-time read-only chatstream exporter daemon for phone/tablet WeChat.
- **`yaping-pro/wx-linux-exporter`** (MIT, this repo) — **Homelab Linux PC-WeChat decrypt -> publish -> serve reference pipeline.**

### ⚠️ Deployment Target Disclaimer (Homelab vs VPS)
> **Notice**: This repository's code is **extracted directly from a live, continuously-running production WeChat pipeline on a Homelab host (Ubuntu 22.04/24.04)** — the decrypt → publish → serve chain has run uninterrupted for weeks and is the system that currently feeds your personal AI assistant. The published code is that pipeline, scrubbed of personal identifiers (paths, IPs, auth tokens); its logic matches production.
> **The ONLY dimension that has NOT been validated is deployment on a remote VPS / different distro.** The code itself is proven in production, not an untested prototype.
> If you deploy on a cloud VPS:
> 1. Ensure `Xvfb` is operational for headless UI rendering.
> 2. Be aware of disk I/O and memory limits during WCDB decrypts.
> 3. **NEVER expose port 8765 to the public Internet.** Bind to `127.0.0.1` or access via Tailscale / SSH tunnels.
> 4. Ensure sufficient swap/RAM (>= 4GB recommended) to prevent OOM kills.
