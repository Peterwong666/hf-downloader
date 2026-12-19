# Hugging Face 本地下载器技术 Spec

- 创建日期：2026-12-18
- 文档状态：待用户评审
- 文档类型：概要设计（HLD）加关键下载链路详细设计
- 系统阶段：全新本地工具
- 读者：Python 开发、测试、跨平台维护人员
- 上游文档：[需求文档](01-requirements.md)

## 1. 设计定位与约束

本 Spec 描述模块边界、命令与内部契约、持久化模型、下载算法和故障处理，不给出源代码，也不规定逐行实现。

证据标记含义：`[Data-backed]` 表示来自本次实测或已确认的上游需求；`[Expert judgment]` 表示工程设计选择；`[Research-backed]` 表示需要外部标准或已验证资料支持的事实；`[Hypothesis]` 表示尚未验证、必须在评审或实现早期确认的假设。本文没有把任何未实测的公共镜像声明为可用服务。

| 决策或约束 | 结论 | 依据 |
|---|---|---|
| 首版语言 | Python 3.11+，当前本机 Python 3.12.16 可作为验证环境 | 用户明确要求；环境实测 `[Data-backed]` |
| 下载内核 | 自主调度 HTTP 分块，`huggingface_hub` 只负责元数据和认证集成 | 需要跨来源续传、低速判定和精确进度 `[Data-backed]` |
| 终端 | TTY 动态界面；非 TTY 普通文本；可选 JSON 事件流 | 兼容 SSH、日志重定向和自动化 `[Expert judgment]` |
| 状态存储 | 本机用户状态目录中的 SQLite；目标盘只保存临时分块文件 | 避免在 exFAT/SMB 上依赖 SQLite WAL 和锁行为 `[Expert judgment]` |
| 默认并发 | 全局 8 个 HTTP 连接，不是每文件 8 个连接 | 复用本次 `--max-workers 8` 经验并限制资源上限 `[Data-backed]` |
| 分块大小 | 16 MiB，末块按实际长度 | 在请求开销、重下浪费和状态数量之间折中 `[Expert judgment]` |
| 性能基线 | 受控环境不低于官方 `hf` 对照吞吐的 90%，内存峰值不超过 512 MiB | 已确认的验收指标 `[Data-backed]` |

## 2. 系统架构

### 2.1 架构总览

系统采用单进程、模块化的本地架构。一个任务同一时刻只能由一个调度器执行；进程内可以有多个工作协程或线程，但共享全局连接预算。选择单进程而不是本地服务，是因为首版只有一个本机用户，不需要端口、后台守护进程和远程 API。

```mermaid
graph TB
    CLI["CLI 与输出适配"]
    Task["任务协调器"]
    Meta["元数据与认证适配器"]
    Preflight["环境预检"]
    Scheduler["分块调度器"]
    Source["来源与代理管理器"]
    Worker["HTTP 下载工作器"]
    Files["文件与校验管理器"]
    State[("SQLite 状态库")]
    Progress["进度与 ETA"]
    Sleep["平台防睡眠适配器"]
    Log["本地脱敏日志"]
    HF["Hugging Face 官方源"]
    Mirror["已验证的公共镜像"]

    CLI --> Task
    Task --> Meta
    Task --> Preflight
    Task --> State
    Task --> Scheduler
    Task --> Files
    Task --> Progress
    Task --> Sleep
    Scheduler --> Source
    Scheduler --> State
    Scheduler --> Worker
    Worker --> Source
    Worker --> Files
    Meta --> HF
    Source --> HF
    Source --> Mirror
    Worker --> HF
    Worker --> Mirror
    Task --> Log
    Worker --> Log
    Source --> Log
```

任务协调器驱动状态转换，不直接执行网络字节读写。元数据与认证适配器隔离官方库行为；来源管理器只决定“从哪个端点、经哪条代理路线取数”；工作器负责单次 HTTP 请求；文件管理器负责偏移写入、刷盘、原子改名和摘要。所有状态变更通过任务协调器和状态库事务完成，避免界面或工作器直接修改任务状态。

### 2.2 模块边界

