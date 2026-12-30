# 简易 Hugging Face 下载器测试报告

> **2026-12-23 修复复查说明**：D-01 至 D-10 已完成修复或增加明确限制；另补齐了清单分页、官方 include/exclude 语义、可写目录预检、下载日志与常见错误提示、非交互参数和双击启动脚本。当前简易下载器定向测试 62 个、全量测试 495 个均通过，并已用真实小模型验证整库和 `--include` 下载。大模型、真实断网/强杀、gated 账号、Windows/Linux 真机仍不能仅凭这些测试视为完成验收。以下内容保留为 2026-12-21 的基线报告。

- 报告日期：2026-12-21
- 测试角色：测试人员 / 交互设计师
- 被测对象：终端交互式简易下载器
- 代码基线：`74e85fc` + 当前未提交的简易下载器文件
- 测试方式：静态审查、自动化测试、故障注入、真实小模型端到端测试、终端用户旅程走查、交互启发式评估

---

## 1. 测试结论摘要

### 1.1 总体结论

**结论：有条件通过（Conditional Pass），适合继续在当前 macOS 环境中试用；暂不建议在未修复 P2 问题前向完全无经验用户大规模推广。**

主路径已经具备较好的新手可用性：

- `python3 download_model.py` 可直接启动；
- 中文“两步式”向导清楚，包含复制、粘贴、回车、默认路径、Finder 拖文件夹、中断续传等关键提示；
- 39 个定向测试和全量 472 个测试全部通过；
- Ruff 和 Python 编译检查通过；
- 约 26.88 MiB 的 `hf-internal-testing/tiny-random-bert` 在 SMB 工作盘默认路径和带空格的 APFS 路径中均真实下载成功，文件数量与大小核对通过；
- 下载命令使用参数数组执行，没有 `shell=True`，未发现直接命令注入；
- 镜像 endpoint 会移除本机 token，安全边界基本正确。

但探索性测试发现若干边界恢复和交互一致性问题，其中最影响小白用户的是：

1. 个别格式异常的链接会打出 Python traceback，而不是回到可重新输入的提示；
2. 获取模型清单失败后，向导不能在当前会话内重试，需要重新启动并重新填写两步；
3. 未知大小文件在空间检查中按 0 处理，提示语却写成“可能偏保守”，方向不准确；
4. 授权 endpoint 的 401/403 在某些 endpoint 顺序下不会继续尝试官方源；
5. 少量合法模型 ID、Finder 特殊字符路径、用户粘贴命令中的附加参数存在误解析或“静默忽略”。

本次没有发现 P0 级数据损坏、命令注入或 token 直接发送给镜像的问题。

### 1.2 发布建议

| 使用范围 | 建议 |
|---|---|
| 当前电脑、macOS、公开模型、用户按文档操作 | **可以继续试用** |
| 下载几十 GB 大模型到 SMB/exFAT 网络盘或外接盘 | 先完成一次真实大模型、中断续传和磁盘空间验证 |
| 给完全未用过终端的小白独立使用 | 建议先修复 D-01、D-04，并由真人做 3–5 人可用性测试 |
| 私有/gated 模型 | 先用小的 gated 模型验证 `hf auth login`、401/403 和回退路径 |
| 自动化/无人值守场景 | 当前不适合；程序是交互式向导，也不支持完整命令行参数 |

---

## 2. 被测对象与测试环境

### 2.1 被测文件

| 文件 | 作用 |
|---|---|
| [`download_model.py`](download_model.py) | 根目录启动脚本，将 `src/` 加入 `sys.path` 后调用 `main()` |
| [`src/hf_downloader/simple_downloader.py`](src/hf_downloader/simple_downloader.py) | 输入解析、路径处理、元数据获取、空间检查、官方 `hf` 封装、进度监控、文件核对和交互向导 |
| [`tests/unit/test_simple_downloader.py`](tests/unit/test_simple_downloader.py) | 简易下载器定向单元/向导测试 |
| [`SIMPLE_DOWNLOAD_GUIDE.md`](SIMPLE_DOWNLOAD_GUIDE.md) | 零基础使用说明 |
| [`pyproject.toml`](pyproject.toml) | 项目配置和 `hf-downloader-simple` 命令入口 |

### 2.2 测试环境

| 项目 | 实际值 |
|---|---|
| 日期时间 | 2026-12-21 09:56 CST |
| 操作系统 | macOS 27.3 |
| 架构 | arm64 |
| 系统 Python | Python 3.12.16 |
| 项目虚拟环境 | `.venv/bin/python`，Python 3.12.16 |
| 官方 HF CLI | `/Users/<username>/.local/bin/hf`，`hf 2.8.0` |
| 工作盘 | `//<user>@<nas-host>/<share>` 挂载于 `/Volumes/<volume>`，测试时约 462 GiB 可用 |
| 临时盘 | `/tmp` 对应 APFS 数据卷，约 134 GiB 可用 |
| 测试模型 | `hf-internal-testing/tiny-random-bert`，10 个文件，28,183,891 字节（26.88 MiB） |

---

## 3. 测试方法与覆盖范围

本次测试没有只验证 happy path，而是按以下层次执行：

1. **静态代码审查**：检查输入解析、路径、网络回退、token、磁盘空间、进程管理、进度统计、校验和向导异常分支。
2. **自动化回归**：
   - 简易下载器定向测试；
   - 项目全量测试，确认旧 CLI/下载器没有回归；
   - Ruff lint；
   - Python 编译检查。
