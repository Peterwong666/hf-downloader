# hf-downloader

可靠、可恢复的 Hugging Face model/dataset 下载命令行工具，支持 SQLite 任务状态、Range 分块、来源故障转移、代理、校验和安全发布文件。

## 只想下载模型？看这里（新手推荐）

不需要记命令。先安装 Python 3.11+，然后：

- **macOS**：在 Finder 中双击 `download_model.command`；也可以在终端运行：

  ```bash
  python3 download_model.py
  ```

- **Windows**：双击 `download_model.bat`，或在项目目录运行 `python download_model.py`。

如果 macOS 双击 `.command` 时提示权限不足，直接在项目目录运行 `python3 download_model.py` 即可，不需要使用 `sudo`。

启动后按中文提示操作：复制模型链接或 `org/model` → 粘贴并回车 → 选择保存文件夹 → 确认空间和下载。程序会自动尝试官方源/镜像、检查磁盘、显示进度，并在中断后支持续传。首次找不到官方 `hf` 工具时，可按提示安装到项目内的独立环境。

查看完整图文说明：[SIMPLE_DOWNLOAD_GUIDE.md](SIMPLE_DOWNLOAD_GUIDE.md)。

### 详细操作说明与原理说明（中英文 · 含图片）

| 语言 | 操作说明（含终端截图与分步操作） | 原理说明（架构 / 算法 / 安全） |
|---|---|---|
| 中文（默认） | [docs/OPERATION_GUIDE.md](docs/OPERATION_GUIDE.md) | [docs/PRINCIPLES.md](docs/PRINCIPLES.md) |
| English | [docs/OPERATION_GUIDE_EN.md](docs/OPERATION_GUIDE_EN.md) | [docs/PRINCIPLES_EN.md](docs/PRINCIPLES_EN.md) |

文档索引与全部图片见 [docs/README.md](docs/README.md)。

已经熟悉命令行、需要 SQLite 任务管理和精细来源/代理控制时，再使用下面的 `hf-downloader download` 高级命令。直接运行 `hf-downloader` 不带参数也会进入中文向导。

> 当前版本为 `0.1.0`。本地自动化、回环 HTTP 和故障注入测试已覆盖主要功能；真实公网、gated 仓库、部分物理文件系统和 Windows/Linux 真机尚未完成验收。详见 [验收实测报告](04-acceptance-report.md)。

## 特性

- `download`、`resume`、`list`、`paths` 四个命令。
- model 与 dataset 仓库，`include`/`exclude` glob 选择。
- 默认 8 个全局连接，可限制为 1–16；所有文件共享连接预算。
- 固定 16 MiB 内部 chunk，不提供 `--chunk-size`。
- SQLite 持久化 manifest、文件、chunk、尝试记录和来源健康状态。
- HTTP `206` Range 下载；满足条件时允许 offset 0 的 `200` 顺序响应，非零偏移的 `200` 会被拒绝。
- SHA256、Git blob SHA1、文件大小校验；无摘要时可降级为大小校验。
- 来源冷却、低速观察、404/401/403 等错误分类与受控故障转移。
- 显式 `--source` 不自动切换或排除；失败来源排除按失败 generation 记录处理。
- 正式文件 no-replace，不静默覆盖用户已有文件。
- 不支持安全原子发布的文件系统返回 `RENAME_UNSUPPORTED` 等错误，并保留 `.part` 数据；不会以复制覆盖作为降级方案。
- 支持 JSON 逐行事件、非 TTY plain 输出和 TTY 动态进度。
- 默认阻止系统睡眠，可用 `--no-prevent-sleep` 关闭。

## 环境要求

- Python 3.11 或更高版本。
- 主要依赖：`huggingface-hub>=0.30`、`httpx>=0.27,<1`。
- 已在以下环境完成测试：
  - Python 3.11.18，最低依赖组合。
  - Python 3.12.16，主测试环境。
  - Python 3.13，最低依赖组合。

## 安装

### 从 wheel 安装

```bash
python3.11 -m venv .venv-hf
. .venv-hf/bin/activate
python -m pip install dist/hf_downloader-0.1.0-py3-none-any.whl
hf-downloader --version
```

### 从 sdist 安装

```bash
python -m pip install dist/hf_downloader-0.1.0.tar.gz
```

