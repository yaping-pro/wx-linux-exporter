# wx-linux-exporter 文档导航

按使用场景分为三层，避免重复入口：

## 1. 快速上手与架构
- [5 分钟极速上手 (QUICKSTART)](QUICKSTART.md) — 安装（`pipx` / 源码）、前置条件与首轮验证
- [系统架构 (ARCHITECTURE)](ARCHITECTURE.md) — 非侵入只读解密、WAL 合并与导出链路
- [Docker 部署 (DOCKER)](DOCKER.md) — 容器化只读 API 与 Worker 编排
- [隐私白皮书 (PRIVACY)](PRIVACY.md) — 本地优先与数据边界

## 2. 数据契约与集成
- [数据契约 (DATA_CONTRACT)](DATA_CONTRACT.md) — 导出 Schema、水位线与 v1.1 媒体语义
- [OpenAPI 规范 (openapi.yaml)](openapi.yaml) — HTTP 接口机器可读定义
- [下游集成 (INTEGRATIONS)](INTEGRATIONS.md) — Muse / Webhook / MCP 消费指南
- [媒体富化 (MEDIA_ENRICHMENT)](MEDIA_ENRICHMENT.md) — 附件解析、语音转写与图片/视频流水线
- [本地 OCR (OCR)](OCR.md) — RapidOCR / Tesseract 离线识别配置
- [Agent Skills (AGENT_SKILLS)](AGENT_SKILLS.md) — 面向 AI Agent 的调用约定

## 3. 运维、发布与排障
- [原子快照部署 (DEPLOY)](DEPLOY.md) — `scripts/deploy-snapshot.sh` 发布与回滚流程
- [可用性守护与 Runbook (OPS)](OPS.md) — systemd 定时器、Tailnet keepalive 与登录守卫
- [故障排查 (TROUBLESHOOTING)](TROUBLESHOOTING.md) — 常见异常与恢复步骤
- [E2E 测试 (E2E_TESTING)](E2E_TESTING.md) — 合成 Vault 端到端回归
