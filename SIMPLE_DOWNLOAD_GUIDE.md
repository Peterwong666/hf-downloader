# 模型简易下载器使用说明（零基础版）

> 带终端截图与分步图解的完整版：[详细操作说明（中文）](docs/OPERATION_GUIDE.md) · [English Guide](docs/OPERATION_GUIDE_EN.md)

这个程序会引导你完成 Hugging Face 模型下载。你不需要记住复杂命令，只需要：

1. 复制模型链接或官方下载命令；
2. 启动程序并粘贴；
3. 选择模型的上级文件夹（程序自动创建同名模型目录）；
4. 确认空间和下载信息，按回车开始；
5. 等待下载完成并核对文件。

当前程序使用官方 `hf` 下载工具执行实际下载，并在下载前自动检查模型大小和磁盘空间。如果本机还没有 `hf`，可以按向导提示安装到项目内的独立环境，不需要手动修改全局 Python。

---

## 一、最快开始（macOS）

### 最简单：双击启动

在 Finder 中打开程序文件夹，双击 `download_model.command`。首次启动如果 macOS 阻止运行，可右键点击该文件，选择“打开”，再确认“打开”。

也可以使用下面的终端方式。

> 如果双击时提示“没有正确的访问权限”，不必修改系统设置。直接打开终端并运行 `python3 download_model.py` 即可；也可以在终端执行 `chmod u+x download_model.command` 后重试。部分 SMB/网络磁盘会把 Unix 权限显示为 `700`，Finder 对 `.command` 的双击限制可能仍存在，此时优先使用 Python 命令启动。

### 1. 打开“终端”

按键盘上的 `Command + 空格`，在搜索框输入：

```text
终端
```

或输入英文：

```text
Terminal
```

然后按回车，打开终端窗口。

### 2. 进入程序所在文件夹

在终端中输入下面这行命令，然后按回车：

```bash
cd /path/to/hf-downloader
```

> 如果以后文件夹位置变了，也可以先输入 `cd `（注意 `cd` 后面有一个空格），然后把 `download_model.py` 所在的文件夹从 Finder 拖入终端窗口，终端会自动填入路径，再按回车。

### 3. 启动下载向导

输入：

```bash
python3 download_model.py
```

按回车后，你会看到“HF 模型简易下载器（零基础向导）”。之后按照窗口里的中文提示操作即可。

也可以使用下面的方式启动：

```bash
./download_model.py
```

但更推荐新手使用 `python3 download_model.py`，因为它更容易看到 Python 环境相关错误。

---

## 二、第一次使用前检查（通常不需要）

如果本机已经安装官方 `hf 2.8.0` 或更高版本，一般可以直接跳过本节。

如果程序提示“没有找到官方 hf 下载工具”，直接按回车选择自动安装即可。安装文件会放在程序目录的 `.hf-cli/` 中，不影响系统 Python；以后启动会自动复用。

也可以手动检查：

```bash
hf version
```

如果提示找不到命令，可安装官方 Hugging Face 命令行工具：

```bash
python3 -m pip install -U "huggingface_hub[cli]"
```

安装完成后，重新运行：

```bash
python3 download_model.py
```

如果已经安装但程序仍找不到 `hf`，可以设置环境变量，明确告诉程序 `hf` 的位置。例如 macOS 上的常见位置是：

```bash
export HF_DOWNLOADER_HF_BIN="$HOME/.local/bin/hf"
python3 download_model.py
```

---

## 三、完整下载流程

下面以下载 `meta-models/Muse-Glimmer-1.5-30B` 为例。

### 第 1 步：复制模型链接或命令

在浏览器打开模型页面，复制地址栏链接。例如：

```text
https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B/tree/main?clone=true
```

也可以直接使用模型 ID：

```text
meta-models/Muse-Glimmer-1.5-30B
```

或者复制官方命令：

```bash
hf download meta-models/Muse-Glimmer-1.5-30B
```

以上三种内容，程序都能识别。

回到终端窗口，按 `Command + V` 粘贴，然后按回车。

如果链接被截断或格式不正确，程序会显示中文错误并允许你直接重新粘贴，不会打印一堆 Python 错误；复制浏览器地址栏中的完整 `https://...` 链接即可。

