# 项目进度

更新日期：2026-12-19
当前版本：`0.1.0`
项目：`hf-downloader`

## 1. 当前总体状态

| 维度 | 状态 | 说明 |
|---|---|---|
| 命令与核心实现 | 已落地 | `download`、`resume`、`list`、`paths` 均有实现和测试。 |
| 本地自动化验证 | 通过 | Python 3.11、3.12、3.13 均为 433 个测试通过；Ruff 无问题。 |
| 构建与隔离安装 | 通过限定检查 | sdist/wheel 构建、锁文件安装、帮助命令、空任务列表和 sdist 重建 wheel 已验证。 |
| 本地回环性能样本 | 达到对应数值门槛 | PERF-001 的受控回环对照达到 `dl/hf >= 0.90`；PERF-002/003 已有单文件长稳样本。 |
| 完整 P0 发布验收 | **未完成** | 真实公网、gated、物理介质、Windows/Linux 真机、完整可靠性长序列等尚未执行。 |
| 发布结论 | **暂不签署通过** | 本地与模拟范围可有条件使用；按原始完整 P0 门槛不能声称“全部通过”。 |

当前没有已知未修复的测试失败、lint 错误或打包错误。“未完成验收”表示规定的真实环境和完整矩阵缺少执行证据，不等同于已经观察到产品功能失败。

## 2. 已交付功能

### 2.1 命令行

- `download`：创建或恢复仓库下载任务，支持 model/dataset、revision、include/exclude、目标目录、token、来源、连接数、代理、校验、输出格式和防睡眠选项。
- `resume`：按完整任务 UUID 恢复；支持位置参数和 `--task` 两种形式，可覆盖本次运行的连接、来源、代理、输出和防睡眠设置。
- `list`：按状态筛选任务，支持 table 和 JSON；默认显示 active 任务，`--state all` 查看全部。
- `paths`：显示状态数据库、日志、来源配置和锁目录，不创建本地状态。
- 统一退出码：0、1、2、3、4、5、6、130。
- 统一错误码、错误分类、提示和可重试字段；支持 JSON 错误事件与脱敏日志。

### 2.2 元数据与文件选择

- 使用 `huggingface-hub` 获取仓库元数据，固定 commit SHA。
- 支持 branch、tag、commit 和省略 revision 的任务复用策略。
- 记录文件大小、SHA256、Git blob SHA1、LFS 信息及 manifest 冲突。
- include 可重复并取并集，exclude 可重复且优先。
- 路径统一使用仓库相对 `/` 表示，包含路径安全检查。
- 空选择以 `NO_FILES_SELECTED` 退出，且不创建任务或目标目录。

### 2.3 下载与调度

- `DownloadCoordinator`、`ChunkScheduler`、`SourceManager`、`HttpFetcher` 分层协作。
- 新任务默认全局连接预算 8，允许 1–16；所有文件共享预算。
- 内部 chunk 固定 16 MiB，不公开 `--chunk-size`。
- 支持 206 Content-Range、416、错误起点/终点/总大小检测。
- 支持 offset 0 的 200 顺序响应；非零偏移收到 200 时拒绝，避免把错误正文写入错误位置。
- 未知大小文件使用单顺序流，不伪造 chunk 总数或百分比。
- 失败轮次、Retry-After、指数退避、抖动、来源冷却和低速健康观察已实现。
- 显式 `--source` 不自动切换；自动排除只针对失败 generation 中所有 chunk/file 的 `last_source_id`，避免旧 generation 污染新尝试。

### 2.4 状态与恢复

- SQLite 保存任务、文件、chunk、下载尝试、manifest 和来源状态。
- 支持任务锁、心跳、中断暂停、可恢复失败、完成状态和 schema 版本检查。
- 支持并发状态提交、崩溃窗口注入和数据库错误分类。
- 已覆盖 SIGINT、停止事件、HTTP 重定向期间停止、部分 chunk 完成和 resume。
- 尚未完成 REL-001 规定的完整 20 轮 Ctrl+C/resume、至少 5 次强杀和 20 次连接故障组合。

### 2.5 校验与安全发布

- 支持 SHA256、Git blob SHA1、大小校验和 `auto/full/size` 模式。
- 同大小内容损坏可按策略重下；重复失败进入一致性错误。
- 已有最终文件不静默覆盖，大小或摘要冲突会报告错误。
- 临时数据保存在任务专属 `.hf-downloader/parts/<TASK_ID>/`。
- 发布采用 no-replace 策略；已注入 Linux `renameat2` 和 macOS `renamex` 相关测试。
- 无法安全原子 rename/link 的 SMB 场景报告 `RENAME_UNSUPPORTED` 并保留 `.part`，不会复制覆盖正式文件。
- 路径逃逸、Windows 保留名、Unicode/大小写/NFC/NFD 和 FAT32 4 GiB 边界有模拟测试。