3. **真实端到端测试**：
   - 通过 `python3 download_model.py` / `.venv/bin/python download_model.py` 启动；
   - 真实访问镜像获取小模型清单；
   - 调用本机官方 `hf 2.8.0` 下载；
   - 在 SMB 工作盘和带空格路径上验证。
4. **探索性与故障注入测试**：
   - 非法 URL、普通无法识别文本、EOF；
   - 模型 ID 与命令歧义；
   - Finder 反斜杠转义；
   - 未知文件大小；
   - endpoint 401 后是否回退；
   - 找不到 `hf`；
   - runner 返回负信号码；
   - 第二次 Ctrl+C 的清理路径；
   - 未挂载外接盘路径的空间检查。
5. **交互与文档走查**：
   - 按第一次打开终端的小白用户旅程评估；
   - 对照 `SIMPLE_DOWNLOAD_GUIDE.md` 检查命令、提示和实际行为是否一致。

> 说明：本次是专家测试和脚本化终端走查，不等同于招募真实新手完成的可用性测试。

---

## 4. 自动化测试与检查结果

### 4.1 结果汇总

| 检查项 | 命令 | 结果 | 证据 |
|---|---|---:|---|
| 简易下载器定向测试 | `PYTHONPATH=src .venv/bin/python -m pytest tests/unit/test_simple_downloader.py -q` | **39 passed in 0.36s** | 本轮重新执行 |
| 全量测试 | `PYTHONPATH=src .venv/bin/python -m pytest -q --junitxml=/tmp/hf-downloader-full-junit.xml` | **472 passed in 95.95s** | JUnit：`errors=0 failures=0 skipped=0 tests=472` |
| Lint | `.venv/bin/ruff check src tests download_model.py` | **All checks passed!** | 本轮重新执行 |
| 编译 | `.venv/bin/python -m py_compile download_model.py src/hf_downloader/simple_downloader.py` | **通过** | 无语法错误 |
| 覆盖率工具 | `.venv/bin/python -m coverage --version` | 未安装 | 因此本次不提供行覆盖率百分比 |

全量测试过程中，本地测试 HTTP server 曾输出 `Exception occurred during processing of request from ('127.0.0.1', ...)`，但 pytest 最终全部通过；该输出来自既有异常场景测试的服务端噪声，不是本次简易下载器进程崩溃。

### 4.2 已有自动化覆盖的能力

[test_simple_downloader.py](tests/unit/test_simple_downloader.py) 已覆盖：

- 链接、模型 ID、`hf download` 命令和环境变量前缀解析；
- 不明确/不安全输入拒绝；
- 默认 `models/<模型名>` 路径；
- 命令中 `--local-dir` 作为默认路径；
- `~`、引号、Finder 空格转义；
- 官方源失败后回退镜像；
- Authorization 只发送给官方 endpoint；
- 已存在文件和 10% 安全余量的空间计算；
- `HF_DOWNLOADER_HF_BIN` 和 `hf` 查找；
- 下载 argv、镜像环境变量和 token 移除；
- `.incomplete`、Xet 缓存、速度和 ETA 统计；
- 字节/时长格式化；
- 缺失文件和大小不一致校验；
- 向导 happy path；
- 磁盘空间不足时阻止下载。

### 4.3 自动化覆盖薄弱区域

以下分支缺少直接测试，部分由本次探索性测试补足：

- `run_download_with_monitor()` 的轮询、Ctrl+C、超时 kill、负返回码；
- `main()` 的顶层异常处理；
- 向导中的 EOF、非法输入后重试、`hf` 缺失、runner 非零、校验失败；
- `fetch_repo_plan()` 对 401/403 的处理；
- 未知大小文件的空间和校验语义；
- 未挂载盘/异常祖先目录；
- 长下载过程中的网络中断、子进程僵死和并发锁。

---

## 5. 真实端到端测试记录

### 5.1 SMB 工作盘默认路径

输入：

```text
hf-internal-testing/tiny-random-bert
（第二行直接回车）
```

实际结果：

- 退出码：`0`
- 来源：`https://hf-mirror.com`
- 文件数：10
- 模型总大小：26.88 MiB（28,183,891 字节）
- 目标盘可用空间：461.78 GiB
- 下载进度到达 `100.0%`
- 最终核对：`10/10 个文件齐全，文件大小符合清单`
- 保存位置：`/Volumes/<volume>/py/hugface_download/models/tiny-random-bert`

结论：**SMB 网络挂载工作盘上的小模型主路径通过。**

测试后通过删除工具清理该 SMB 目录时，Finder AppleEvent 两次超时：`-1712`。最后观察到 `models/tiny-random-bert/.cache/huggingface` 仍有缓存元数据残留；该目录已被 `.gitignore` 的 `/models/` 规则忽略。本地 APFS 临时测试目录已成功清理。

### 5.2 带空格和 Finder 转义路径

输入保存路径（模拟 Finder 拖入后的反斜杠转义）：

```text
/tmp/hf\ guide\ smoke 4433/model
```

程序解析并实际使用：

```text
/private/tmp/hf guide smoke 4433/model
```

实际结果：

- 退出码：`0`
- 下载进度到达 100%
- `10/10 个文件齐全，文件大小符合清单`
- 带空格目录创建、`hf --local-dir` 参数传递和文件写入均成功
- 测试目录事后已通过文件删除工具清理

结论：**常见空格路径和 Finder 空格转义通过。**

### 5.3 首次启动与无输入取消

命令：

