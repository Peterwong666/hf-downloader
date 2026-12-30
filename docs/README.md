# 文档中心 / Documentation

## 中文（默认）

- [详细操作说明（含图片与分步详解）](OPERATION_GUIDE.md) —— 新手图文 5 步、简易向导参数、严格模式命令、登录/代理/续传/排错、退出码。
- [原理说明](PRINCIPLES.md) —— 双模式架构、模块职责、时序、16 MiB 分块与 HTTP 206、SQLite 状态机、校验与原子发布、凭据脱敏。
- 项目上游文档：[需求](01-requirements.md) · [技术规格](02-technical-spec.md) · [验收用例](03-acceptance.md) · [验收实测报告](04-acceptance-report.md) · [项目进度](PROGRESS.md)

> 链接中的上级文档位于仓库根目录，可参照 `../01-requirements.md` 等路径访问。

## English

- [Detailed Operation Guide (with screenshots & step-by-step)](OPERATION_GUIDE_EN.md)
- [Principles & Architecture](PRINCIPLES_EN.md)
- Upstream docs: [Requirements](../01-requirements.md) · [Technical Spec](../02-technical-spec.md) · [Acceptance Cases](../03-acceptance.md) · [Acceptance Report](../04-acceptance-report.md) · [Progress](../PROGRESS.md)

## 图片资源 / Images

所有图片同时提供 `.png` 与可编辑 `.svg` 源文件，位于 [`images/`](images/)：

| 图片 | 内容 |
|---|---|
| `01-system-overview` | 双模式系统架构 |
| `02-quickstart-flow` | 新手 5 步操作流程 |
| `03-wizard-step1` | 终端实录：第 1 步粘贴模型链接 |
| `04-wizard-step2` | 终端实录：第 2 步选择位置与下载前检查 |
| `05-wizard-progress-done` | 终端实录：进度刷新与完成核对 |
| `06-download-sequence` | 严格模式主流程时序 |
| `07-chunk-range` | 16 MiB 分块与 HTTP 206 Range 续传 |
| `08-state-machine` | 任务状态机、退出码与恢复路径 |
| `09-verification-publish` | 完整性校验与 no-replace 原子发布 |
| `10-source-proxy-security` | 来源信任、代理路由与凭据安全边界 |