| 模块 | 单一职责 | 输入 | 输出 | 不负责 |
|---|---|---|---|---|
| CLI 与输出适配 | 解析命令并呈现任务快照 | 命令参数、任务事件 | 退出码、终端文本或 JSON | 下载调度、HTTP 重试 |
| 任务协调器 | 推进一个任务从预检到结束 | 下载请求、恢复请求、系统信号 | 任务状态与生命周期事件 | 计算 ETA、直接发送 HTTP |
| 元数据与认证适配器 | 取得固定 commit 和文件清单 | repo ID、类型、revision、凭据 | `Manifest` | 选择公共下载镜像、写入模型文件 |
| 环境预检 | 判断本机是否具备写入和持续下载条件 | 目标路径、清单、代理配置 | 预检报告或分类错误 | 仓库授权审批 |
| 来源与代理管理器 | 维护来源能力、健康分数和冷却状态 | 来源清单、请求结果、代理配置 | 排序后的可用来源 | 文件偏移持久化 |
| 分块调度器 | 在全局连接预算内分配待下载分块 | 文件队列、来源列表、空闲连接 | 分块领取与完成事件 | 终端渲染、登录流程 |
| HTTP 下载工作器 | 执行一次范围请求并校验响应 | 来源、URL、偏移、长度 | 字节流和请求结果 | 决定任务最终状态 |
| 文件与校验管理器 | 安全写入 `.part` 并验证最终内容 | 字节流、文件记录、目标路径 | 已刷盘区间、校验结果 | 选择镜像、网络重试 |
| 状态库 | 原子保存任务和分块进度 | 事务性状态变更 | 可恢复记录 | 保存令牌或代理密码 |
| 进度与 ETA | 将累计字节和时间样本转换为显示值 | 字节计数、阶段、时间 | 速度、ETA、百分比 | 修改下载数量 |
| 防睡眠适配器 | 在活跃阶段持有系统抑制断言 | 获取/释放请求 | 平台状态或警告 | 保持显示器常亮 |
| 日志 | 记录可诊断且脱敏的本地事件 | 结构化事件 | 轮转日志文件 | 远程上报 |

依赖方向为 CLI → 任务协调器 → 各能力模块；工作器和文件管理器不反向调用 CLI。进度、日志和防睡眠通过任务事件协作，不形成循环依赖。

## 3. 命令与接口契约

### 3.1 命令行接口

命令的工作名称为 `hf-downloader`。打包时若需要更换可执行文件名，必须同步修改帮助、验收脚本和文档；在当前契约中统一使用此名称。

#### `download`

```text
hf-downloader download REPO_ID --dest DIRECTORY [选项]
```

| 参数 | 类型 | 必填 | 默认值 | 约束与含义 |
|---|---|---|---|---|
| `REPO_ID` | 位置字符串 | 是 | 无 | 非空，符合 `namespace/name` 或官方支持的单段仓库形式；长度和字符校验交给官方元数据层并配合本地路径检查。 |
| `--dest` | 路径 | 是 | 无 | 必须是目录或可创建目录的父路径；解析为绝对路径。正式文件和 `.part` 只能写入该目录，SQLite 固定按 4.1 存放在本机用户状态目录。 |
| `--repo-type` | 枚举 | 否 | `model` | 仅允许 `model`、`dataset`。 |
| `--revision` | 字符串 | 否 | 未指定 | 可为分支、标签或 commit。恢复未完成任务时沿用已固定 commit；与任务记录不一致时拒绝混用。 |
| `--include` | 可重复 glob 字符串 | 否 | 全部文件 | 对仓库相对路径匹配；多次出现为并集。 |
| `--exclude` | 可重复 glob 字符串 | 否 | 无 | 对仓库相对路径匹配；排除优先于包含。 |
| `--source` | 字符串 | 否 | `auto` | `auto` 或内置/自定义来源 ID。指定单一来源时不自动切换到其他来源，但仍可按规则重试该来源。 |
| `--max-connections` | 整数 | 否 | `8` | 范围 1–16；表示所有文件共享的总连接数。 |
| `--proxy` | 字符串 | 否 | 自动检测 | 可为代理 URL、`none` 或 `system`。显式代理优先于环境变量和系统代理。 |
| `--verify` | 枚举 | 否 | `auto` | `auto` 校验本次新完成文件并信任已完成任务记录；`full` 对已有正式文件也重新计算摘要；`size` 对新文件只校验大小并明确降低保证级别。 |
| `--no-prevent-sleep` | 布尔开关 | 否 | 关闭 | 传入后不获取防睡眠断言，并在界面显示“未阻止系统睡眠”。 |
| `--format` | 枚举 | 否 | 自动 | `human`、`plain`、`json`。自动模式在 TTY 使用 `human`，非 TTY 使用 `plain`。 |

`--include` 和 `--exclude` 的 glob 语义必须在帮助中说明：`*` 不跨 `/`，`**` 可跨目录；匹配对象始终是使用 `/` 的仓库相对路径。选择结果在预检中显示文件数和总字节数，过滤后为 0 时以退出码 2 结束。

未指定 `--revision` 时：

- 同一仓库、目标目录和选择条件存在未完成任务，则恢复该任务固定的 commit，不重新解析到最新分支。
- 没有可恢复任务时，解析默认 revision 并固定返回的 commit SHA。
- 已完成任务再次运行时，只检查既有完成记录和文件状态，不自动升级到分支最新 commit。
- 对同一仓库类型、repo ID、目标目录和选择条件的已有任务，显式解析出不同 commit 时，无论任务是否完成，均以 `REVISION_CHANGED` 退出码 2 拒绝，不把新 commit 写入旧任务。用户可恢复或重跑原任务，或改用新的目标目录。
- `--max-connections`、`--source` 和 `--proxy` 只覆盖本次执行；`--verify` 可在直接 `download` 时调整并更新任务记录。新任务的 verify 默认 `auto`；已有任务未显式传入时沿用最近保存值。这些运行选项不参与 `identity_hash`，也不改变文件 manifest。