成功后会显示：

```text
已识别模型：meta-models/Muse-Glimmer-1.5-30B
```

### 第 2 步：选择保存模型的上级文件夹

程序会显示直接回车时使用的默认模型文件夹，形式类似：

```text
/path/to/hf-downloader/models/Muse-Glimmer-1.5-30B
```

此时有三种选择：

#### 选择 A：直接按回车

使用程序自动生成的默认目录：

```text
程序所在文件夹/models/模型名称
```

多个不同模型会分别放在不同子文件夹中，不容易混乱。

#### 选择 B：粘贴“上级文件夹”路径

你只需要提供模型的**上级文件夹**，不需要手动创建与模型同名的文件夹。

例如下载 `abc` 模型时，输入：

```text
/Users/<username>/model
```

程序会自动创建并使用：

```text
/Users/<username>/model/abc
```

模型的配置、权重分片、缓存和说明文件都会放在 `/Users/<username>/model/abc` 里面。

再如希望保存到 Expansion 外接硬盘，可以输入上级目录：

```text
/Volumes/Expansion/model
```

程序会自动使用：

```text
/Volumes/Expansion/model/Muse-Glimmer-1.5-30B
```

#### 选择 C：从 Finder 拖入上级文件夹

在 Finder 中找到准备用来存放模型的文件夹（例如 `model`），把这个**上级文件夹**图标拖到终端窗口里。终端会自动填入路径，然后按回车。

程序支持：

- 包含空格的路径；
- `~/Models` 这样的用户目录缩写；
- 带引号的路径；
- Finder 拖入时自动转义的空格。

上级文件夹或模型同名子文件夹不存在时，程序会自动创建。

> 智能兼容：如果你拖入的文件夹本身已经叫模型名称（例如下载 `abc` 时拖入了已有的 `/Users/<username>/model/abc`），程序会直接使用这个文件夹，不会再生成 `abc/abc`。

### 第 3 步：确认空间检查

程序会联网获取文件清单，并显示：

- 模型名称和类型；
- 实际使用的下载来源；
- 文件数量；
- 模型总大小；
- 目标目录中已经存在、可复用的数据；
- 本次预计下载量；
- 缓存和文件系统安全余量；
- 目标磁盘当前可用空间。

如果空间不足，程序会在下载前停止。按回车可更换保存位置，输入 `r` 可重新检查，输入 `q` 退出。

如果清单中有大小未知的文件，程序会明确提示这些大小没有计入空间估算。只有输入 `y` 才会继续；直接回车会返回保存位置选择。

### 第 4 步：等待下载和进度刷新

确认空间后，再按一次回车开始下载；输入 `q` 可以取消。开始后不需要继续输入命令。程序每 5 秒输出一次聚合进度，例如：

```text
进度 42.0% | 23.50 GiB/55.49 GiB | 文件 14/24 | 速度 31.20 MiB/s | 预计剩余 18分30秒 | 已用 12分05秒
```

字段含义：

- **进度**：根据正式文件、未完成分片和 Xet 缓存估算的总体进度；
- **文件**：已经达到预期大小的文件数 / 清单文件总数；
- **速度**：最近统计区间内的平均速度；
- **预计剩余**：按当前速度计算的条件性估算，不代表 guaranteed completion time；
- **已用**：本次下载进程已经运行的时间。

网络波动、镜像限流、磁盘写入和缓存校验都会让速度或剩余时间变化。预计时间仅供参考。

下载期间建议：

- 保持终端窗口打开；
- 笔记本电脑接上电源；
- 尽量不要合上屏幕；
- 不要拔出保存模型的外接硬盘；
- 不要手动删除目标目录中的 `.cache` 隐藏文件夹。

### 第 5 步：下载完成

成功时会显示：

```text
下载完成
已核对：24/24 个文件齐全，文件大小符合清单。
保存位置：/你的/保存路径
```

程序还会给出在 Finder 中打开模型文件夹的命令，形式类似：

```bash
open '/Volumes/Expansion/model/Muse-Glimmer-1.5-30B'
```

复制这行到终端并按回车，就会打开对应文件夹。