### 2.6 输出、日志和电源

- `auto/human/plain/json` 输出；JSON 通过 `--format json` 启用。
- TTY 动态显示总进度、当前文件、速度、平均速度、ETA、连接和来源。
- 校验阶段显示当前文件、已读字节/总量及独立校验速度。
- 最终退出前强制刷新进度，避免最后一帧停留在 `verifying`；completed 状态清除校验字段。
- JSON 日志默认 10 MiB 轮转、保留 5 份；token、Authorization、Cookie、签名 URL 和敏感字段脱敏。
- macOS `caffeinate` 启动/终止有真实子进程测试；Linux/Windows 主要为适配器注入测试。

## 3. 模块进度

| 模块 | 主要职责 | 当前验证情况 |
|---|---|---|
| `cli.py` | 参数解析、命令编排、退出码、进度输出 | 单元、CLI 集成、子进程和 PTY 覆盖。 |
| `config.py` | 默认路径、运行配置、URL 校验 | 平台路径、环境变量和非法配置测试。 |
| `metadata.py` | 仓库元数据、commit 和文件摘要 | model/dataset、revision、manifest 与摘要测试。 |
| `selection.py` | include/exclude glob | 并集、exclude 优先和空选择测试。 |
| `coordinator.py` | 任务生命周期与各组件协调 | 多文件、未知大小、中断、校验和错误流测试。 |
| `scheduler.py` | chunk/file 调度和全局连接预算 | 并发、失败、generation 和连接上限测试。 |
| `http_download.py` | HTTP Range、重定向和响应校验 | 本地回环及 MockTransport 异常矩阵。 |
| `sources.py` | 来源优先级、健康、冷却和故障转移 | 假时钟、失败轮次和来源策略测试。 |
| `proxy.py` | 显式/环境/系统代理与 NO_PROXY | 优先级、脱敏和代理注入测试。 |
| `auth.py` | token 与认证错误分类 | 401/403/gated、重定向和 Cookie 策略测试。 |
| `state.py` | SQLite 持久化和恢复 | 并发提交、锁、schema、DB 错误和崩溃注入。 |
| `files.py` | `.part`、空间检查和安全发布 | no-replace、路径、ENOSPC/EROFS/EIO 和 rename 注入。 |
| `verification.py` | SHA256、Git blob SHA1、大小校验 | 正常、损坏、无摘要和 LFS 指针场景。 |
| `progress.py` | 速率、ETA 和快照 | 固定时钟、采样窗口、校验速度和字段清理测试。 |
| `output.py` | JSON/plain/human 渲染 | 事件字段、单位、校验上下文和最终快照测试。 |
| `logging_setup.py` | 日志轮转与脱敏 | 权限、敏感信息、控制字符和轮转测试。 |
| `power.py` | 跨平台防睡眠适配 | macOS 真实进程；Linux/Windows 注入。 |

## 4. 测试与构建记录

### 4.1 全量回归

执行日期：2026-12-19。

| 环境 | 依赖范围 | 命令 | 结果 |
|---|---|---|---|
| Python 3.12.16 | 主测试环境 | `python -m pytest` | **433 passed in 73.24s**，退出码 0。 |
| Python 3.11.18 | `huggingface-hub 0.30.2`、`httpx 0.27.2` | `python -m pytest` | **433 passed in 71.83s**，退出码 0。 |
| Python 3.13 | `huggingface-hub 0.30.2`、`httpx 0.27.2` | `python -m pytest` | **433 passed in 69.60s**，退出码 0。 |
| Python 3.12.16 | 主测试环境 | `ruff check src tests` | **All checks passed!** |

故障注入测试中，本地测试服务器可能输出预期的断连 Traceback；只要 pytest 退出码为 0 且无失败用例，就不视为产品测试失败。

### 4.2 打包与隔离安装

已有检查结果：**PASS**。

- Python 3.11 环境安装 sdist。
- Python 3.12 环境安装 wheel。
- 5 个帮助命令可执行。
- 空任务 `list --format json` 返回 `{"tasks":[]}`。
- 从 sdist 可重建同名 wheel。
- `requirements.lock` SHA256：`eb908d4d0b179a122af36a5ce855f3fbc0ea266947cc38ef4ceb10f1b1d838ae`。

发行制品：

| 文件 | 大小 | SHA256 |
|---|---:|---|
| `dist/hf_downloader-0.1.0-py3-none-any.whl` | 79,915 bytes | `520fc5fca1be946e493d2c223d1199d115d7723c61fc8d0863841b5498c80965` |
| `dist/hf_downloader-0.1.0.tar.gz` | 70,669 bytes | `116fdc42121a0ea6d8b6b216d985580227425f5af9eaa6fe6c24a9442a6f0475` |