#### `resume`

```text
hf-downloader resume --task TASK_ID [--max-connections N] [--source auto|SOURCE_ID] [--proxy VALUE] [--format FORMAT]
```

`TASK_ID` 为本机任务记录中的 UUID。恢复操作从状态库读取 repo、commit、目标目录、过滤条件和摘要配置，不接受另一组文件选择参数。任务不存在时退出码 2；任务已完成时输出完成摘要并以 0 结束；另一个进程持有同一任务锁时退出码 2，并显示持有进程信息。

#### `list`

```text
hf-downloader list [--state active|completed|all] [--format table|json]
```

任务状态使用以下稳定枚举，中文界面只做展示映射：

| 状态枚举 | 含义 | 是否属于默认 active |
|---|---|---|
| `preflight` | 元数据、路径、空间或来源预检尚未结束 | 是 |
| `downloading` | 至少一个文件正在下载或等待分块调度 | 是 |
| `retry_wait` | 因网络、限流或来源冷却等待下一次尝试 | 是 |
| `verifying` | 网络下载结束，正在校验或原子落盘 | 是 |
| `paused` | 用户中断后安全暂停 | 是 |
| `failed_recoverable` | 可自动重试的本轮运行失败，状态保留 | 是 |
| `failed_terminal` | 当前运行停止自动重试；修正外部条件后仍可 resume | 否，仅 `all` 显示 |
| `completed` | 所有选中文件已按记录的校验策略完成 | 否，由 `completed` 筛选 |

`--state` 默认 `active`，显示前六种未完成状态；`completed` 只筛选 `completed`；`all` 同时包含 `failed_terminal`。输出任务 ID、仓库、目标目录、状态、已提交字节、总字节、更新时间和最后错误码。`list` 不访问网络，也不获取防睡眠断言。

### 3.2 输出事件契约

`--format json` 每行输出一个独立 JSON 对象，不输出动态控制符。公共字段如下：

| 字段 | 类型 | 约束 |
|---|---|---|
| `timestamp` | ISO 8601 字符串 | 带时区。 |
| `task_id` | 字符串 | 任务 UUID；任务创建前的预检事件可为空。 |
| `event` | 字符串 | `preflight`、`state_changed`、`progress`、`source_changed`、`retry`、`verification`、`completed`、`error` 之一。 |
| `level` | 字符串 | `info`、`warning`、`error`。 |
| `code` | 字符串 | 稳定的机器可读事件码，例如 `SOURCE_SLOW`、`DISK_FULL`。 |
| `message` | 字符串 | 面向用户且已脱敏的说明。 |
| `bytes_committed` | 整数 | 已持久化分块字节数；未知总大小时仍可为非负值。 |
| `bytes_total` | 整数或 null | 选中文件总大小；未知时为 null。 |
| `file_path` | 字符串或 null | 仓库相对路径，不包含令牌。 |
| `source_id` | 字符串或 null | 当前来源 ID，不包含代理密码。 |

结束事件必须包含 `exit_code`。JSON 输出不得把堆栈、请求头或完整代理 URL 写入 `message`。

### 3.3 内部操作契约

| 操作 | 关键参数 | 成功结果 | 主要错误 |
|---|---|---|---|
| `MetadataService.resolve` | repo、类型、revision、凭据 | 固定 `commit_sha`、文件清单、总字节 | `AUTH_REQUIRED`、`LICENSE_REQUIRED`、`REPO_NOT_FOUND`、`METADATA_UNAVAILABLE` |
| `StateStore.open_or_create` | 规范化任务身份、manifest、配置 | 新任务或与清单一致的已有任务 | `TASK_CONFIG_MISMATCH`、`SCHEMA_NEWER`、`DB_LOCKED` |
| `Preflight.run` | 目标目录、文件清单、代理、来源 | 可写空间、文件系统和路径报告 | `DISK_FULL`、`READ_ONLY_FS`、`FILE_TOO_LARGE_FOR_FS`、`PATH_CONFLICT` |
| `SourceManager.probe` | 固定 manifest、候选来源、代理路线 | 每个来源的元数据/内容/Range 能力及初始延迟 | 单个来源失败不中断；全部不可用时返回 `ALL_SOURCES_UNAVAILABLE` |
| `ChunkScheduler.claim` | 任务 ID、连接预算、可用来源 | 文件 ID、偏移、长度、来源 | 无待处理分块时返回空；永久文件错误单独上报 |
| `HttpFetcher.fetch` | 来源、commit、相对路径、偏移、长度、目标流 | 实际字节数、是否支持 Range、响应摘要元数据 | 超时、连接重置、429、5xx、`INVALID_CONTENT_RANGE`、`AUTH_FORBIDDEN` |
| `FileStore.write_chunk` | 文件记录、偏移、字节流 | 刷盘后的分块 | `DISK_FULL`、`IO_ERROR`、`PATH_ESCAPE` |
| `FileStore.finalize` | 文件记录、预期大小和摘要 | 正式路径与验证级别 | `SIZE_MISMATCH`、`CHECKSUM_MISMATCH`、`FINAL_FILE_CONFLICT` |
| `SleepGuard.acquire/release` | 任务 ID、活跃阶段 | 平台断言状态 | 不支持时返回警告，不作为下载失败 |