也可以在完成提示出现后输入 `o` 再按回车，直接打开文件夹；直接按回车则结束程序。

程序结束后会自动回到普通终端等待输入状态，这时可以关闭终端窗口。

---

## 四、中断、暂停和继续

### 主动暂停

在下载窗口按：

```text
Control + C
```

程序会停止官方下载进程，并保留已经下载的缓存。

### 继续下载

重新执行：

```bash
cd /path/to/hf-downloader
python3 download_model.py
```

然后填写：

1. 同一个模型链接或命令；
2. 第 2 步填写**相同的上级文件夹**（程序会再次自动定位到同一个模型同名文件夹）；如果上次直接回车，这次也直接回车。

官方 `hf` 会检查已有文件和缓存，继续未完成部分或补齐缺失文件。

### 不小心关闭终端怎么办？

下载进程通常会随终端关闭而停止，但已经写入磁盘的缓存一般还在。重新打开终端、启动程序，并填写相同模型和相同上级文件夹即可。

---

## 五、网络来源和登录说明

程序会按以下顺序获取模型清单：

1. 优先尝试输入链接中指定的官方或镜像地址；
2. 否则尝试 `https://huggingface.co`；
3. 官方源超时或不可用时，自动尝试 `https://hf-mirror.com`。

下载时使用成功获取清单的来源，并在“来源”一行显示当前 endpoint。

### 公开模型

公开模型通常不需要登录或 token。

### 需要授权的模型

如果模型是 gated 或私有模型，程序可能提示 401/403、`requires approval` 或 `Access denied`。重复输入 `r` 不会改变授权状态，请按以下步骤处理：

1. 用浏览器打开模型主页，登录下载时使用的同一账号；如果页面显示许可条款或访问申请，先点击同意。需要人工审批时，要等申请通过。
2. 在终端检查并重新登录：

```bash
hf auth whoami
hf auth login
```

按照官方提示在浏览器登录，或粘贴具有模型读取权限的 token。完成后重新运行下载向导，并使用相同保存位置续传。

如果当前来源显示为 `https://hf-mirror.com`，还需要特别注意：程序不会向非官方镜像发送 HF token，因此 gated/私有模型即使已经授权，也可能在镜像上提示 `requires approval`。这时应让网络能够访问官方 `huggingface.co`（例如开启可用的代理或 VPN），在启动下载的同一终端取消镜像设置后重试：

```bash
unset HF_ENDPOINT
hf auth whoami
cd /path/to/hf-downloader
python3 download_model.py
```

如果使用本地 HTTP 代理，还需按代理软件提供的端口设置，例如：

```bash
export HTTPS_PROXY='http://127.0.0.1:<port>'
export HTTP_PROXY="$HTTPS_PROXY"
```

请把 `<port>` 替换为实际代理端口。不要把 token 发给你不信任的第三方镜像。

### Token 安全

- 访问官方 Hugging Face 源时，程序可以读取本机 `hf auth login` 保存的 token；
- 切换到 `hf-mirror.com` 等非官方 endpoint 时，程序不会隐式发送本机 `HF_TOKEN` 或 `HUGGING_FACE_HUB_TOKEN`；
- 因此，需要账号授权的 gated/私有模型应使用官方源和已授权账号，不能依赖免 token 镜像；
- 不要把 token 发到聊天、截图、日志或公开仓库中。

---

## 六、常见问题

### 1. 提示 `can't open file ... download_model.py`

原因：终端当前不在 `download_model.py` 所在文件夹。

解决：

```bash
cd /path/to/hf-downloader
python3 download_model.py
```

也可以输入 `cd ` 后，把程序文件夹拖入终端，再按回车。

### 2. 提示“没有找到官方 hf 下载工具”

先运行：

```bash
hf version
```

如果找不到命令，执行：

```bash
python3 -m pip install -U "huggingface_hub[cli]"
```

如果使用独立环境安装，也可以用 `pipx`：

```bash
pipx install "huggingface_hub[cli]"
```

安装后重新打开终端，再运行下载程序。

### 3. 一直显示“正在连接 Hugging Face”

程序正在等待官方源响应，超时后会自动尝试镜像。请先等待片刻。

如果长时间无法获取清单：