```bash
printf '' | python3 download_model.py
```

结果：

- 正常打印“零基础向导”、两步说明、示例和 `Command+V` 提示；
- 读到 EOF 后输出“已取消。你可以重新运行 python3 download_model.py。”
- 退出码为 `130` 语义（管道场景由 shell 呈现）。

### 5.4 非法普通文本后恢复

输入：

```text
not-a-model
（随后 EOF）
```

结果：

- 程序没有崩溃；
- 输出“没有识别成功”和重新粘贴指引；
- 下一次读取遇到 EOF 后友好取消，退出码 130。

结论：**普通无法识别文本的会话内重试路径通过。**

---

## 6. 详细测试用例结果

| 用例 ID | 场景 | 操作/输入 | 预期 | 实际 | 结果 |
|---|---|---|---|---|---|
| TC-001 | 正常启动 | `python3 download_model.py` | 显示两步向导和输入提示 | 与预期一致 | 通过 |
| TC-002 | EOF 取消 | 空标准输入 | 友好取消，无 traceback | 输出取消提示 | 通过 |
| TC-003 | 普通非法文本恢复 | `not-a-model` 后 EOF | 显示错误并允许重新输入 | 正确提示后取消 | 通过 |
| TC-004 | 模型 ID 解析 | `org/model` | 识别为 model 仓库 | 单元测试通过 | 通过 |
| TC-005 | HF 链接解析 | `https://huggingface.co/org/model/tree/main?clone=true` | 提取 repo/revision | 单元测试通过 | 通过 |
| TC-006 | 镜像链接解析 | `https://hf-mirror.com/org/model/tree/main` | 保留镜像 endpoint | 单元测试和真实下载通过 | 通过 |
| TC-007 | 官方命令解析 | `hf download org/model` | 转成下载请求 | 单元测试通过 | 通过 |
| TC-008 | 默认路径 | 保存位置留空 | `程序目录/models/<模型名>` | SMB 真实下载验证通过 | 通过 |
| TC-009 | 自定义路径 | 输入绝对路径 | 使用该路径 | 真实下载验证通过 | 通过 |
| TC-010 | 空格路径 | Finder 转义空格 | 正确还原空格 | APFS 真实下载通过 | 通过 |
| TC-011 | 元数据回退 | 官方超时/失败 | 尝试镜像 | 测试和真实网络均观察到镜像 | 通过 |
| TC-012 | token 隔离 | 镜像 endpoint | 不发送 token，移除 HF_TOKEN | 单元测试和代码审查通过 | 通过 |
| TC-013 | 空间不足阻止 | 模拟可用空间小于需求 | 下载前返回 4，不调用 runner | 向导测试通过 | 通过 |
| TC-014 | 小模型下载 | tiny-random-bert | 下载并核对 10/10 | SMB/APFS 均通过 | 通过 |
| TC-015 | 下载进度 | 下载中每 5 秒 | 百分比、大小、文件数、速度、ETA | 真实输出符合设计 | 通过 |
| TC-016 | 完成后打开目录提示 | 下载成功 | 显示 `open '<path>'` | 路径经 `shlex.quote` 转义 | 通过 |
| TC-017 | 缺少 `hf` | 注入 finder 错误 | 显示安装和 `HF_DOWNLOADER_HF_BIN` 指引，返回 1 | 故障注入通过 | 通过 |
| TC-018 | 非法 URL | `http://[bad` | 友好错误并重新输入 | **抛出 ValueError traceback，退出 1** | 失败，见 D-01 |
| TC-019 | endpoint 401 回退 | 镜像先返回 401，官方可带 token | 应继续尝试官方或给出可操作授权说明 | 立即终止，未调用官方 | 失败/风险，见 D-02 |
| TC-020 | 未知大小文件 | 单个 `size_known=False` | 保守空间预估或明确无法判断 | `required=0, enough=True` | 风险，见 D-03 |
| TC-021 | 负信号退出码 | runner 返回 -15 | 识别为中断/暂停语义 | 打印“官方 hf 下载失败，退出码：-15” | 缺陷，见 D-05 |
| TC-022 | Finder `&` 转义 | `/Volumes/Disk/a\&b/model` | 还原为 `a&b` | 保留字面反斜杠 `a\&b` | 缺陷，见 D-06 |
| TC-023 | 模型名末段为 hf | `org/hf` | 按合法模型 ID 处理或明确歧义 | 误判为残缺 `hf download` 命令并拒绝 | 缺陷，见 D-07 |
| TC-024 | 粘贴环境变量前缀 | `HF_ENDPOINT=... hf download ...` | 应生效、拒绝或明确忽略 | 解析成功但 endpoint 未保存 | 一致性缺陷，见 D-08 |
| TC-025 | `--cache-dir` | 命令中指定缓存目录 | 应传递、映射或明确不支持 | 被解析但未进入 argv | 一致性缺陷，见 D-08 |
| TC-026 | 标准帮助参数 | `python3 download_model.py --help` | 通常应显示帮助 | 参数被忽略，直接进入向导 | 交互缺陷，见 D-09 |
| TC-027 | 未挂载外接盘路径 | `/Volumes/NotMounted/model` | 明确提示卷未连接 | 空间检查回退到 `/Volumes`/系统盘 | 风险，见 D-10 |

---

## 7. 缺陷与风险清单

### D-01：非法 URL 导致原生 traceback，而不是友好重试