内部错误必须携带稳定代码、是否可重试、建议用户动作和来源 ID。异常不得直接把第三方响应体中的敏感信息写入终端。

## 4. 数据设计

### 4.1 任务身份与状态位置

状态库默认位于当前用户的本机状态目录：

- macOS：`~/Library/Application Support/hf-downloader/state.sqlite3`
- Windows：`%LOCALAPPDATA%\hf-downloader\state.sqlite3`
- Linux：`$XDG_STATE_HOME/hf-downloader/state.sqlite3`，未设置时为 `~/.local/state/hf-downloader/state.sqlite3`

这些路径属于设计约定 `[Expert judgment]`。状态库不保存 token、Cookie、代理密码或完整认证请求头。

目标目录下创建隐藏的 `.hf-downloader/parts/`，临时文件使用任务 ID 和文件 ID 命名，并与正式文件位于同一卷，以便原子改名。临时目录不保存数据库。任务完成且临时目录为空后删除可删除的空目录；不得删除用户已有的同名非空目录。

首版不迁移或复用 `hf` CLI 留下的 `.incomplete` 文件。它们可以由用户自行保留或清理，下载器不得在未确认其格式和偏移状态时写入这些文件。

### 4.2 实体关系

```mermaid
erDiagram
    TASK ||--|{ FILE_ITEM : contains
    FILE_ITEM ||--|{ CHUNK : divides
    TASK ||--o{ TASK_EVENT : records

    TASK {
        uuid id PK
        text identity_hash UNIQUE
        text repo_type
        text repo_id
        text requested_revision
        text commit_sha
        text dest_root
        text selection_hash
        text status
        integer bytes_total
        integer bytes_committed
        integer max_connections
        text verify_mode
        timestamp created_at
        timestamp updated_at
        integer schema_version
    }

    FILE_ITEM {
        uuid id PK
        uuid task_id FK
        integer file_index
        text repo_path
        integer expected_size
        text checksum_algorithm
        text expected_checksum
        text verification_level
        text status
        integer bytes_committed
        text part_path
        text final_path
        timestamp verified_at
        text last_error_code
    }

    CHUNK {
        integer id PK
        uuid file_id FK
        integer chunk_index
        integer offset_bytes
        integer length_bytes
        text status
        integer attempts
        text last_source_id
        timestamp updated_at
    }

    TASK_EVENT {
        integer id PK
        uuid task_id FK
        timestamp created_at
        text level
        text code
        text source_id
        text message
    }
```

`TASK_EVENT` 只保留近期诊断事件，详细日志进入轮转文件。来源实时吞吐、RTT、连续失败和冷却截止时间保存在内存中，不需要跨进程复用；重启后重新探测，避免把过期的网络状态当成永久结论。

### 4.3 一致性规则

1. `identity_hash` 由规范化后的 repo 类型、repo ID、commit、绝对目标路径和选择配置计算。已有任务的这些字段不可原地改变。
2. 每个文件在任务内的 `repo_path` 唯一；路径比较还需按目标平台规则检测大小写和规范化冲突。
3. 每个文件按 16 MiB 连续划分分块，最后一块长度可小于 16 MiB；`offset_bytes + length_bytes` 不得超过 `expected_size`。0 字节文件不创建 chunk，其大小校验和 finalize 条件直接成立。
4. 分块状态为 `pending`、`downloading`、`committed`、`failed`。进程启动或用户 resume 时，把遗留的 `downloading` 和 `failed` 重置为 `pending`，因为未提交的写入不能视为完整。若文件仍带有摘要不符或本地永久错误等文件级阻塞，协调器必须先按恢复策略清除该阻塞，不能只重置 chunk 就绕过校验或磁盘错误处理。
5. 工作器先写临时文件并 `flush`/`fsync`，再提交 SQLite 事务。事务同时把分块改为 `committed`、增加文件和任务的 `bytes_committed`、更新时间和必要事件。
6. 同一文件的分块可以乱序提交。全部提交只表示 `.part` 的预期区间均已落盘，不表示文件已通过最终校验。
7. 任务状态和计数必须满足：任务已提交字节等于其文件计数之和，文件计数等于已提交分块长度之和。测试应在每次状态迁移后验证该不变量。
8. SQLite 使用事务、外键约束和单任务进程锁。采用适合本地回滚日志的模式，不要求 WAL；忙碌等待超时后报告 `DB_LOCKED`，不得强行删除锁文件。
9. 状态 schema 带版本号。启动时只执行经过测试的向前迁移；遇到更高版本数据库时停止并提示升级，不向下改写。