### 从源码开发安装

```bash
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
hf-downloader --help
```

## 快速开始

下载模型：

```bash
hf-downloader download org/model \
  --dest ./models \
  --format json
```

下载数据集：

```bash
hf-downloader download org/dataset \
  --repo-type dataset \
  --dest ./datasets
```

指定 revision：

```bash
hf-downloader download org/model \
  --revision main \
  --dest ./models
```

也可以传 branch、tag 或完整 commit SHA。省略 `--revision` 时，已有任务会复用已固定的 commit。

只下载指定文件，同时排除不需要的路径：

```bash
hf-downloader download org/model \
  --dest ./models \
  --include '*.json' \
  --include '*.safetensors' \
  --exclude '*.fp16.*'
```

`--include` 可重复，多个 include 取并集；`--exclude` 可重复并优先于 include。路径相对于仓库根目录，使用 `/`；`*` 匹配单层目录内字符，`**` 可跨目录匹配。若最终选择为空，命令以 `NO_FILES_SELECTED` 退出，不创建任务或目标目录。

## 恢复任务

中断后，从 `list` 查找完整任务 UUID：

```bash
hf-downloader list --state active
hf-downloader list --state all --format json
```

恢复：

```bash
hf-downloader resume TASK_ID
```

也支持：

```bash
hf-downloader resume --task TASK_ID
```

恢复时可覆盖本次运行的连接数、来源、代理、输出格式和防睡眠设置：

```bash
hf-downloader resume TASK_ID \
  --max-connections 4 \
  --source auto \
  --format plain
```

`resume` 使用任务中保存的仓库、revision、文件选择和校验模式，不接受新的 include/exclude 或 revision。

## 查看状态路径

```bash
hf-downloader paths
hf-downloader paths --format json
```

该命令只显示路径，不会创建状态目录或数据库。

默认状态目录：

| 平台 | 路径 |
|---|---|
| macOS | `~/Library/Application Support/hf-downloader` |
| Linux | `${XDG_STATE_HOME:-~/.local/state}/hf-downloader` |
| Windows | `%LOCALAPPDATA%\hf-downloader` |

状态目录中包含：

- `state.sqlite3`：任务和 chunk 状态。
- `locks/`：任务锁。
- `sources.json`：可选自定义来源配置。
- `logs/downloader.log`：JSON 轮转日志，默认单文件 10 MiB、保留 5 个备份。

下载目标目录中的 `.hf-downloader/parts/<TASK_ID>/` 保存临时分块和恢复数据。正式文件只有在大小、摘要和发布条件满足后才会出现在目标路径。

## 输出格式

`download` 和 `resume` 支持：

- `--format auto`：TTY 使用 human 动态进度，非 TTY 使用 plain。
- `--format human`：人类可读的动态进度。
- `--format plain`：普通文本行，适合日志和重定向。
- `--format json`：逐行 JSON 事件。

JSON 只能通过 `--format json` 启用，没有单独的 `--json` 参数。

`list --format json` 返回任务列表对象；空任务列表为：

```json
{"tasks":[]}
```

进度中包含已下载/总字节数、当前文件、速度、ETA、连接数、来源，以及校验阶段的已读字节、总量和校验速度。进入 `verifying` 后会显示校验上下文；任务完成时会清除校验进度字段并发出最终快照。

容量和速度使用二进制单位：`1 KiB = 1024 B`，`1 MiB = 1024 KiB`，`1 GiB = 1024 MiB`。网络下载速度与本地校验速度分开显示，校验耗时不计入网络 committed 速度或 ETA。

## 校验模式

通过 `--verify` 选择：

| 模式 | 行为 |
|---|---|
| `auto` | 新任务使用自动策略；优先使用可用的 SHA256/Git blob SHA1，无摘要时检查大小。已有任务保留已保存模式。 |
| `full` | 重新读取已有最终文件并完整校验。 |
| `size` | 只检查已知大小；无法发现同大小内容损坏，保证级别较低。 |

已有最终文件不会被静默覆盖。若文件与预期大小或摘要不一致，会报告一致性错误；需要人工检查、移动或移除冲突文件后再继续。

## 连接与来源

新任务默认最大连接数为 8，可显式设置：