`dist/` 是本地构建产物，已加入 `.gitignore`，不随源码提交。

## 5. 性能、资源与 ETA 记录

所有数值均来自当前 Mac 上的本地回环/受控限速 fixture，不是公网基准。

### 5.1 PERF-001 受控对照

- 有效载荷：512 MiB。
- chunk：32 × 16 MiB。
- 下载器连接数：8。
- 聚合限速：8 MiB/s。
- 3 轮测量并交替 `hf` 与 `hf-downloader` 顺序。
- 每轮有效正文跨度均至少 60 秒：`hf` 约 70.80–71.15 秒，下载器约 64.20–64.21 秒。
- 有效正文吞吐比：`dl/hf = 1.107153`。
- 墙钟时间比：`1.102452`。
- 结论：该本地样本满足主指标 `>= 0.90`，不能外推公网。

### 5.2 PERF-002 长稳与资源样本

- 有效载荷：2.5 GiB 单文件 `weights.bin`。
- 固定速率约 8 MiB/s，8 连接，真实 PTY，full verify。
- 返回码 0，正文跨度 320.513 秒，总墙钟 321.712 秒。
- 主进程 RSS 峰值：89.125 MiB，低于 512 MiB。
- TTY 帧间隔 p95：116.643 ms，低于 200 ms；最大 283.212 ms。
- 最终文件大小和 SHA256 正确。
- 尚未完整验证：多文件、等待重试、错误/换源/完成事件零丢失计数、暂停响应时间和所有退出阶段。

### 5.3 PERF-003 ETA 样本

| 稳定传输后的目标时刻 | ETA | 实际剩余时间 | 相对误差 | 门槛 |
|---:|---:|---:|---:|---:|
| 60 秒 | 270 秒 | 259.800 秒 | 3.926% | <=20% |
| 90 秒 | 240 秒 | 229.720 秒 | 4.475% | <=20% |
| 120 秒 | 207 秒 | 199.778 秒 | 3.615% | <=20% |

该样本为单文件固定速率场景。验收规范要求的多文件集合尚未完整执行，因此只能记为“单文件样本数值达标”，不能签署完整 PERF-003。

### 5.4 PERF-004 与 SRC-001

- PERF-004：真实公网/镜像速度观察未执行。
- SRC-001：尚未完成两个独立非官方公共镜像验证，不能宣称多公共镜像验收通过。

## 6. 主要未完成事项

按对发布结论的影响排序：

1. **真实网络与认证**：公网 HF/CDN、真实 429/5xx、认证代理、真实 gated 账号和许可流程。
2. **完整可靠性序列**：连续 20 轮“下载一部分—Ctrl+C—resume”、至少 5 次强杀、20 次连接故障，以及真实断网恢复。
3. **真实文件系统**：物理 SMB、exFAT、FAT32、磁盘满、只读/故障挂载、外接盘断开及恢复。
4. **跨平台真机**：Windows 10/11、主流 Linux、MAX_PATH、路径规范化和真实电源行为。
5. **完整性能场景**：多文件长稳、重试/换源期间事件不丢、暂停响应、完整 ETA 多文件集合和公网速度。
6. **公共来源矩阵**：两个独立非官方镜像的 TLS、固定 commit、大小文件、Range、重定向和错误分类。
7. **电源与异常退出**：`pmset`/系统电源断言、所有退出阶段及 SIGKILL 后系统回收。

逐项证据见 [04-acceptance-report.md](04-acceptance-report.md)。

## 7. 本轮收尾变更

- `_ProgressReporter.close()` 在停止并 join 后台线程后强制执行一次最终 `poll(force=True)`，并忽略最终上报异常以避免覆盖任务原始结果。
- 增加 JSON 和 human 两种格式的校验进度、当前文件、read/total/bps 以及 completed 清理回归测试。
- 增加 0 文件选择的 CLI 测试，确认退出 2、`NO_FILES_SELECTED`、无 JSON 结果污染且不创建目标目录。
- 增加 Content-Range 错误终点 `bytes 2-5/10` 的写入前拒绝测试；与错误起点、错误 total 一并覆盖。
- 新增 `README.md`、`PROGRESS.md`、`04-acceptance-report.md` 和 `.gitignore`。
- 按用户明确要求初始化本地 git 并创建本地提交；不执行推送。

## 8. 后续更新要求

后续每完成一项真实环境验收，应在验收报告中补充：

- 执行日期、设备/操作系统、网络与来源。
- 仓库、revision、文件大小和摘要。
- 实际命令、任务 ID、退出码和关键日志。
- 样本时长、轮次、原始结果位置及统计口径。
- 失败现象、修复提交和复测结果。
- 若缩小 P0 范围，必须记录用户与验收负责人的明确书面确认；不能用模拟结果替代真机结论。