## 5. 下载流程与关键算法

### 5.1 主流程

```mermaid
sequenceDiagram
    participant U as 用户
    participant C as 任务协调器
    participant M as 元数据层
    participant P as 预检与来源管理
    participant S as 调度器
    participant W as HTTP 工作器
    participant F as 文件与状态库
    participant G as 防睡眠

    U->>C: download(repo, dest, options)
    C->>M: 解析固定 commit 与 manifest
    M-->>C: 文件大小和可用摘要
    C->>F: 创建或恢复任务
    C->>P: 检查磁盘、路径、代理和来源
    P-->>C: 预检通过
    C->>G: 获取活跃阶段断言
    loop 直到所有分块完成或任务中止
        S->>W: 分配分块与来源
        W->>P: 请求并验证 HTTP 响应
        W->>F: 写入指定偏移并刷盘
        F-->>S: 提交分块事务
        S->>P: 报告成功、速度或失败
    end
    C->>F: 按文件顺序读取并校验大小/摘要
    F-->>C: 校验通过并原子改名
    C->>G: 释放断言
    C-->>U: 完成摘要与退出码 0
```

如果权限、磁盘或元数据预检失败，流程在获取防睡眠断言前结束。如果下载中某个来源失败，调度器把分块重新置为 `pending`，记录来源事件并选择其他来源；已提交分块不受影响。成功、失败、暂停、Ctrl+C 和未预期异常路径都必须通过 `finally` 或等效机制释放本次运行获取的防睡眠引用。

### 5.2 元数据与 commit 固定

官方元数据通过 `huggingface_hub` 的仓库信息能力取得，并请求文件元数据。数据集使用对应的官方数据集接口。文件清单至少包含相对路径、大小、commit 和可用摘要；具体库方法名和版本在实现时依据锁定版本的 API 确认，不在本 Spec 中虚构。

官方源不可达但某个公共镜像的元数据兼容性已验证时，可以从该镜像取得清单。清单保存后，下载不再依赖镜像的元数据 API，只需要其文件 resolve 能力。若不同来源对同一 commit 返回不同大小或文件集合，以首次固定且通过一致性检查的清单为基线，并隔离冲突来源。

### 5.3 来源清单与 URL 规则

每个 `SourceProfile` 包含：

| 字段 | 说明 |
|---|---|
| `id` | 稳定的本地标识，例如 `official` 或发布清单中的镜像 ID。 |
| `kind` | `official`、`public_mirror`、`custom`。 |
| `resolve_base` | 已验证的文件访问根地址。 |
| `metadata_capable` | 是否能提供兼容的仓库元数据；默认 false。 |
| `auth_policy` | `official_only`、`anonymous` 或 `explicit_trusted`。 |
| `enabled` | 是否参与自动选择。 |
| `priority` | 新来源尚无速度样本时的初始顺序。 |

Hugging Face 兼容来源的文件 URL 使用 `{resolve_base}/{repo_id}/resolve/{commit_sha}/{escaped_relative_path}`。实现必须对路径各段正确转义并跟随受约束的重定向。非兼容自定义服务不能仅因用户填写了一个域名就套用该模板；首版自定义来源也必须实现同一 resolve 契约，或明确只作为用户配置的 HF 兼容镜像。

默认来源清单随安装包版本发布，不通过网络远程执行或自动更新。官方源允许发送官方凭据；公共镜像固定为 `anonymous`。若用户希望自定义可信镜像接收凭据，必须显式配置 `auth_policy=explicit_trusted`，该选项默认关闭。

截至文档编写时，公开搜索只能确认部分镜像站点的使用说明，不能证明其当前 API、Range、大文件和摘要行为均兼容。因此，具体公共域名必须在发布前通过《03-acceptance.md》第 9 节的来源验收并写入内置清单；至少两个不同的非官方公共镜像通过后，才能启用“多个公共镜像自动切换”的完成声明。同一运营站点的别名只算一个来源。未通过验证的候选不得因为“内置”而自动获得信任。

### 5.4 Range 与不支持 Range 的降级

1. 对大于一个分块的文件，先通过小范围 GET 或实际首块请求探测 Range；不使用不可靠的 `HEAD` 结果作为唯一依据。
2. 响应为 `206` 时，校验 `Content-Range` 的起点、终点和总大小。起点和终点必须对应本次请求；总大小存在时必须等于 manifest 中的 `expected_size`。
3. 响应为 `200` 且返回完整内容时，将该来源对该文件标记为 `range_unsupported`。只有请求从文件起点开始时才能进入顺序流式模式；偏移大于 0 的请求不得把完整响应当成当前分块写入。
4. 所有可用来源均不支持 Range 时，该文件采用单连接顺序下载。进程内可定期记录连续写入位置，但连接中断或进程重启后该文件只能从文件起点重新下载；其他已完成文件和支持 Range 的文件不受影响。界面必须显示“当前来源不支持断点续传”。
5. 返回 `416`、异常 `Content-Range` 或与预期大小不符时，不允许通过删除任务状态盲目重试；按 `CONTENT_RANGE_INVALID` 进入一致性错误处理。

