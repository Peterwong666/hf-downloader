# hf-downloader 详细操作说明（中文）

> 适用版本：`0.1.0`　|　默认语言：中文　|　[English](OPERATION_GUIDE_EN.md)　|　[原理说明](PRINCIPLES.md)　|　[返回项目首页](../README.md)

本说明面向两类用户：只想把模型下载下来的**新手**（简易向导），以及需要断点续传、并发控制、来源/代理管理与任务状态持久化的**进阶用户**（严格模式命令行）。所有图片均来自本项目的真实终端交互输出与代码结构示意图；示例中的模型与路径为脱敏后的演示数据，不含任何个人账号或内网信息。

---

## 目录

1. [先选哪种模式](#1-先选哪种模式)
2. [环境准备与安装](#2-环境准备与安装)
3. [简易向导：图文详细步骤（新手推荐）](#3-简易向导图文详细步骤新手推荐)
4. [简易向导：命令行可选参数](#4-简易向导命令行可选参数)
5. [严格模式：命令与详细步骤](#5-严格模式命令与详细步骤)
6. [登录、授权与 Token 安全](#6-登录授权与-token-安全)
7. [代理与网络来源](#7-代理与网络来源)
8. [中断、续传与常见问题处理](#8-中断续传与常见问题处理)
9. [输出格式、状态目录与退出码](#9-输出格式状态目录与退出码)
10. [验证与构建](#10-验证与构建)

---

## 1. 先选哪种模式

![系统双模式架构](images/01-system-overview.png)

| 对比项 | 简易向导（Simple） | 严格模式（CLI） |
|---|---|---|
| 入口 | `download_model.command` / `download_model.bat` / `python3 download_model.py` / `hf-downloader simple` | `hf-downloader download` / `resume` / `list` / `paths` |
| 核心实现 | `src/hf_downloader/simple_downloader.py` | `cli.py` + `coordinator.py` + `scheduler.py` + `http_download.py` + `state.py` 等 |
| 实际下载执行者 | 官方 `hf` CLI 子进程 | 自研 HTTP 206 Range 分块工作器 |
| 断点续传 | 依赖官方 `hf` 的 `.cache/huggingface` 缓存 | SQLite 记录每个 16 MiB chunk，跨来源、跨进程恢复 |
| 并发控制 | `hf download --max-workers`（默认 8） | 全局 1–16 连接共享预算（默认 8） |
| 下载后校验 | 文件数量 + 文件大小 | 大小 + SHA256 / Git blob SHA1（可选 `auto/full/size`） |
| 状态库 | 无 | `state.sqlite3`（保存在本机用户状态目录） |
| 适用场景 | 零基础、单次拉取公开模型 | 大模型、弱网、需要精确进度/任务管理/来源切换 |

---

## 2. 环境准备与安装

### 2.1 环境要求

- Python **3.11 或更高版本**（已在 3.11 / 3.12 / 3.13 测试）。
- 核心依赖：`huggingface-hub>=0.30`、`httpx>=0.27,<1`。
- 简易模式还需要官方命令 `hf`；若本机没有，向导会自动安装到项目内 `.hf-cli/` 独立环境，不影响系统 Python。

### 2.2 从 GitHub 克隆后安装（推荐）

```bash
git clone https://github.com/Peterwong666/hf-downloader.git
cd hf-downloader
python3.11 -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
python -m pip install -e '.[dev]'
hf-downloader --version
hf-downloader --help
```

> 注意：仓库中默认不包含 `dist/` 下的 wheel/sdist 构建产物（已在 `.gitignore` 中忽略）。若需要wheel 安装，先执行 `python -m build` 生成，再 `python -m pip install dist/hf_downloader-0.1.0-py3-none-any.whl`。

安装后可用两个命令入口：

- `hf-downloader`：严格模式 CLI，其 `simple` 子命令可启动中文向导。
- `hf-downloader-simple`：直接进入中文简易向导。

### 2.3 不安装、直接运行简易向导

在项目根目录：

```bash
# macOS / Linux
python3 download_model.py

# Windows
py -3 download_model.py
```

也可以**双击启动**：macOS 双击 `download_model.command`，Windows 双击 `download_model.bat`。若 macOS 提示权限不足或 Finder 拒绝打开，不必使用 `sudo`，直接在终端运行 `python3 download_model.py`，或先执行 `chmod u+x download_model.command` 再双击。

---

## 3. 简易向导：图文详细步骤（新手推荐）

![新手 5 步流程](images/02-quickstart-flow.png)

### 第 1 步：复制模型链接、ID 或官方命令

打开 Hugging Face 模型页面，复制浏览器地址栏的完整链接；也可以直接写 `org/model`，或粘贴官方 `hf download ...` 命令。程序支持以下三种输入形式：

```text
https://huggingface.co/org/demo-model/tree/main
org/demo-model
hf download org/demo-model --revision main
```

启动程序后粘贴并回车：

![步骤 1：粘贴模型链接](images/03-wizard-step1.png)

解析规则（代码位置：`simple_downloader.py` 的 `parse_model_input` / `_parse_web_url` / `_parse_command`）：

- 网址：保留 `https://` 源地址（镜像链接也会保留其 endpoint）；拒绝带用户名密码的 URL（`userinfo`）。
- `hf download` 命令：会采用 `--revision`、`--local-dir`、`--max-workers`、`--include`、`--exclude`、`--force-download`。
- 出于安全与统计一致性，`--token`、`--cache-dir`、`--format`、`--json` 会被明确拒绝并给出替代提示；命令前缀的 `HF_TOKEN=...` 也会被拒绝。
- 输入格式错误时显示中文提示并允许重新粘贴，不会抛出 Python traceback。

成功后显示：`已识别：org/demo-model（模型）`。

### 第 2 步：选择保存位置（输入的是"上级文件夹"）

![步骤 2：选择保存位置与下载前检查](images/04-wizard-step2.png)

三种选择：

| 方式 | 操作 | 结果 |
|---|---|---|
| A. 默认目录 | 直接按回车 | `<项目目录>/models/<模型名>` |
| B. 输入上级文件夹 | 粘贴如 `/Users/<username>/model` 或 `/Volumes/Expansion/model` | 自动创建 `<上级文件夹>/<模型名>` |
| C. 从 Finder 拖入 | 把上级文件夹图标拖进终端再回车 | 自动处理空格、引号与 Finder 转义字符 |

智能兼容：如果拖入的文件夹本身已经叫模型名（例如下载 `demo-model` 时拖入已有的 `.../model/demo-model`），程序直接使用它，不会生成 `demo-model/demo-model`。

路径安全：程序会检测 `/Volumes/<name>` 指向的外接卷是否真的已挂载，避免把未挂载路径误建到系统盘；同时拒绝路径穿越。

### 第 3 步：确认"下载前检查"

程序联网获取文件清单并计算空间，输出：

- 仓库、版本（revision）、实际使用的下载来源（endpoint）；
- 选中文件数与模型总大小；
- 已有正式文件量、预计还需下载量；
- 建议预留空间（含 10% 缓存/文件系统安全余量）与磁盘可用空间。

确认逻辑：

- 空间不足 → 在下载前停止。按回车更换位置，输入 `r` 重新检查，输入 `q` 退出。
- 清单存在大小未知文件 → 明确列出（最多 5 条）且不计入空间估算；只有输入 `y` 才继续，直接回车返回重新选择位置。
- 目标目录不可写 / 外接盘未挂载 → 提示具体原因并可更换位置。

### 第 4 步：确认开始下载并观察进度

按回车开始下载；输入 `q` 取消（尚未开始下载）。下载期间：

- 每 **5 秒**输出一次聚合进度，例如：
  ```text
  进度 42.0% | 1.81 GiB/4.01 GiB | 文件 2/4 | 速度 31.20 MiB/s | 预计剩余 18分30秒 | 已用 12分05秒
  ```
- 字段含义：`进度` 综合正式文件、未完成分片与 `.cache/huggingface` 估算；`文件` 为已达预期大小的文件数 / 清单总数；`速度` 为最近区间平均速度；`预计剩余` 是按当前速度的条件性估算，仅供参考；`已用` 为本次进程运行时长。
- 官方 `hf` 的 stderr 直接继承终端，可能看到英文警告；先不要操作，等下载命令结束后程序会给出中文结果。
- 建议：保持终端窗口打开、笔记本接电源、不要合盖、不要拔出外接盘、不要手动删除 `.cache` 隐藏目录。

### 第 5 步：下载完成与核对

![步骤 3：进度刷新与完成核对](images/05-wizard-progress-done.png)

完成后显示：

- `文件检查：4/4 个文件均已找到`，并核对每个文件大小是否与清单一致；
- 保存位置，以及打开文件夹的命令（macOS 为 `open '<路径>'`，Windows 为 `explorer`，Linux 为 `xdg-open`）；
- 输入 `o` 回车可直接打开文件夹，直接回车结束程序。

> **重要边界**：简易模式只核对**文件存在性与文件大小**，不等同于 SHA256 密码学完整性校验。需要内容级校验请使用严格模式 `--verify full`。

---

## 4. 简易向导：命令行可选参数

```bash
python3 download_model.py --help
python3 download_model.py --model org/demo-model --dest /path/to/parent --yes
```

| 参数 | 说明 |
|---|---|
| `--model` | 预设模型链接、ID 或官方下载命令，跳过第 1 步输入 |
| `--dest` | 预设保存位置；仍按"上级文件夹"规则自动追加模型同名目录 |
| `--yes` | 跳过开始下载确认；磁盘不足、未知大小等风险仍会阻止下载 |
| `--allow-unknown-size` | 清单缺少大小时仍允许下载 |
| `--debug` | 发生未预期异常时显示完整调试信息 |

若提示"没有找到官方 hf 下载工具"：

```bash
hf version
python3 -m pip install -U "huggingface_hub[cli]"      # 或 pipx install "huggingface_hub[cli]"
export HF_DOWNLOADER_HF_BIN="$HOME/.local/bin/hf"     # 已安装但找不到时显式指定路径
```

---

## 5. 严格模式：命令与详细步骤

### 5.1 标准流程

```bash
# 1) 下载模型（并输出逐行 JSON 事件，便于日志采集）
hf-downloader download org/model --dest ./models --format json

# 2) 下载数据集
hf-downloader download org/dataset --repo-type dataset --dest ./datasets

# 3) 指定版本：分支、标签或完整 commit SHA
hf-downloader download org/model --revision main --dest ./models

# 4) 只选部分文件（include 取并集，exclude 优先）
hf-downloader download org/model --dest ./models \
  --include '*.json' --include '*.safetensors' --exclude '*.fp16.*'

# 5) 查看任务并恢复
hf-downloader list --state active
hf-downloader resume TASK_ID
```

`--include` / `--exclude` 使用仓库相对路径和 `/`：`*` 匹配单层目录内字符，`**` 可跨目录。若筛选后为 0 个文件，命令以退出码 `2`（`NO_FILES_SELECTED`）结束，不创建任务或目标目录。

### 5.2 并发、校验与来源

```bash
# 全局 1–16 连接（默认 8，所有文件共享）
hf-downloader download org/model --dest ./models --max-connections 16

# 校验模式：auto（默认） / full（重读已有正式文件） / size（仅大小）
hf-downloader download org/model --dest ./models --verify full

# 指定来源（显式来源不会因一次失败自动切换）
hf-downloader download org/model --dest ./models --source official
```

`resume` 可覆盖本次运行的连接数、来源、代理、输出格式和防睡眠设置，但沿用任务中保存的仓库、revision、文件选择与校验模式：

```bash
hf-downloader resume TASK_ID --max-connections 4 --source auto --format plain
```

### 5.3 查看状态路径

```bash
hf-downloader paths
hf-downloader paths --format json
```

仅显示路径，不会创建状态目录或数据库。默认位置：

| 平台 | 状态目录 |
|---|---|
| macOS | `~/Library/Application Support/hf-downloader` |
| Linux | `${XDG_STATE_HOME:-~/.local/state}/hf-downloader` |
| Windows | `%LOCALAPPDATA%\hf-downloader` |

目录内容：`state.sqlite3`（任务、文件、chunk、尝试和来源健康）、`locks/`（任务锁）、`sources.json`（可选自定义来源）、`logs/downloader.log`（JSON 轮转日志，单文件 10 MiB、保留 5 份）。下载目标目录中的 `.hf-downloader/parts/<TASK_ID>/` 保存临时 `.part` 分块。

---

## 6. 登录、授权与 Token 安全

### 6.1 公开模型与 gated 模型

公开模型通常不需要登录。gated / 私有模型涉及**三次独立检查**：登录成功、令牌有效、仓库许可已接受。网页端许可必须由用户本人完成，程序无法代替。

```bash
hf auth whoami
hf auth login
```

### 6.2 向严格模式提供 Token

```bash
export HF_TOKEN='hf_xxx'                       # 推荐：环境变量
hf-downloader download private/model --dest ./models

hf-downloader download org/model --dest ./models --token-env MY_HF_TOKEN   # 指定变量名
```

`--token TOKEN` 可用但可能进入 shell 历史或进程列表，建议优先使用 `--token-env` 或环境变量。也支持 `HUGGING_FACE_HUB_TOKEN` 与 `huggingface_hub` 已保存的登录凭据。

### 6.3 凭据隔离规则（务必了解）

![来源信任、代理与脱敏边界](images/10-source-proxy-security.png)

- 官方源 `official` 可接收 token；`HF_ENDPOINT` 触发的 `hf-endpoint` 默认匿名；`public_mirror` 固定匿名；只有用户显式配置 `auth_policy=explicit_trusted` 的自定义来源才接收凭据。
- 跨源重定向会剥离 `Authorization`，不持久化 Cookie；公共镜像与跨域重定向请求不含 `Authorization` / `Cookie` / `HF_TOKEN`。
- 简易向导切换到 `hf-mirror.com` 等非官方镜像时，设置 `HF_HUB_DISABLE_IMPLICIT_TOKEN=1` 并移除 `HF_TOKEN` / `HUGGING_FACE_HUB_TOKEN`。因此 gated/私有模型**必须**使用可访问的官方源并在网页接受许可；遇到 `requires approval` 反复重试不会改变权限状态。
- 日志与终端输出会对 `hf_` 令牌、Authorization、Cookie、URL userinfo、签名查询参数与代理密码做脱敏；不要把 token 发到聊天、截图、日志或公开仓库。

访问官方源受限时，可取消镜像设置并配置本地代理：

```bash
unset HF_ENDPOINT
export HTTPS_PROXY='http://127.0.0.1:<port>'   # 替换为实际代理端口
export HTTP_PROXY="$HTTPS_PROXY"
python3 download_model.py
```

---

## 7. 代理与网络来源

```bash
hf-downloader download org/model --dest ./models --proxy none                       # 强制直连
hf-downloader download org/model --dest ./models --proxy system                     # 使用系统代理
hf-downloader download org/model --dest ./models --proxy http://127.0.0.1:<port>    # 显式代理
```

代理优先级：**显式 `--proxy` > 环境变量（`HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`）> 系统代理 > 直连**；`NO_PROXY` 命中时直连。日志只保留协议、主机、端口，代理凭据会被脱敏。

来源健康策略（`sources.py`）：按"来源 ID + 代理路线"统计；连续 2 次连接失败/5xx 或 2 次低速评估（连续 30 秒 < 2 MiB/s 且无完成分块）后冷却 60 秒；仅当备选来源近期成功且平滑吞吐至少为当前来源 1.5 倍时才改派新分块；`429` 优先遵守 `Retry-After`。

> 验收边界：真实认证代理、CONNECT、407 流程尚未完成端到端验收；当前未内置经过完整 `SRC-001` 验证的多个公共镜像。

---

## 8. 中断、续传与常见问题处理

| 现象 | 原因 | 处理步骤 |
|---|---|---|
| 想暂停 | 主动中断 | 按 `Ctrl+C`；简易模式会停止官方 `hf` 子进程并保留缓存；严格模式退出 `130` 并保留已提交 chunk |
| 续传 | 中断后恢复 | 简易模式：重新运行并填写**相同模型 + 相同上级文件夹**；严格模式：`hf-downloader resume TASK_ID` |
| `can't open file ... download_model.py` | 终端不在项目目录 | 先 `cd <项目目录>`，或输入 `cd ` 后把文件夹拖入终端 |
| "没有找到官方 hf 下载工具" | 缺少 `hf` 命令 | 按向导自动安装到 `.hf-cli/`，或 `python3 -m pip install -U "huggingface_hub[cli]"`，或设置 `HF_DOWNLOADER_HF_BIN` |
| 一直显示"正在连接 Hugging Face" | 官方源响应慢 | 等待超时后自动尝试镜像；检查代理/VPN 与浏览器能否打开模型页 |
| "磁盘空间可能不足" | 净大小 + 10% 余量不足 | 换更大磁盘、清理空间，或第 2 步重新选择位置 |
| 外接盘写入失败/断开 | 连接、权限或只读 | 检查连接与读写权限，重新挂载后用相同模型和位置重跑 |
| "本地文件核对未通过" | 文件数量或大小不符 | 输入 `r` 立即补齐，或重跑并填相同模型与位置 |
| `401/403`、`requires approval` | 未登录、令牌失效、许可未接受或无权限 | 网页接受许可 → `hf auth login` → 确认使用官方源（镜像不发送 token）后重试 |
| `RENAME_UNSUPPORTED` / `FINAL_FILE_CONFLICT` | 文件系统不支持安全原子发布或正式文件冲突 | 不覆盖用户已有文件；检查挂载与冲突文件，人工移走冲突文件后再 `resume` |
| 退出码 `5` | 可恢复网络错误 | 稍后 `resume`，不代表文件损坏 |
| 退出码 `6` | 一致性 / Content-Range / 来源冲突 | 先检查来源、revision、manifest 与既有文件，不要盲目删除 `.part` |

> 未经确认，不要删除 `.hf-downloader/` 中可能保留的旧任务分片；对外发送日志前先检查并遮盖 token 等敏感信息。

---

## 9. 输出格式、状态目录与退出码

`download` / `resume` 支持 `--format auto|human|plain|json`（JSON 只能通过 `--format json` 启用，无 `--json` 参数）：

- `auto`：TTY 用 `human` 动态进度，非 TTY 用 `plain`。
- `json`：逐行 JSON 事件，包含进度、校验阶段（已读字节/总量/校验速度）与最终快照；完成时会清除校验进度字段。
- `list --format json` 返回 `{"tasks":[]}` 形式的任务列表对象。

容量与速度使用二进制单位：`1 KiB = 1024 B`，`1 MiB = 1024 KiB`，`1 GiB = 1024 MiB`。网络下载速度与本地校验速度分开显示，校验耗时不计入网络 committed 速度或 ETA。

退出码：

| 退出码 | 含义 |
|---:|---|
| 0 | 成功 |
| 1 | 未分类内部错误 |
| 2 | 用法、参数、空文件选择或任务锁错误 |
| 3 | 认证、授权或 gated 仓库访问错误 |
| 4 | 本地文件系统、空间或发布操作错误 |
| 5 | 可恢复网络错误；可稍后 `resume` |
| 6 | 一致性、manifest、Content-Range 或来源冲突 |
| 130 | 用户中断；已提交进度保留，可恢复 |

---

## 10. 验证与构建

```bash
python -m pytest                 # 全量单元与集成测试
python -m pytest tests/unit      # 仅单元测试
python -m pytest tests/integration
ruff check src tests             # 静态检查
python -m build                  # 构建 sdist 与 wheel
```

项目历史验收记录：Python 3.11 / 3.12 / 3.13 均 433 个测试通过，Ruff 无告警；真实公网、gated 账号、物理 SMB/exFAT/FAT32、Windows/Linux 真机与完整可靠性长序列尚未完成验收。详见 [验收实测报告](../04-acceptance-report.md) 与 [项目进度](../PROGRESS.md)。