```bash
hf-downloader download org/model --dest ./models --max-connections 16
```

允许范围为 1–16。该预算由同一任务的所有文件和 chunk 共享。`resume` 的 `--max-connections` 只覆盖本次运行。

默认来源为 `official`。设置 `HF_ENDPOINT` 后会增加一个优先的 `hf-endpoint` 来源；也可以通过状态目录中的 `sources.json` 添加自定义来源。使用指定来源：

```bash
hf-downloader download org/model --dest ./models --source official
```

`--source` 接受来源 ID，默认值为 `auto`。显式来源不会因为一次失败就自动切换到其他来源，也不会被加入自动排除逻辑。

## 认证

优先使用环境变量中的 token：

```bash
export HF_TOKEN='hf_xxx'
hf-downloader download private/model --dest ./models
```

也支持 `HUGGING_FACE_HUB_TOKEN` 和 `huggingface-hub` 已保存的登录 token。若只想指定某个环境变量：

```bash
hf-downloader download org/model \
  --dest ./models \
  --token-env MY_HF_TOKEN
```

`--token TOKEN` 可用，但可能进入 shell 历史或进程列表，建议优先使用 `--token-env`。日志会对 token、Authorization、Cookie、签名查询参数等敏感信息做脱敏。

真实 gated 仓库还要求当前账号已接受对应仓库的许可；程序无法代替用户完成网页端授权。

简易下载模式使用 `hf-mirror.com` 等非官方镜像时不会发送本机 HF token，因此 gated/私有模型应改用可访问的官方 `huggingface.co` 源，并确认账号已接受许可。遇到 `requires approval` 时反复重试不会改变权限状态。

## 代理

```bash
# 强制直连
hf-downloader download org/model --dest ./models --proxy none

# 使用系统代理设置
hf-downloader download org/model --dest ./models --proxy system

# 显式代理
hf-downloader download org/model --dest ./models --proxy http://127.0.0.1:7890
```

代理解析支持常见的 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY` 环境变量，并对日志中的代理凭据脱敏。真实认证代理、CONNECT 和 407 流程尚未完成端到端验收。

## 退出码

| 退出码 | 含义 |
|---:|---|
| 0 | 成功。 |
| 1 | 未分类内部错误。 |
| 2 | 用法、参数、空文件选择或任务锁错误。 |
| 3 | 认证、授权或 gated 仓库访问错误。 |
| 4 | 本地文件系统、空间或发布操作错误。 |
| 5 | 可恢复网络错误；可稍后 `resume`。 |
| 6 | 一致性、manifest、Content-Range 或来源冲突。 |
| 130 | 用户中断；已提交进度保留，可恢复。 |

发生错误时，JSON/plain/human 输出会给出稳定错误码和可执行提示。不要把退出码 5 当作文件已损坏；退出码 6 则应先检查来源、revision、manifest 和现有文件。

## 防睡眠

默认尝试在下载期间阻止系统睡眠。关闭该行为：

```bash
hf-downloader download org/model --dest ./models --no-prevent-sleep
```

macOS 使用本机 `caffeinate` 流程；Linux/Windows 电源适配器已有实现和注入测试，但真实 systemd/Windows 电源行为尚未验收。

## 开发与验证

```bash
python -m pytest
ruff check src tests
```

针对性测试：

```bash
python -m pytest tests/unit
python -m pytest tests/integration
```

构建发行制品：

```bash
python -m build
```

## 当前验收边界

以下项目不能由当前本地测试外推为“已通过真实环境验收”：

- 真实 Hugging Face 公网、CDN、429 和跨地域镜像行为。
- 真实有权限 gated 账号及许可接受流程。
- 两个独立非官方公共镜像的 `SRC-001` 验证。
- 物理断网、断电、内核崩溃和外接磁盘断开。
- 真实 exFAT、SMB、FAT32、Windows MAX_PATH 和文件系统规范化。
- Windows 10/11 与主流 Linux 真机。
- 完整 20 轮 Ctrl+C/resume、5 次强杀和 20 次连接故障序列。
- 多文件、错误/换源/完成事件零丢失及完整 ETA 场景。

完整逐项状态和实测数值见 [验收实测报告](04-acceptance-report.md)，项目进展见 [PROGRESS.md](PROGRESS.md)。