### 5.5 低速判定与来源切换

来源健康度按“来源 ID + 代理路线”统计，避免把代理故障误算到镜像本身。

- 连接超时默认 10 秒；连续 30 秒没有收到任何字节视为空闲超时。
- 一个来源连续 30 秒的有效吞吐低于 2 MiB/s，并且期间没有完成任何分块，记为一次低速评估。
- 连续两次连接失败、HTTP 5xx 或两次低速评估后，该来源冷却 60 秒。冷却结束允许一次小请求探测；成功后逐步恢复，不立即赋予全部连接。
- 只有当备选来源近期成功，且其平滑吞吐至少为当前来源的 1.5 倍时，才把新分块优先改派给备选来源。
- 切换影响后续分块。正在传输的请求只有在超时、连接错误或主动取消后才重排队，不为了追求理论最快速度频繁中断正常连接。
- 所有来源都处于低速状态时，选择近期表现最佳者继续，不进行无意义的循环切换。
- `429` 响应优先遵守 `Retry-After`；没有该头时使用退避。退避从 1 秒开始，上限 60 秒，加入随机抖动。

上述阈值是默认运行参数 `[Expert judgment]`，通过内部 `RuntimeConfig` 注入测试，不要求普通用户逐项配置。修改默认值必须同步更新验收用例。

### 5.6 全局调度与背压

调度器只在连接数低于 `max_connections` 时领取新分块。大文件和小文件进入同一队列，避免多个大文件长期占满全部连接。默认策略为：

1. 优先重排队已经进行过、但未提交的分块，减少重复传输。
2. 优先接近完成的文件，使用户能更早得到完整可用文件。
3. 在文件之间轮换，避免单个文件垄断连接。
4. 每个工作器同一时间只处理一个分块；内存中只保留当前读取缓冲区，不把整个大文件读入内存。
5. 终端变慢或日志写入阻塞不能反压网络读取到死锁；输出队列设置上限并丢弃重复的进度刷新，但不得丢弃错误和完成事件。

### 5.7 校验与正式落盘

文件先写入任务专属 `.part`。所有分块提交后，按文件路径顺序读取临时文件并验证：

1. 实际字节数必须等于 `expected_size`。
2. 元数据存在 `lfs.sha256` 或明确等价的正文 SHA-256 字段时，计算 SHA-256 并比较。
3. 非 LFS 文件使用 `blob_id` 时，按 Git blob 格式计算 SHA-1，即把 `blob <size>\0` 前缀与文件正文一起摘要。实现必须确认该 `blob_id` 对当前文件表示正文 Git blob；如果它实际指向 LFS 指针，则不得用于大文件正文。
4. 没有可用正文摘要时，`verification_level=size`，输出“仅大小校验”。
5. 摘要计算期间任务状态为 `verifying`，界面显示已读字节和当前校验文件。校验读取速度单独显示，不与网络下载速度混合。
6. 校验通过后，在同一卷内把 `.part` 原子移动到正式路径。移动前再次检查正式路径冲突；移动后更新文件和任务状态。
7. 新下载文件摘要不符时，清除该文件全部分块的完成状态，并在同一事务中把文件及任务的 `bytes_committed` 调整为剩余 committed chunk 的长度之和；清除全部 chunk 后这两个计数均归零，不能只改 chunk 状态而留下虚高计数。随后从官方或另一个元数据一致的可信来源重下。每个文件每次运行最多自动重下一次；再次不符则停止该文件并报告 `CHECKSUM_MISMATCH`。
8. 对不是由当前任务完成记录确认的既有正式文件，先检查路径、大小和可用摘要。大小不同、预期摘要不匹配或无法通过文件系统安全检查时，报告 `FINAL_FILE_CONFLICT`，默认不覆盖。存在可用摘要且 `auto`/`full` 验证通过时可跳过；没有可比对摘要时，`auto`/`full` 都不得把同大小等同于内容正确，应报冲突并提示用户可显式选择 `verify=size`。`verify=size` 允许仅按大小跳过同大小既有文件，但必须警告并记录“未验证内容”。
9. 首版不提供自动覆盖冲突正式文件的开关。finalize 前再次检查目标路径；若出现新的冲突文件则停止，不得通过 `os.replace` 等方式静默覆盖。用户在工具外显式移走或删除冲突文件后，下一次运行才可处理该路径。
10. 若进程在“正式文件已改名、文件完成事务尚未提交”之间崩溃，启动恢复发现该文件全部 chunk 已 committed、`.part` 已消失而正式文件存在时，应按任务的 verify 策略重新检查大小和可用摘要；通过后补记文件完成，不重新下载。无法确认或检查失败时进入 `FINAL_FILE_CONFLICT`，不得直接标记完成。