- 检查网络是否正常；
- 检查是否需要代理或 VPN；
- 确认浏览器能否打开模型页面；
- 稍后重试，镜像服务可能临时繁忙。

### 4. 提示“磁盘空间可能不足”

程序会把模型净大小、已有文件和 10% 缓存/文件系统余量一起计算。

处理方法：

- 换一个剩余空间更大的磁盘；
- 清理目标磁盘；
- 第 2 步重新选择保存位置。

### 5. 外接硬盘写入失败或断开

请检查：

- 硬盘是否仍连接；
- 硬盘是否有写入权限；
- 硬盘是否变为只读；
- 路径中是否误填成了不存在的上级位置。

重新连接硬盘后，使用相同模型和相同路径重新运行即可尝试续传。

### 6. 下载命令结束，但提示“本地文件核对未通过”

这表示官方进程已退出，但文件数量或大小仍有不一致。请重新运行程序，并填写相同模型和相同的上级文件夹。官方 `hf` 会重新检查并补齐。

也可以在程序提示时输入 `r` 立即重试，不必重新填写模型和保存位置。

如果反复失败，请记录终端中的原始错误信息。

### 7. 为什么完成后没有做 SHA256 校验？

当前简易模式在下载结束后进行：

- 文件数量核对；
- 每个文件的预期大小核对。

这能发现缺失和明显不完整文件，但不等同于密码学完整性校验。如果模型发布方提供 SHA256 或其他校验值，可以再逐文件校验。

### 8. 目标目录里的 `.hf-downloader` 是什么？

简易下载器的运行日志保存在目标目录的 `.hf-downloader/logs/`。`.hf-downloader/` 也可能包含旧版严格下载器的临时分片；官方 `hf` 的下载缓存主要在 `.cache/huggingface/`。

未经确认，不要删除 `.hf-downloader/` 中可能保留的旧任务分片。排查问题时可以保留 `logs/` 中的最新日志；如需发给他人，请先检查并遮盖 token 等敏感信息。

---

## 七、日常使用速查

以后每次下载模型，只需要三行：

```bash
cd /path/to/hf-downloader
python3 download_model.py
```

然后：

1. 粘贴模型链接或 `hf download` 命令，回车；
2. 直接回车使用默认目录，或拖入/输入模型的上级文件夹后回车（程序自动追加模型同名目录）；
3. 等待“下载完成”提示。
4. 核对空间后按回车开始；若下载失败，可按提示输入 `r` 立即重试。

中断后，只要重新运行并填写相同模型和相同的上级文件夹，就可以继续或补齐。

---

## 八、相关文件

- 启动文件：[`download_model.py`](download_model.py)
- 交互式下载核心：[`src/hf_downloader/simple_downloader.py`](src/hf_downloader/simple_downloader.py)
- 自动化测试：[`tests/unit/test_simple_downloader.py`](tests/unit/test_simple_downloader.py)
- 原有严格下载器说明：[`README.md`](README.md)
- 项目进度和验收记录：[`PROGRESS.md`](PROGRESS.md)、[`04-acceptance-report.md`](04-acceptance-report.md)

---

## 九、命令行参数（可选）

新手不需要使用这些参数。高级用户可以执行：

```bash
python3 download_model.py --help
```

常用方式：

```bash
python3 download_model.py \
  --model org/model \
  --dest /path/to/parent \
  --yes
```

- `--model`：预设模型链接、ID 或官方下载命令。
- `--dest`：预设保存位置；交互模式下仍按“上级文件夹”规则自动追加模型同名目录。
- `--yes`：跳过开始下载确认；磁盘不足或未知大小等风险仍会阻止下载，除非另外明确允许。
- `--allow-unknown-size`：清单缺少大小时仍允许下载。
- `--debug`：发生未预期异常时显示完整调试信息。

粘贴官方 `hf download` 命令时，`--revision`、`--local-dir`、`--max-workers`、`--include`、`--exclude` 和 `--force-download` 会被采用。为避免 token 泄露和缓存位置/空间统计不一致，`--token`、`--cache-dir`、`--format`、`--json` 会被明确拒绝并给出替代提示；请移除这些参数后重试。