- 严重度：**中（P2）**
- 类型：异常处理 / 新手可恢复性
- 位置：
  - [`_parse_web_url()`](src/hf_downloader/simple_downloader.py#L92-L96)
  - [`parse_model_input()`](src/hf_downloader/simple_downloader.py#L242-L243)
  - [`run_wizard()` 输入捕获](src/hf_downloader/simple_downloader.py#L826-L832)
  - [`main()` 顶层捕获](src/hf_downloader/simple_downloader.py#L936-L940)

**复现：**

```bash
printf 'http://[bad\n' | python3 download_model.py
```

**实际结果：**

```text
ValueError: Invalid IPv6 URL
```

进程退出码为 1，输出 Python traceback。

**影响：**

小白用户如果复制了被截断、含异常字符或格式错误的链接，会看到难以理解的 traceback，而且向导直接结束，需要重新启动。

**建议：**

在 `_parse_web_url()` 内捕获 `ValueError`，统一转换为 `SimpleDownloadError("链接格式不正确，请复制浏览器地址栏中的完整 https://... 链接")`；在向导第 1 步继续循环重试。补充非法 IPv6、空 host、非法端口等参数化测试。

---

### D-02：非官方 endpoint 返回 401/403 时不会继续尝试官方源

- 严重度：**中（P2）**
- 类型：网络回退 / 授权模型可靠性
- 位置：[`fetch_repo_plan()`](src/hf_downloader/simple_downloader.py#L348-L352)

**复现方式：**

使用假 opener 让优先 endpoint `https://hf-mirror.com` 返回 401，再观察是否调用 `https://huggingface.co`。

**实际结果：**

```text
SimpleDownloadError: 该模型需要授权或当前 token 无权限...
CALLS = ['https://hf-mirror.com']
```

**影响：**

如果用户粘贴镜像链接，而镜像对某个 gated/private 仓库返回 401/403，即使本机官方 `hf auth login` 已有 token，程序也不会尝试官方 endpoint。该分支由故障注入确认；真实镜像对 gated 仓库的具体响应概率尚未用真实授权模型验证。

**建议：**

- 对非官方 endpoint 的 401/403 记录 `last_error` 并继续尝试官方 endpoint；
- 仅当所有 endpoint 都返回授权错误时，再提示 `hf auth login`；
- 增加“镜像 401 → 官方带 token 成功”和“全部 401 → 授权提示”两个测试。

---

### D-03：未知大小文件按 0 参与空间检查，提示语却称“偏保守”

- 严重度：**中（P2）**
- 类型：磁盘空间 / 数据完整性
- 位置：
  - [文件大小解析](src/hf_downloader/simple_downloader.py#L370-L377)
  - [空间计算](src/hf_downloader/simple_downloader.py#L424-L439)
  - [向导警告](src/hf_downloader/simple_downloader.py#L867-L868)
  - [完成校验](src/hf_downloader/simple_downloader.py#L698-L701)

**复现：**

构造一个 `size_known=False` 的 `RemoteFile("weights.bin", 0, False)`，调用 `check_disk_space()`。

**实际结果：**

```text
total_bytes=0
required_bytes=0
enough=True
unknown_size_files=('weights.bin',)
```

但向导会显示：

```text
警告：1 个文件大小未知，空间检查可能偏保守。
```

**问题分析：**

把未知文件大小当 0 是**乐观估计**，不是保守估计。若未知文件实际很大，可能在下载中途遇到 ENOSPC。完成校验中，未知大小文件只要存在且是普通文件就计入 `ok_files`，不能证明内容完整。

正常 Hugging Face API 的 `expand=true` 通常会返回文件或 LFS size，因此触发概率可能不高；但异常响应、代理裁剪字段或未来 API 变化时仍有风险。

**建议：**

1. 对未知大小文件采用保守策略，例如按可配置的默认预估大小计入，或明确提示“有 N 个文件大小未知，无法保证磁盘空间充足”，并要求用户二次确认；
2. `VerificationReport` 增加 `size_unknown_ok` / `unverified_files`，完成时区分“大小校验通过”和“文件存在但无法校验大小”；
3. 将“偏保守”改为准确描述。

---

### D-04：获取清单失败后不能在当前向导内重试

- 严重度：**中（P2）**
- 类型：稳定性 / 交互恢复
- 位置：[`run_wizard()` 获取清单](src/hf_downloader/simple_downloader.py#L849-L851)，异常由 [`main()`](src/hf_downloader/simple_downloader.py#L936-L940) 顶层捕获。

**问题：**

模型和保存位置输入完成后，如果 `plan_provider()` 因网络、镜像、DNS、代理或 JSON 异常抛出 `SimpleDownloadError`，当前向导没有重试循环，而是直接退出。用户必须重新执行命令并重新粘贴模型、重新选择路径。

**影响：**

对大模型下载这类高任务成本场景，网络瞬时失败后的恢复体验不够好；小白可能以为程序“坏了”。

**建议：**

在第 2 步之后增加错误恢复面板：

```text
获取模型清单失败：<原因>
请选择：
  [R] 重试网络请求
  [M] 手动切换官方/镜像来源
  [B] 返回第 1 步
  [Q] 退出
```

至少提供 `R=重试` 和 `Q=退出`。

---

### D-05：负信号返回码被当成普通下载失败，与“Ctrl+C 可暂停”的语义不完全一致

- 严重度：**低（P3）**
- 类型：中断恢复 / 状态表达
- 位置：
  - [监控进程返回码](src/hf_downloader/simple_downloader.py#L775-L785)
  - [向导退出码处理](src/hf_downloader/simple_downloader.py#L907-L911)

**复现：**

注入 runner 返回 `-15`。

**实际结果：**

```text
官方 hf 下载失败，退出码：-15。请查看上方错误信息；修正后重新运行可续传。
run_wizard 返回：1
```

而用户主动 Ctrl+C 的设计语义是“暂停，可继续”，向导对 `130` 有专门处理，但没有归一化负数信号码。

**建议：**

将 `-2`、`-15`、`130`、`143` 等中断/终止码统一映射为“已暂停”和退出码 130；只有非中断非零退出码才显示“下载失败”。

---

### D-06：Finder 拖入路径中的部分特殊字符转义没有还原

- 严重度：**低（P3）**
- 类型：路径兼容性
- 位置：[`resolve_destination()`](src/hf_downloader/simple_downloader.py#L69-L77)

当前只还原：

```python
r"\\([ /()])"
```

**复现：**

```python
resolve_destination(r"/Volumes/Disk/a\&b/model", ...)
```

实际得到路径中仍包含字面反斜杠：

```text
/Volumes/Disk/a\&b/model
```

macOS Finder 拖入终端时，除空格外，`&`、`;`、`!`、`[`、`]`、`$`、反引号等 shell 特殊字符也可能被反斜杠转义。包含 `&` 的文件夹名在 macOS 上并不罕见。

**影响：**

程序可能创建/使用一个带字面 `\` 的错误目录，而不是用户在 Finder 中看到的目录。由于下载使用 argv 数组，不存在 shell 注入风险。

**建议：**

在去除外层引号后，对 macOS Finder 输入采用更通用的 `re.sub(r"\\(.)", r"\1", text)`，并补充 `&`、`;`、`[]`、`!`、中文和空格混合用例。若担心过度还原，可仅在 macOS 平台启用。

---

### D-07：合法模型 ID `org/hf`、`org/huggingface-cli` 会被误判为命令

- 严重度：**低（P3）**
- 类型：输入解析歧义
- 位置：[`_parse_command()` 命令扫描](src/hf_downloader/simple_downloader.py#L145-L155) 与 [裸 ID 回退](src/hf_downloader/simple_downloader.py#L245-L253)

**复现：**

```python
parse_model_input("org/hf")
```

**实际结果：**

```text
SimpleDownloadError: 目前只支持解析 hf download 下载命令。
```

**原因：**

命令扫描把任意 token 的 basename 等于 `hf` 都当成命令名，因此 `org/hf` 被误认为命令路径；随后发现下一个 token 不是 `download`，直接报错，没有回退到合法裸模型 ID。

**影响：**

Hugging Face 允许仓库末段使用 `hf` 或 `huggingface-cli`。虽然这类仓库名不常见，但解析器不应拒绝合法 ID。

**建议：**

仅当 token 位于环境变量赋值之后的第一个命令位置，或 token 等于 `hf` / 绝对路径 `/.../hf` 且后续存在 `download` 时，才按命令解析；对只有一个 `org/name` token 且没有 `download` 的输入优先按模型 ID 验证。

---

### D-08：粘贴命令中的部分参数被接受但未生效，且缺少明确提示

- 严重度：**低（P3）**
- 类型：输入契约 / 用户预期一致性
- 位置：
  - 环境变量前缀跳过：[`_parse_command()`](src/hf_downloader/simple_downloader.py#L141-L143)
  - `cache_dir` 保存：[`ModelRequest`](src/hf_downloader/simple_downloader.py#L48-L49)
  - argv 构造未使用 `cache_dir`：[`build_download_argv()`](src/hf_downloader/simple_downloader.py#L482-L507)
  - `--token` 静默丢弃：[参数解析](src/hf_downloader/simple_downloader.py#L194-L196)

**已验证现象：**

输入：

```text
HF_ENDPOINT=https://hf-mirror.com hf download org/model --cache-dir /tmp/cache
```

解析成功，但：

- `request.preferred_endpoint is None`，环境变量中的 endpoint 没有保存；
- 构造出的 argv 不包含 `--cache-dir`；
- `--token hf_...` 出于安全考虑不会进入 argv，这是正确方向，但当前没有提示用户“token 参数已忽略，请使用 hf auth login 或环境变量”。

**影响：**

用户复制带环境变量或缓存参数的完整命令时，可能以为所有参数都按原命令执行。当前向导仍会自动尝试官方和镜像，且现代 `hf` 会在 `--local-dir/.cache` 下管理下载缓存，因此核心下载通常可用，但契约不透明。

**建议：**

三选一并保持文档一致：

1. 真正支持常用参数：`HF_ENDPOINT`、`--revision`、`--include`、`--exclude`、`--max-workers`、`--cache-dir`；
2. 对不支持但可安全忽略的参数，在确认页显示“以下参数由向导统一管理，已忽略：...”；
3. 对会影响认证或路径的参数直接给出明确说明，避免静默。

---

### D-09：`--help` / `-h` 被忽略，程序直接进入交互向导

- 严重度：**低（P3）**
- 类型：命令行可发现性
- 位置：[`main()`](src/hf_downloader/simple_downloader.py#L934-L943) 没有解析 `sys.argv`。

**复现：**

```bash
python3 download_model.py --help
```

实际会显示向导并等待输入；EOF 后退出 130，而不是显示用法。

**建议：**

使用 `argparse` 增加轻量参数：

- `-h, --help`：显示使用说明摘要和文档路径；
- `--version`：版本；
- 可选 `--model`、`--destination`、`--yes` 以便高级用户/测试自动化；
- 无参数时保持当前交互式向导。

---

### D-10：目标卷未挂载时，空间检查可能检查到错误的祖先目录

- 严重度：**低（P3）**
- 类型：磁盘检查 / 外接盘场景
- 位置：[`nearest_existing_ancestor()`](src/hf_downloader/simple_downloader.py#L393-L399)、[`check_disk_space()`](src/hf_downloader/simple_downloader.py#L430-L431)

**复现：**

对不存在的 `/Volumes/DefinitelyNotMounted-HFTest/model` 调用空间检查。

**实际结果：**

```text
checked_path=/Volumes
available=134.49 GiB
required=61.04 GiB
enough=True
```

**影响：**

当外接硬盘/网络盘未挂载时，空间检查可能回退到 `/Volumes` 或系统盘，显示的可用空间不是目标盘。后续 `destination.mkdir(parents=True)` 通常会因 `/Volumes` 权限或挂载点问题失败，向导已有“检查外接硬盘是否连接”的提示，因此一般不会静默写满系统盘，但预检信息可能误导。

**建议：**

- 对 `/Volumes/<name>` 路径专门检测卷挂载点是否存在；
- 如果目标路径不存在且最接近的现有祖先是 `/Volumes`，提示“目标磁盘可能未挂载”，不要使用系统盘空间做通过判断；
- 对 SMB/exFAT 路径增加文件系统类型和可写性探测。

---

### OBS-01：官方 `hf` 的原始提示会直接插入向导输出，新手可能误以为是错误

- 严重度：**观察项 / 低**
- 位置：下载子进程 `stderr=None` 直接继承终端，见 [`run_download_with_monitor()`](src/hf_downloader/simple_downloader.py#L740-L746)。

真实冒烟时出现过官方 CLI 的 egress quota 提示，大意为近 30 天出口流量较大，达到账户配额后可能限速或阻断。该信息出现时下载仍成功，退出码为 0。

**交互问题：**

原始英文警告与中文向导、进度行交错，缺少上下文，新手可能把平台配额提示、镜像警告或 HTTP 重试日志误认为程序失败。

**建议：**

中长期可捕获子进程 stderr，按行加 `[hf]` 前缀并写入日志文件；对常见 401/403、429、网络重试给出中文解释。若完全捕获，需要保留 `hf auth login` 等交互式提示能力，不能简单 `PIPE` 后不读取导致阻塞。

---

### OBS-02：进度统计每 5 秒递归遍历缓存目录，大模型/网络盘上的 I/O 成本待验证

- 严重度：**观察项 / 中低风险**
- 位置：[`scan_incomplete_bytes()`](src/hf_downloader/simple_downloader.py#L554-L568)、[`scan_xet_cache_bytes()`](src/hf_downloader/simple_downloader.py#L571-L592)、[监控循环](src/hf_downloader/simple_downloader.py#L752-L765)

程序每 5 秒递归 `os.walk` 两个缓存目录并 `stat()` 文件。对几十 GB、大量分片或 SMB/exFAT/网络盘，频繁元数据扫描可能与下载写入竞争，造成进度刷新抖动或额外负载。

本次 26.88 MiB 小模型未观察到性能问题；55 GiB 模型和真实 Xet 缓存目录尚未做性能测量。

**建议：**

- 在大模型上记录扫描耗时；
- 必要时降低大目录扫描频率、缓存目录大小（按 mtime 失效）、或仅统计 `.incomplete` 与当前分片；
- 将扫描耗时加入调试日志，避免进度统计本身影响下载。

---

### OBS-03：完成前没有单独显示“正在核对文件”

- 严重度：**交互观察项 / 低**
- 位置：[`run_wizard()` 下载退出后直接调用 `verifier`](src/hf_downloader/simple_downloader.py#L906-L914)。

小模型核对很快，但大模型或 SMB/exFAT 上逐个 `stat()` 可能有可感知等待。当前最后一行进度可能显示 100%，随后短暂无输出，然后突然显示完成。

**建议：**

在 `verifier()` 前输出：

```text
下载进程已结束，正在核对文件数量和大小；网络盘上可能需要几十秒，请稍候...
```

---

## 8. 可靠性与稳定性专项评估

### 8.1 已验证可靠的部分

1. **主下载链路委托官方 `hf`**：避免在 exFAT/SMB 上自行实现原子 rename、硬链接和分片合并带来的兼容性问题。
2. **命令执行安全**：`subprocess.Popen(argv, ...)` 使用参数数组，没有 `shell=True`；路径、模型 ID、include/exclude 均作为 argv 传递。
3. **镜像 token 隔离**：非官方 endpoint 设置 `HF_HUB_DISABLE_IMPLICIT_TOKEN=1`，并移除 `HF_TOKEN`、`HUGGING_FACE_HUB_TOKEN`。
4. **路径穿越防护**：[`safe_relative_path()`](src/hf_downloader/simple_downloader.py#L386-L390) 拒绝绝对路径和 `..` 段，进度统计与校验不会按恶意清单路径写出目标目录。
5. **空间预检**：常规已知大小文件会统计已有文件、剩余字节和 10% 安全余量；空间不足时在下载前阻断。
6. **缓存进度不重复累计**：`.incomplete` 与 Xet 缓存可能表示同一批数据不同阶段，代码取 `max(raw_incomplete, raw_xet)` 后按剩余总量截断。
7. **中断缓存保留**：Ctrl+C 路径调用 `terminate()` 并保留 `.cache`，文档和提示均说明重新运行相同模型/目录可续传。
8. **回归稳定性**：全量 472 个测试通过，说明当前未破坏既有 CLI 和核心下载器。

### 8.2 仍需重点验证的可靠性场景

1. **55 GiB 级大模型完整下载**：`meta-models/Muse-Glimmer-1.5-30B` 此前只验证过镜像清单：24 个文件、59,581,842,047 字节（约 55.49 GiB），新简易程序尚未完整下载。
2. **真实中断与续传**：本次没有对真实 `hf` 大进程发送 Ctrl+C；负返回码和第二次 Ctrl+C 仅通过代码/假进程分析。
3. **网络中断、镜像限流、429/5xx 后恢复**：元数据有回退，但下载阶段主要依赖官方 `hf` 自身重试。
4. **SMB/exFAT 长任务**：小文件通过不代表大分片、Xet、锁文件、AppleDouble `._*`、磁盘休眠和网络重连均稳定。
5. **并发运行两个相同向导**：未测试两个进程写同一模型目录时 `hf` 锁和缓存行为。
6. **磁盘写满 ENOSPC**：空间检查是预估，不等于文件系统实际分配、块大小和临时峰值；需要在可控小盘或 quota 环境验证。
7. **gated/private 模型授权**：尚未用真实 gated 模型完成 `hf auth login` 端到端验证。

---

## 9. 交互设计评估

### 9.1 评分（5 分制）

| 维度 | 评分 | 评价 |
|---|---:|---|
| 首次启动与可学习性 | 4.5 | 中文标题、两步总览、示例和 `Command+V` 对新手友好；`cd` 到项目目录仍需照抄文档。 |
| 输入引导 | 4.5 | 链接、模型 ID、官方命令三种方式均给出示例；错误普通文本可重试。 |
| 路径引导 | 4.5 | 默认路径、粘贴路径、Finder 拖入、路径即模型文件夹等说明清楚；特殊字符转义仍有边角问题。 |
| 状态反馈 | 4.0 | 下载前检查和每 5 秒进度清晰；核对阶段、原始 hf 警告、ETA 归零仍可优化。 |
| 错误恢复 | 3.5 | 普通输入错误可重输，Ctrl+C 可续传；非法 URL、清单失败、负信号和缺 `hf` 的恢复体验不一致。 |
| 容错与边界输入 | 3.5 | 常见空格/引号/链接通过；`&`、`org/hf`、异常 URL、未知大小等边界存在缺陷。 |
| 安全与信任 | 4.0 | 无 shell 注入、镜像移除 token、完成后明确只做大小核对；URL userinfo 和静默忽略参数需修正。 |
| 可支持性/日志 | 3.0 | 终端输出对用户足够，但没有持久日志或诊断包，失败后不便复制完整证据。 |
| 网络盘/长任务信心 | 3.5 | 小模型 SMB 通过；大模型、中断、休眠、断网和 ENOSPC 尚未完成验证。 |
| **综合** | **3.9 / 5** | **主路径达到新手可用水平，边界恢复和大任务验证仍需补强。** |

### 9.2 优秀交互点

1. 第一屏直接说明“只需要两步”，降低终端恐惧感。
2. 第一步提供可复制的真实示例，而不是只讲抽象格式。
3. 明确告诉用户 `Command+V`、回车、拖文件夹等 macOS 操作。
4. 第二步直接展示计算后的默认绝对路径，用户不需要理解目录结构。
5. 下载前展示来源、文件数、总大小、已有数据、预计下载、安全余量和目标盘可用空间，形成明确确认感。
6. 下载中提示不要关闭窗口、接电源、避免合屏，符合长任务预期。
7. 完成后提供 `open '<path>'`，能把终端结果连接到 Finder。
8. 明确说明完成校验不等于 SHA256，避免过度承诺。

### 9.3 主要交互改进建议

#### 高优先级

1. **所有输入/网络错误都应回到可恢复菜单**，不要让小白看到 traceback 或直接退出。
2. **清单获取失败提供“重试/切换来源/退出”**，避免重新走两步。
3. **把“为什么不能下载”和“下一步做什么”写成固定错误面板**，例如磁盘不足、卷未连接、未授权、找不到 `hf`。
4. **首次下载大模型前增加任务确认页**：显示模型大小、目标盘、来源、预计时间不确定性、电源/休眠建议，要求输入 `Y` 或回车开始。当前空间检查后直接开始，缺少明确“确认开始”动作。

#### 中优先级

5. 下载结束后显示“正在核对文件”。
6. 将官方 `hf` 的原始 stderr 加前缀或写入日志，常见错误配中文解释。
7. 进度行在 100% 但核对未完成时显示“收尾/核对中”，避免 ETA“计算中”造成疑惑。
8. 对 `--token`、`--cache-dir`、`HF_ENDPOINT` 等被忽略参数给出“已支持/已统一管理/不支持”的反馈。
9. 增加 `--help` 和非交互参数，方便高级用户和自动化测试。
10. 生成一份本地诊断日志，记录程序版本、endpoint、解析后的安全参数、阶段耗时、hf 退出码和校验结果；日志必须脱敏 token、URL userinfo 和 Authorization。

#### 低优先级

11. 在窄终端（80 列）检查长 URL 折行，确保复制示例不被终端视觉换行影响。
12. 完成页可增加“在 Finder 中显示”的自动询问，但不要未经用户同意自动打开 Finder。
13. 对 macOS 休眠、外接盘拔出、网络切换给出更具体的长任务检查清单。

---

## 10. 与使用说明文档的一致性检查

[`SIMPLE_DOWNLOAD_GUIDE.md`](SIMPLE_DOWNLOAD_GUIDE.md) 中的以下内容与当前程序和测试结果一致：

- `python3 download_model.py` 启动方式；
- 第一步支持链接、模型 ID、`hf download` 命令；
- 默认路径为 `程序目录/models/模型名`；
- 空格路径和 Finder 拖入；
- 自动官方源/镜像回退；
- 空间检查和 10% 安全余量；
- 每 5 秒进度、Ctrl+C 中断和相同路径续传；
- 完成后文件数量与大小核对，不等同 SHA256；
- `hf auth login` 处理授权模型；
- 镜像不发送本机 token。

需要在后续修复后同步更新或补充：

1. 文档可增加“如果出现 traceback，请复制完整终端输出并反馈”的兜底说明；
2. D-04 实现重试后，应更新“失败后重新运行”的恢复说明；
3. D-08 明确哪些 `hf download` 参数会被向导接管或忽略；
4. 增加“测试过的环境/未测试的大模型场景”章节，避免让用户误以为 55 GiB 模型已由新向导完整验证；
5. 可在文档顶部标注最近测试日期和测试结论。

---

## 11. 后续建议测试计划

### 11.1 修复后回归套件

建议为 D-01 至 D-10 增加以下最小自动化用例：

- 非法 IPv6/非法端口/空 host URL 不抛出 `ValueError`；
- 镜像 401 后官方带 token 成功；
- 所有 endpoint 401 时给出授权提示；
- 未知大小文件的保守策略和“存在但未校验”报告；
- 清单获取失败后向导内重试成功；
- runner 返回 `-15`/`143` 时归一为暂停退出码；
- 第二次 Ctrl+C 后 fake process 仍执行 `kill()`；
- Finder `a\&b`、`a\;b`、`a\[b\]` 路径还原；
- `org/hf`、`org/huggingface-cli` 按合法 ID 解析；
- `HF_ENDPOINT`/`--cache-dir`/`--token` 的支持或明确忽略；
- `--help` 退出 0 且输出用法；
- `/Volumes/NotMounted` 路径提示卷可能未挂载。

### 11.2 大模型与长任务专项

选择一个中等规模（例如 1–5 GiB）和目标真实大模型（约 55 GiB）分别执行：

1. APFS 内置盘完整下载；
2. `/Volumes/<volume>` SMB 完整下载；
3. `/Volumes/Expansion` exFAT 完整下载；
4. 下载到 30% 左右按 Ctrl+C，验证退出码、缓存保留、重启续传和最终校验；
5. 下载中断网 30 秒后恢复；
6. 模拟磁盘配额/小容量盘 ENOSPC；
7. 让 Mac 进入短时睡眠后恢复；
8. 记录进度扫描耗时、CPU、内存、网络和磁盘占用；
9. 对比官方 `hf` 原生命令与封装向导的总耗时。

### 11.3 真人可用性测试

建议招募 3–5 名未使用过终端下载模型的用户，观察：

- 是否能独立打开终端并 `cd` 到目录；
- 是否理解粘贴后必须按回车；
- 是否能区分“模型文件夹”和“上级总目录”；
- 看到英文 hf 警告、ETA 波动时是否会中止；
- Ctrl+C 后是否能按提示恢复；
- 完成后是否能找到文件。

记录任务完成率、求助次数、卡点和主观信心评分。

---

## 12. 测试产物与清理

- JUnit 结果：`/tmp/hf-downloader-full-junit.xml`
- SMB 冒烟日志：`/tmp/hf-report-smb-smoke.log`
- 带空格路径冒烟日志：`/tmp/hf-report-space-smoke.log`
- 非法 URL 探针输出：`/tmp/hf-badurl.out`
- 本地 `/tmp/hf guide smoke 4433` 测试目录已清理。
- SMB 测试目录 `/Volumes/<volume>/py/hugface_download/models/tiny-random-bert` 的 `.cache` 残留因 Finder 删除 AppleEvent 超时（`-1712`）未由自动化工具完全清理；该路径被 `.gitignore` 忽略，不影响 git 状态。

---

## 13. 最终评级

| 类别 | 评级 | 说明 |
|---|---|---|
| 功能完整性 | ★★★★☆ | 主流程完整，常用输入和路径覆盖较好；少量参数/边角解析不一致。 |
| 自动化质量 | ★★★★☆ | 定向测试有效，全量 472 通过；进程、EOF、重试和异常分支仍需补测。 |
| 可靠性 | ★★★★☆ | 小模型真实下载和 SMB 主路径通过；大模型、断网、中断、ENOSPC 未完成验证。 |
| 稳定性 | ★★★★☆ | 未观察到主路径崩溃；异常 URL 和网络清单失败会导致顶层退出。 |
| 新手交互 | ★★★★☆ | 引导明显优于原始 CLI；错误恢复、日志和确认环节仍可加强。 |
| 安全性 | ★★★★☆ | 无 shell 注入，镜像隔离 token；URL userinfo 和日志脱敏需处理。 |
| 可发布信心 | ★★★★☆ | 当前环境可试用；面向小白大规模推广前建议修复 P2 并完成大模型专项。 |

**总评：主路径质量良好，测试结果支持“继续试用 + 修复边界问题 + 补做大模型/中断专项”，而不是无需改进即可作为完全零基础产品交付。**