`--verify auto` 信任已完成任务的验证记录，不在每次 `list` 或恢复时重算整个仓库。`--verify full` 会重新读取已有正式文件并与可用预期摘要比对；若没有预期摘要，只能记录实际计算值并按“仅大小校验”披露，不能声称摘要验证通过。`--verify size` 只适用于用户明确接受降低内容保证的场景，即使存在摘要也不强制重算；JSON 和终端完成摘要都必须记录该模式。

## 6. 错误处理与恢复

| 错误类别 | 判定 | 自动动作 | 任务结果与退出码 |
|---|---|---|---|
| 代理不可达 | 显式或系统代理连接失败 | 不自动关闭用户显式代理；允许修改配置后恢复 | 预检失败或 `NETWORK_EXHAUSTED`，退出 5 |
| DNS、连接重置、TLS 临时错误 | 可重试网络异常 | 退避、更换来源、保留分块状态 | 持续无进展时失败可恢复，退出 5 |
| 429 | 限流 | 遵守 `Retry-After`，冷却来源 | 长期无进展后失败可恢复，退出 5 |
| 5xx | 服务端临时错误 | 换源与有限退避 | 同上 |
| 镜像 404 | 可能尚未缓存 | 标记该来源缺文件并尝试其他来源 | 全部来源均无文件时退出 6 |
| 官方 401/403 | 未认证、令牌失效、许可或权限问题 | 不向其他公共镜像转发凭据，不盲目换源 | 退出 3，并区分登录与仓库许可提示 |
| 公共镜像 401/403 | 匿名访问被拒绝 | 冷却该来源并尝试其他匿名来源 | 官方也确认无权限时退出 3；否则按来源不可用处理 |
| 416 或异常 Content-Range | 偏移、文件版本或响应不一致 | 停止该文件，不覆盖正式文件 | 退出 6 |
| 元数据/commit 不一致 | 来源清单与固定 manifest 冲突 | 隔离该来源；不混合不同版本字节 | 所有来源冲突时退出 6 |
| 磁盘满、只读、I/O 错误 | 本地文件系统错误 | 停止领取新分块，刷出并保留已完成状态 | 退出 4，修正环境后 resume |
| 路径逃逸或文件名冲突 | 仓库路径不安全或平台不兼容 | 在写入前拒绝相关任务 | 退出 4；若命令语法或用户输入的仓库 ID 本身不合法，则参数解析按退出 2 处理。任何路径都不得逃出 `dest`。 |
| 摘要错误 | 最终内容与预期不符 | 从可信来源自动重下一次 | 再次失败退出 6 |
| 用户 Ctrl+C | 收到中断信号 | 停止领取新分块，取消进行中的请求，保存状态并释放断言 | 退出 130；第二次信号也不得触发删除 `.part` 或状态库 |

“连续 10 轮所有可用来源均无成功连接、且没有新增已提交字节”后，任务进入 `failed_recoverable`，退出 5。只要期间有有效字节推进，计数就重置。该限制防止无限静默重试；重新运行 `resume` 会重新探测来源。

对于磁盘断开等本地错误，不应继续消耗网络带宽下载无法写入的数据。对于单文件永久错误，可以停止该文件并让其他文件继续，但最终任务不能显示“全部完成”；任务应为 `failed_recoverable` 或 `failed_terminal`，并汇总失败文件。

## 7. 平台适配

### 7.1 防睡眠

| 平台 | 实现约定 | 边界 |
|---|---|---|
| macOS | 使用 `/usr/bin/caffeinate`，参数组合覆盖系统空闲睡眠和磁盘睡眠，并通过进程退出关联或显式释放确保清理 | 不使用阻止显示器睡眠的参数；失败时警告但继续下载 |
| Windows | 使用 `SetThreadExecutionState` 的系统持续运行状态，并在退出时恢复 | 不请求无人值守的 away mode；具体行为需真机验证 |
| Linux | 优先使用 `systemd-inhibit` 或桌面环境提供的抑制接口 | 无可用接口时提示用户自行设置，不伪造成功状态 |

同一进程多个任务共享引用计数，只有活跃下载或校验任务需要断言。暂停、完成、失败终止和进入可恢复失败后释放。进程被强杀时，操作系统应自动回收关联断言；验收需确认没有遗留的本工具 `caffeinate` 进程。

### 7.2 文件系统与路径

