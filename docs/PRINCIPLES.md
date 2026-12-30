# hf-downloader 原理说明（中文）

> 适用版本：`0.1.0`　|　默认语言：中文　|　[English](PRINCIPLES_EN.md)　|　[操作说明](OPERATION_GUIDE.md)　|　[上游技术规格](../02-technical-spec.md)

本文从代码实际实现出发，说明两套下载模式的工作机制、模块职责、任务状态机、HTTP Range 分块调度、来源与代理策略、校验与原子发布、凭据安全边界和可观察性设计。文中所有路径与参数均对应 `src/hf_downloader/` 的真实代码。

---

## 目录

1. [总体设计取舍](#1-总体设计取舍)
2. [模块职责与依赖关系](#2-模块职责与依赖关系)
3. [简易模式原理：封装官方 hf CLI](#3-简易模式原理封装官方-hf-cli)
4. [严格模式原理：主流程与时序](#4-严格模式原理主流程与时序)
5. [元数据、commit 固定与文件选择](#5-元数据commit-固定与文件选择)
6. [16 MiB 分块、HTTP 206 Range 与全局调度](#6-16-mib-分块http-206-range-与全局调度)
7. [来源健康、冷却、低速判定与故障转移](#7-来源健康冷却低速判定与故障转移)
8. [SQLite 持久化、任务锁与恢复](#8-sqlite-持久化任务锁与恢复)
9. [校验、重下与 no-replace 安全发布](#9-校验重下与-no-replace-安全发布)
10. [代理路由、认证信任边界与日志脱敏](#10-代理路由认证信任边界与日志脱敏)
11. [进度、ETA、防睡眠与平台适配](#11-进度eta防睡眠与平台适配)
12. [错误分类与退出码映射](#12-错误分类与退出码映射)
13. [说明书与代码一致性核查](#13-说明书与代码一致性核查)

---

## 1. 总体设计取舍

| 决策 | 实现 | 理由 |
|---|---|---|
| 单进程本地工具 | 不做常驻服务、不开放远程 API | 首版面向单本机用户，避免端口与守护进程复杂度 |
| 双模式并存 | 简易向导封装 `hf`；严格模式自研 HTTP 分块 | 新手要"零配置能下"，进阶用户要精确续传与状态管理 |
| 状态库位置 | `state.sqlite3` 放本机用户状态目录，不放目标盘 | 避免在 SMB / exFAT 上依赖 SQLite WAL 与锁行为 |
| 连接预算 | 全局 8 个连接（1–16），非每文件 8 个 | 大文件与小文件共享队列，避免资源被少数大文件垄断 |
| 分块大小 | 固定 16 MiB，不暴露 `--chunk-size` | 平衡请求开销、失败重下成本与状态记录数量 |
| 凭据边界 | 只向官方或显式信任源发送 token | 防止公共镜像与跨域重定向泄漏凭据 |

![双模式系统架构](images/01-system-overview.png)

---

## 2. 模块职责与依赖关系

依赖方向为 `cli.py → DownloadCoordinator → 各能力模块`；工作器与文件管理器不反向调用 CLI。

| 模块 | 单一职责 | 关键实现点 |
|---|---|---|
| `cli.py` | 参数解析、命令编排、退出码、进度上报、脱敏 | `build_parser`、`main`、`_run_task_command`、`_ProgressReporter`、`_SecretFilter`、`_redact` |
| `config.py` | 平台默认路径、`RuntimeConfig`、连接数解析、`sources.json` 校验 | `default_paths`、`parse_max_connections`、`load_sources` |
| `models.py` | 数据模型 | `RepoRef`、`Manifest`/`ManifestFile`、`SourceProfile`、`TaskSnapshot`、`FileSnapshot` |
| `errors.py` | 稳定错误码、错误分类与退出码映射 | `ExitCode`、`ErrorCategory`、`DownloaderError` |
| `metadata.py` | 仓库元数据、固定 commit、文件清单与 401/403 分类 | `MetadataService.resolve`、`_mapped_error`、`_configured_hub_client` |
| `selection.py` | include/exclude glob 与选择哈希 | `FileSelector`、`match_glob`、`selection_hash` |
| `preflight.py` | 文件系统能力探测、空间与安全余量计算、写入探针 | `run_preflight`、`calculate_space_requirement`、`detect_filesystem` |
| `paths.py` | 路径穿越防护、大小写/碰撞检测 | `validate_repo_path`、`safe_destination_path`、`check_destination_tree` |
| `sources.py` | 来源清单、URL 构造、健康/冷却/低速/切换 | `build_default_sources`、`token_for`、`build_resolve_url`、`SourceManager` |
| `proxy.py` | 显式/环境/系统代理、`NO_PROXY`、代理 URL 脱敏 | `ProxyResolver.resolve`、`redact_proxy_url` |
| `scheduler.py` | 分块领取、全局连接预算、失败重排队、来源选择 | `ChunkScheduler.run`、`_order_pending`、`_preferred_candidate` |
| `http_download.py` | HTTP 206 Range、重定向与响应校验、退避 | `HttpFetcher.fetch`、`_validate_content_range`、`RetryPolicy` |
| `coordinator.py` | 任务生命周期编排、分块拉取、校验与发布 | `DownloadCoordinator.run`、`_prepare_local_files`、`_verify_downloaded_files` |
| `files.py` | `.part` 随机偏移写入、fsync、no-replace 原子发布 | `_PartWriter`、`FileStore.finalize`、`rename_no_replace` |
| `verification.py` | 大小、SHA256、Git blob SHA1 校验 | `verify_file`、`verify_existing_file`、`verify_recovered_file` |
| `state.py` | SQLite schema、任务/文件/chunk 事务、任务锁 | `StateStore`、`TaskLock`、`make_identity_hash` |
| `progress.py` | 速度采样、ETA、校验进度 | `ProgressTracker`、`format_bytes`、`format_eta` |
| `output.py` | JSON / plain / human 事件渲染 | `EventWriter`、`render_task_list`、`render_paths` |
| `logging_setup.py` | 日志轮转、权限收紧与敏感信息脱敏 | `setup_logging`、`redact_sensitive_text`、`SensitiveDataFilter` |
| `power.py` | 跨平台防睡眠适配器 | `SleepGuard`（macOS `caffeinate` / Linux `systemd-inhibit` / Windows `SetThreadExecutionState`） |
| `simple_downloader.py` | 零基础向导：输入解析、清单、空间、官方 `hf` 封装与核对 | `parse_model_input`、`fetch_repo_plan`、`check_disk_space`、`run_wizard` |

---

## 3. 简易模式原理：封装官方 hf CLI

简易模式不重新实现下载协议，而是把官方 `hf` 作为可靠执行内核，自己在前后补齐"输入友好化、空间预估、镜像回退、token 隔离、中文进度与结果核对"：

1. **输入归一化**（`parse_model_input`）：网址解析出 `repo_id`、`revision`、`preferred_endpoint`；`hf download` 命令通过 `shlex.split` 解析位置参数与白名单选项；裸 `org/model` 直接构造 `ModelRequest`。拒绝 URL `userinfo`、命令中的 `--token`、`HF_TOKEN=` 前缀以及 `--cache-dir` / `--format` / `--json`。
2. **来源选择**（`candidate_endpoints` / `fetch_repo_plan`）：优先使用输入链接指定的 endpoint；否则尝试 `https://huggingface.co`，超时或不可用时回退 `https://hf-mirror.com`。清单 API 翻页时检查下一页是否仍属于当前来源，离开来源即停止以保护 token。
3. **空间估算**（`check_disk_space`）：对官方 resolve API 获取的文件大小求和，加上 10% 缓存/文件系统余量，扣除目标目录中已存在的正式文件，得到 `required_bytes`；同时检测 `/Volumes/<name>` 对应外接卷是否挂载。
4. **构建子进程环境**（`build_download_argv` / `build_download_env`）：调用 `hf download <repo> --repo-type ... --revision ... --local-dir ... --max-workers 8`。若 endpoint 非官方，设置 `HF_HUB_DISABLE_IMPLICIT_TOKEN=1` 并移除 `HF_TOKEN` / `HUGGING_FACE_HUB_TOKEN`；同时把 Xet 缓存定位在目标目录 `.cache/huggingface/xet`。
5. **监控与核对**（`run_download_with_monitor` / `measure_progress` / `verify_download`）：每 5 秒扫描正式文件、`.incomplete` 分片与 Xet 缓存估算进度与速度；`Ctrl+C` 对应退出码 `130` 并保留缓存；进程结束后核对文件数量与大小（不做 SHA256）。

---

## 4. 严格模式原理：主流程与时序

![严格模式下载时序](images/06-download-sequence.png)

`DownloadCoordinator.run()` 是单次任务执行的中心：

1. `cli.py` 解析参数，读取环境变量与 `sources.json`，解析 token 与代理，初始化脱敏日志与 `EventWriter`，获取 `TaskLock`。
2. `MetadataService.resolve()` 固定 `commit_sha` 并构建 `Manifest`；`StateStore.create_or_reuse_task()` 通过 `scope_key + commit_sha` 生成 `identity_hash` 复用或创建任务。
3. `Preflight` / `run_preflight()` 检查文件系统类型（FAT32 4 GiB 单文件上限等）、路径安全（`validate_repo_path`）、可用空间（安全余量 `min(1 GiB, max(64 MiB, 总字节 1%))`）和写入探针。
4. `SleepGuard.acquire()` 获取系统防睡眠断言；失败只警告不阻断下载。
5. 循环执行 `ChunkScheduler.run()` + `HttpFetcher.fetch()` + `FileStore.write_chunk()` + `StateStore.commit_chunk()`，直到全部文件完成或任务中止；进度由 `_ProgressReporter` 后台线程定期轮询。
6. 所有分块提交后进入 `verifying` 阶段：`_verify_downloaded_files()` 按路径顺序核对大小与摘要，通过后 `FileStore.finalize()` 原子发布，更新任务状态并释放锁与防睡眠断言。

任一路径（成功、失败、暂停、异常）都要通过 `finally` 释放 `TaskLock` 与防睡眠引用。

![任务状态机与退出码](images/08-state-machine.png)

---

## 5. 元数据、commit 固定与文件选择

- `huggingface_hub` 负责获取仓库信息与文件元数据（model 用 `list_repo_files` / `repo_info`，dataset 用对应数据集接口），每个 `ManifestFile` 记录相对路径、`expected_size`、`lfs.sha256`、`blob_id`、`lfs.size` 等。
- **commit 固定**：首次任务把 branch/tag 解析为具体 `commit_sha` 并写入状态库；后续 `resume` 复用该 commit，避免同一任务中途混用不同版本字节。显式传入不同 revision 会触发一致性检查而不是静默混用。
- **文件选择**：`FileSelector` 对仓库相对路径（统一 `/`）应用 glob：`*` 不跨 `/`，`**` 可跨目录；多个 `--include` 取并集，`--exclude` 优先；`selection_hash` 记录选择规则，保证恢复时选择一致。空选择直接以 `NO_FILES_SELECTED` / 退出码 2 结束，不创建任务或目录。
- **冲突检测**：不同来源对同一 commit 返回不同大小、文件集合或清单时，隔离冲突来源；所有来源冲突时进入一致性错误（退出 6）。

---

## 6. 16 MiB 分块、HTTP 206 Range 与全局调度

![16 MiB 分块与 Range 续传](images/07-chunk-range.png)

### 6.1 分块与 URL

- 每个文件按 `DEFAULT_CHUNK_SIZE = 16 MiB` 切分，末块按实际长度；不暴露 `--chunk-size`。
- 文件下载 URL 由 `build_resolve_url()` 构造：`{resolve_base}/{datasets/}?{repo_id}/resolve/{commit_sha}/{escaped_relative_path}`，路径与 revision 逐段 URL 转义。
- `HttpFetcher.fetch()` 发送 `Range: bytes=start-end`；收到 `206` 时由 `_validate_content_range()` 严格校验 `Content-Range` 的起点、终点和 total 是否等于 `expected_size`；`416` 或异常 `Content-Range` 直接报 `CONTENT_RANGE_INVALID`（退出 6）。

### 6.2 200 与未知大小降级

- `offset = 0` 时允许 `200` 全量顺序响应，并把该来源对该文件标记为 `range_unsupported`。
- **非零偏移收到 `200` 必须拒绝**，避免把从文件头开始的正文写到错误偏移造成损坏。
- 所有可用来源都不支持 Range 时，该文件退化为单连接顺序流；中断或重启后只能从文件头重下，界面明确提示"当前来源不支持断点续传"。未知大小文件同样使用单顺序流，不伪造 chunk 总数或百分比。

### 6.3 调度与背压

`ChunkScheduler` 在全局连接数低于 `max_connections` 时领取新分块，排序策略：

1. 优先重排队已进行但未提交的分块，减少重复传输；
2. 优先接近完成的文件，尽早产出完整可用文件；
3. 在文件之间轮换，避免单文件垄断连接；
4. 每工作器一次只处理一个分块，内存只保留当前读取缓冲区，不把整个大文件读入内存；
5. 输出队列有上限，可丢弃重复进度帧，但错误与完成事件不得丢弃；终端变慢不会反压网络读取至死锁。

---

## 7. 来源健康、冷却、低速判定与故障转移

健康度按 `HealthKey(source_id, proxy_route)` 统计，避免把代理故障误算到来源本身（`sources.py`）：

- 连接超时默认 10 秒；连续 30 秒无字节视为空闲超时。
- 连续 30 秒有效吞吐 < 2 MiB/s 且期间未完成任务，记为一次低速评估。
- 连续 2 次连接失败/5xx 或 2 次低速评估 → 冷却 60 秒；冷却结束允许一次小请求探测，成功后逐步恢复。
- 只有当备选来源近期成功、且平滑吞吐 ≥ 当前来源的 **1.5 倍**时，才把新分块优先改派给备选来源；切换只影响后续分块，不打断正在正常传输的请求。
- `429` 优先遵守 `Retry-After`，否则使用 1 秒起、上限 60 秒、带随机抖动的退避（`RetryPolicy`）。
- `--source` 指定显式来源时不自动切换、不加入自动排除；自动排除只针对失败 generation 中所有 chunk/file 的 `last_source_id`，避免旧 generation 污染新尝试。
- 连续 10 轮所有可用来源无成功连接且无新增已提交字节 → `failed_recoverable`（退出 5）；期间有有效字节推进则计数重置。

---

## 8. SQLite 持久化、任务锁与恢复

`state.py` 中的 `StateStore` 保存：`tasks`、`files`、`chunks`、`attempts`、`events`、`source_health` 等表，以及 schema 版本检查。所有关键状态变更通过 `transaction()` 批量提交（按 16 MiB 分块，不按每个网络数据块写库）。

- **身份与复用**：`make_scope_key()` + `commit_sha` → `make_identity_hash()`；同一仓库、同一 commit、同一目标目录复用同一任务。
- **原子提交**：`commit_chunk()` 在单个事务中同时更新 chunk 状态、文件 `bytes_committed` 与任务 `bytes_committed`，并写入事件；SQLite 忙/锁错误被分类处理。
- **任务锁**：`TaskLock` 使用 `locks/` 目录中的锁文件与心跳，防止同一任务被两个进程同时执行；异常退出后按锁过期规则处理。
- **恢复**：`reset_interrupted_work()` 把 `downloading` 状态的分块重置为 `pending`，已提交分块保持不变；`StateStore` 支持崩溃窗口注入测试（如 rename 前/后、fsync 前/后、commit 前/后）。
- **不保存凭据**：状态库不保存 token、Cookie、代理密码或完整认证请求头。

---

## 9. 校验、重下与 no-replace 安全发布

![校验与安全发布流程](images/09-verification-publish.png)

临时数据写入任务专属 `.hf-downloader/parts/<TASK_ID>/`，正式文件只在全部校验通过后出现：

1. `verify_file()` 检查实际字节数 == `expected_size`；
2. 优先用 LFS `sha256` 计算 SHA-256；非 LFS 文件用 `blob_id` 按 Git blob 格式（`blob <size>\0` + 正文）计算 SHA-1；无可用正文摘要时降级 `verification_level=size`，输出"仅大小校验"；
3. 校验阶段任务状态为 `verifying`，显示已读字节/总量与独立校验速度，不混入网络速度或 ETA；
4. `FileStore.finalize()` 调用 `rename_no_replace()`：Linux `renameat2(RENAME_NOREPLACE)`、macOS `renamex_np` / `link+unlink`、Windows 对应无覆盖移动；发布前再次确认正式路径无冲突，发布后 fsync 目录并更新状态；
5. 不支持安全原子发布的文件系统（如部分 SMB 场景）返回 `RENAME_UNSUPPORTED` 并保留 `.part`，**绝不以复制覆盖作为降级方案**；
6. 新下载文件摘要不符 → 清除该文件全部分块状态并同步重算 `bytes_committed`，最多自动重下 1 次，再次失败报 `CHECKSUM_MISMATCH`（退出 6）；
7. 既有正式文件不静默覆盖：大小或摘要冲突报 `FINAL_FILE_CONFLICT`，需用户人工移走/删除冲突文件；若进程在"正式文件已改名、SQLite 事务未提交"之间崩溃，恢复时按 verify 策略重新核对后补记完成，不重新下载。

`--verify` 三模式差异：`auto` 信任已完成任务验证记录、校验新完成文件；`full` 重新读取已有正式文件比对可用摘要；`size` 仅检查已知大小并明确降低保证级别。

---

## 10. 代理路由、认证信任边界与日志脱敏

![来源信任与代理安全边界](images/10-source-proxy-security.png)

### 10.1 代理

`ProxyResolver.resolve()` 优先级：显式 `--proxy`（`none` / `system` / URL）> 环境变量（`HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY`，大小写兼容）> `NO_PROXY` 命中直连 > 系统代理 > 直连。`redact_proxy_url()` 只保留协议、主机、端口，用户名与密码替换为 `***`。

### 10.2 认证与凭据边界

`token_for(source, token)` 决定某来源能否收到凭据：

| 来源 | `kind` / `auth_policy` | 是否发送 token |
|---|---|---|
| `official` | `official` / `official_only` | 是（仅该来源） |
| `hf-endpoint`（`HF_ENDPOINT` 自定义） | `custom` / 默认匿名 | 否（除非用户显式配置 trusted） |
| `public_mirror` | `public_mirror` | 否（固定匿名） |
| 自定义来源 | `explicit_trusted` | 仅用户显式配置后发送 |

`HttpFetcher` 使用 `_StatelessCookieJar` 不持久化 Cookie；跨源重定向时清空 `Authorization`；`_same_origin()` 判断同源，不能只凭重定向后的域名后缀判断信任。`MetadataService` 的 `allow_token` 同样由来源认证策略推导，调用 `huggingface_hub` 时显式传 `token=False` 以避免隐式凭据。

### 10.3 日志脱敏

- `logging_setup.py` 的 `redact_sensitive_text()` 用正则脱敏 `hf_...` 令牌、`Authorization`、`Cookie`、URL `userinfo`、带 `sig/signature/token/credential/secret/password` 等关键字的查询参数与控制字符。
- `cli.py` 的 `_SecretFilter` 把本次运行收集到的真实 secret 值（`--token`、`--token-env`、`HF_TOKEN`）替换为 `[REDACTED]`；错误消息、JSON 事件与 usage 文本统一经 `_redact()`。
- 日志按 10 MiB 轮转、保留 5 份，文件权限收紧；进度事件不入日志；默认无远程遥测。

---

## 11. 进度、ETA、防睡眠与平台适配

- `ProgressTracker` 维护 `bytes_total`、`bytes_committed`、30 秒滑动速度样本、`verification_bytes_read`。下载百分比 = `bytes_committed / bytes_total`；速度用 5 秒采样/30 秒窗口平滑；样本不足 10 秒时 ETA 显示 `--`，每秒最多更新一次；校验阶段单独显示校验上下文，completed 事件清除校验字段。
- `EventWriter` 支持 `auto/human/plain/json`；二进制单位 `1 KiB = 1024 B`；最终退出前强制刷新一次进度快照，避免停留在 `verifying`。
- `SleepGuard` 引用计数管理防睡眠断言：macOS 使用 `/usr/bin/caffeinate`（覆盖系统空闲与磁盘睡眠，不阻止显示器睡眠），Linux 优先 `systemd-inhibit`，Windows 使用 `SetThreadExecutionState`。失败只警告不中断；`--no-prevent-sleep` 关闭。

---

## 12. 错误分类与退出码映射

`DownloaderError` 携带稳定 `code`、`category`、`exit_code`、`hint`、`retryable`、`source_id`、`file_path`、`status_code`、`request_id`。映射关系：

| 类别 | 典型判定 | 自动动作 | 退出码 |
|---|---|---|---:|
| `USAGE` | 参数非法、空文件选择、任务锁冲突 | 不创建任务 | 2 |
| `AUTH` | 官方 401/403、未登录、许可未接受 | 不向公共镜像转发凭据，不盲目换源 | 3 |
| `FILESYSTEM` | 空间不足、ENOSPC/EROFS/EIO、路径逃逸、`RENAME_UNSUPPORTED` | 停止领取新分块，保留已完成状态 | 4 |
| `NETWORK` | DNS/连接重置/TLS 临时错误/429/5xx/代理不可达 | 退避、换源、保留分块状态 | 5 |
| `CONSISTENCY` | 416/异常 Content-Range、manifest 冲突、摘要错误 | 停止该文件，不覆盖正式文件 | 6 |
| `INTERNAL` | 未分类异常 | 记录脱敏日志 | 1 |
| 中断 | SIGINT | 保存已提交进度、释放断言 | 130 |

---

## 13. 说明书与代码一致性核查

本次通读说明书与源码，发现以下文档滞后/差异，编写操作与原理说明时已按**代码实际行为**校准：

1. `PROGRESS.md` 模块表列出 `auth.py`，但当前代码树并无该文件；认证与凭据隔离逻辑实际分布在 `sources.py`（`token_for`）、`metadata.py`（`_mapped_error` / `allow_token`）与 `cli.py`（`_resolve_token` / `_SecretFilter` / `_redact`）。
2. `pyproject.toml` 已注册 `hf-downloader` 与 `hf-downloader-simple` 两个 console script，且 `cli.py` 存在 `simple` 子命令；但 `README.md` 未在命令总览中列出 `simple` 子命令。
3. `README.md` 的安装示例引用 `dist/hf_downloader-0.1.0-py3-none-any.whl`，而 `dist/` 被 `.gitignore` 忽略；从 GitHub 克隆后需 `pip install -e '.[dev]'` 或先 `python -m build`。
4. `02-technical-spec.md` 描述"已验证的公共镜像"与"多个公共镜像自动切换"，但当前 `build_default_sources()` 只内置 `official` 与可选的 `hf-endpoint`，未内置经过 `SRC-001` 验证的公共镜像；简易模式则默认有 `hf-mirror.com` 回退。两者机制不同，已在原理说明中区分。
5. `SIMPLE_DOWNLOAD_GUIDE.md` 中"当前这台 Mac"等本地化表述及测试报告中的账号、内网 IP、SMB 共享与个人主目录路径，已在本轮统一脱敏为通用占位符。