- 写入前解析目标目录并检查每个仓库相对路径，拒绝绝对路径、盘符、`..` 逃逸和符号链接把正式路径带出目标树的情况。
- 对 Windows 保留设备名、结尾点/空格、路径长度和大小写不敏感冲突进行预检；无法支持的文件给出具体路径。
- 对 FAT32 按其单文件大小上限预检；exFAT、NTFS、APFS 等以实际系统返回能力为准，不硬编码未经核实的上限。
- 可用空间按尚需写入的未提交数据和安全余量估算。安全余量为 `min(1 GiB, max(64 MiB, 总选中字节的 1%))`；恢复任务只计算尚未提交的数据，但不把空洞文件的逻辑长度误当成已占用空间。
- SMB、NFS 和外接盘不承担状态库。临时写入仍可能受网络文件系统缓存和锁影响，因此必须处理 `fsync`、重命名和 I/O 错误，不能假设其行为与本地 APFS 相同。

## 8. 可观察性、安全与性能设计

### 8.1 进度与 ETA

进度模块维护以下指标：

- `bytes_total`：选中文件预期总大小；未知时为 null。
- `bytes_committed`：已刷盘并由状态库确认的分块字节。
- `bytes_received_window`：最近 30 秒有效网络字节样本。
- `verification_bytes_read`：校验阶段已读取字节。

下载阶段总百分比使用 `bytes_committed / bytes_total`。当前文件可额外显示正在接收但尚未提交的字节，并明确其不计入完成进度。速度使用 5 秒采样、30 秒滑动窗口或等效 EWMA；启动样本不足时显示 `--`，至少取得 10 秒样本后再显示稳定 ETA。ETA 按剩余未提交字节和平滑速度计算，每秒最多更新一次。

校验阶段单独显示“校验中”，不能把已完成的 100% 下载误显示为任务结束。未知总大小、速度为 0、任务暂停或等待重试时，ETA 显示 `--` 和当前原因。

### 8.2 日志与诊断

- 日志按大小轮转，默认单文件 10 MiB、保留 5 个历史文件。
- 每条任务日志带任务 ID、阶段、文件 ID、来源 ID 和稳定错误码。
- 记录每次换源的原因、低速窗口、HTTP 状态、Retry-After 和重试次序，不记录完整敏感请求头。
- 代理 URL 只显示协议、主机和端口；若包含用户名或密码，必须替换为 `***`。
- 终端“日志位置”指向实际文件；`list` 和 `resume` 不打印任何凭据。
- 默认没有远程遥测。崩溃报告只在用户主动提交日志时离开本机。

### 8.3 认证与凭据边界

官方请求可使用 `HF_TOKEN` 或 `huggingface_hub` 已管理的本机登录状态。令牌只进入官方源或用户显式信任的自定义源；发往公共镜像和跨域重定向的请求必须移除 `Authorization`。实现不能仅根据重定向后的域名后缀判断信任，应使用明确的来源信任策略。

登录成功、令牌有效和仓库许可通过是三个不同检查。错误消息应分别提示：

- 未提供凭据或凭据失效；
- 已认证但尚未接受仓库许可；
- 账号或令牌没有仓库读取权限；
- 仓库不存在或被设为私有。

### 8.4 性能与资源预算

- 8 个连接共享全局信号量；单块缓冲区不得按“连接数 × 每文件线程数”重复扩张。
- 不在事件循环中计算整个大文件摘要或执行同步 `fsync`，应交给文件工作线程，避免阻塞心跳和终端。
- 状态提交按 16 MiB 分块批量进行，不按每个网络数据块提交 SQLite。
- 终端进度按固定频率合并更新；错误事件立即显示，普通进度事件可以丢弃中间帧。
- 验收时测量 RSS、CPU、网络有效吞吐、磁盘写入和校验读取，防止把校验 I/O 算作网络瓶颈。

## 9. 测试与发布设计

测试分为四层：

1. 单元测试：glob 选择、路径安全、速度平滑、ETA、状态不变量、错误分类和 Git blob 摘要计算。
2. 状态恢复测试：使用临时目录和故障注入，覆盖每个状态迁移、任务配置不一致、schema 版本和进程锁。
3. 本地 HTTP 集成测试：测试服务器必须支持可控 Range、200 全量响应、206、416、429、5xx、断连、低速、错误 Content-Range、错误正文和跨域重定向。两个测试镜像用于验证换源，不依赖真实公共服务的稳定性。
4. 真机验收：当前 macOS 环境验证 exFAT 外接盘、系统代理、防睡眠和真实 gated 仓库；Windows/Linux 验证核心流程。真实公共镜像测试只作为来源兼容性证据，不替代确定性故障注入。

发布包必须包含锁定的依赖版本和可复现安装方式。具体依赖版本在实现时通过锁文件固定，本 Spec 不虚构版本号。至少覆盖 Python 3.11 与当前本机 Python 3.12 环境；若某个依赖放弃 Python 3.11 支持，应更新最低版本和验收矩阵，而不是在安装时静默解析到不兼容版本。

验收步骤、用例编号和通过标准见 [验收文档](03-acceptance.md)。
