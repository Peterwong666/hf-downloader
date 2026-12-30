from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urljoin, urlsplit
from urllib.request import Request, urlopen

OFFICIAL_ENDPOINT = "https://huggingface.co"
MIRROR_ENDPOINT = "https://hf-mirror.com"
_GIB = 1024**3
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_ALLOWED_WEB_HOSTS = {"huggingface.co", "hf.co", "hf-mirror.com"}
_VALUE_OPTIONS = {
    "--repo-type": "repo_type",
    "--type": "repo_type",
    "--revision": "revision",
    "--local-dir": "local_dir",
    "--max-workers": "max_workers",
    "--include": "include",
    "--exclude": "exclude",
}
_FLAG_OPTIONS = {"--quiet", "-q", "--no-truncate", "--force-download"}


class SimpleDownloadError(RuntimeError):
    """面向普通用户的简单下载流程错误。"""


@dataclass(frozen=True, slots=True)
class ModelRequest:
    repo_id: str
    repo_type: str = "model"
    revision: str | None = None
    local_dir: str | None = None
    cache_dir: str | None = None
    max_workers: int | None = None
    include: tuple[str, ...] = field(default_factory=tuple)
    exclude: tuple[str, ...] = field(default_factory=tuple)
    force_download: bool = False
    preferred_endpoint: str | None = None


def model_folder_name(request: ModelRequest) -> str:
    return request.repo_id.rsplit("/", 1)[-1]


def default_destination(program_dir: str | Path, request: ModelRequest) -> Path:
    if request.local_dir:
        return Path(request.local_dir).expanduser()
    return Path(program_dir).expanduser() / "models" / model_folder_name(request)


def resolve_destination(raw: str | None, program_dir: str | Path, request: ModelRequest) -> Path:
    text = (raw or "").strip()
    if not text:
        return default_destination(program_dir, request).resolve(strict=False)

    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        text = text[1:-1].strip()

    # Finder 拖入终端时，空格和部分标点会以反斜杠转义。POSIX 下统一还原，
    # 但不能处理 Windows 的 C:\... 路径。
    if os.name != "nt":
        text = re.sub(r"\\(.)", r"\1", text)
    parent = Path(text).expanduser()
    if not parent.is_absolute():
        parent = Path.cwd() / parent
    parent = parent.resolve(strict=False)

    # 交互向导要求用户提供“模型的上级文件夹”。如果拖入的目录本身已与模型同名，
    # 直接使用该目录，避免生成 model/model 这样的双层嵌套。
    model_name = model_folder_name(request)
    if parent.name != model_name:
        parent = parent / model_name
    return parent


def _validate_repo_id(repo_id: str) -> str:
    repo_id = repo_id.strip().strip("/")
    if not _MODEL_ID_RE.fullmatch(repo_id):
        raise SimpleDownloadError(
            "无法识别模型。请粘贴 org/model、Hugging Face 链接或 hf download 命令。"
        )
    org, name = repo_id.split("/", 1)
    if org in {".", ".."} or name in {".", ".."}:
        raise SimpleDownloadError("模型 ID 不能包含 . 或 .. 路径段。")
    return repo_id


def _parse_web_url(text: str) -> ModelRequest:
    try:
        parts_url = urlsplit(text)
        host = (parts_url.hostname or "").lower()
        # 访问 .port 也会触发非法端口异常。
        port = parts_url.port
    except ValueError as exc:
        raise SimpleDownloadError(
            "链接格式不正确，无法解析。请复制浏览器地址栏中的完整 https://... 模型链接后重试。"
        ) from exc
    if parts_url.scheme not in {"http", "https"}:
        raise SimpleDownloadError("链接必须以 https:// 或 http:// 开头。")
    if parts_url.username is not None or parts_url.password is not None:
        raise SimpleDownloadError("模型链接中不能包含用户名或密码，请只复制浏览器地址栏中的公开链接。")
    if host not in _ALLOWED_WEB_HOSTS:
        raise SimpleDownloadError("目前只支持 huggingface.co、hf.co 或 hf-mirror.com 的模型链接。")

    segments = [unquote(part) for part in parts_url.path.split("/") if part]
    repo_type = "model"
    if segments and segments[0] in {"models", "datasets", "spaces"}:
        kind = segments.pop(0)
        if kind == "spaces":
            raise SimpleDownloadError("简单下载模式暂不支持 Space 仓库。")
        repo_type = "dataset" if kind == "datasets" else "model"

    if len(segments) < 2:
        raise SimpleDownloadError("链接中缺少 org/model 模型 ID。")

    repo_id = _validate_repo_id("/".join(segments[:2]))
    revision: str | None = None
    if len(segments) >= 4 and segments[2] in {"tree", "blob"}:
        revision = unquote(segments[3])
    elif len(segments) >= 3 and segments[2] not in {"tree", "blob"}:
        revision = unquote(segments[2])

    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if (parts_url.scheme == "https" and port == 443) or (parts_url.scheme == "http" and port == 80):
        port = None
    netloc = host if port is None else f"{host}:{port}"
    endpoint = f"{parts_url.scheme}://{netloc}"
    return ModelRequest(
        repo_id=repo_id,
        repo_type=repo_type,
        revision=revision,
        preferred_endpoint=endpoint,
    )


def _coerce_positive_int(option: str, value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise SimpleDownloadError(f"{option} 需要是正整数。") from exc
    if number <= 0:
        raise SimpleDownloadError(f"{option} 需要是正整数。")
    if option == "--max-workers" and number > 16:
        raise SimpleDownloadError("--max-workers 最大为 16；过大反而可能导致限流或磁盘卡顿。")
    return number


def _parse_command(text: str) -> ModelRequest:
    try:
        tokens = shlex.split(text, posix=True)
    except ValueError as exc:
        raise SimpleDownloadError(f"无法解析粘贴的命令：{exc}") from exc

    index = 0
    preferred_endpoint: str | None = None
    while index < len(tokens) and _ENV_ASSIGNMENT_RE.match(tokens[index]):
        assignment = tokens[index]
        name, value = assignment.split("=", 1)
        if name == "HF_ENDPOINT" and value:
            preferred_endpoint = value
        elif name in {"HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"}:
            raise SimpleDownloadError(
                "为避免把 token 留在命令记录中，向导不接受命令前的临时 token。"
                "请先运行 hf auth login，或在启动程序前设置 HF_TOKEN 环境变量。"
            )
        index += 1

    command_index: int | None = None
    for i in range(index, len(tokens)):
        token = tokens[i]
        command_name = token.rsplit("/", 1)[-1]
        if command_name in {"hf", "huggingface-cli"}:
            command_index = i
            break
    if command_index is None:
        raise SimpleDownloadError("命令中没有找到 hf 或 huggingface-cli。")
    if command_index + 1 >= len(tokens) or tokens[command_index + 1] != "download":
        raise SimpleDownloadError("目前只支持解析 hf download 下载命令。")

    values: dict[str, object] = {
        "repo_type": "model",
        "include": [],
        "exclude": [],
    }
    positionals: list[str] = []
    i = command_index + 2
    while i < len(tokens):
        token = tokens[i]
        key, attached_value = (token.split("=", 1) + [None])[:2] if token.startswith("--") and "=" in token else (token, None)

        if key == "--dry-run":
            raise SimpleDownloadError("简单下载程序会直接下载模型，不支持 --dry-run。")
        if key == "--token":
            raise SimpleDownloadError(
                "为避免泄露 token，向导不接受命令中的 --token。"
                "请先在终端运行 hf auth login，再重新粘贴不含 --token 的下载命令。"
            )
        if key == "--cache-dir":
            raise SimpleDownloadError(
                "向导会把下载缓存放在模型文件夹内，以便准确检查空间和续传；请移除 --cache-dir 后重试。"
            )
        if key == "--format" or key == "--json":
            raise SimpleDownloadError("进度和结果格式由中文向导统一控制，请移除 --format 或 --json。")
        if key in _FLAG_OPTIONS:
            if key == "--force-download":
                values["force_download"] = True
            i += 1
            continue
        if key in _VALUE_OPTIONS:
            if attached_value is not None:
                value = attached_value
            else:
                if i + 1 >= len(tokens):
                    raise SimpleDownloadError(f"{key} 后面缺少参数值。")
                value = tokens[i + 1]
                i += 1
            field_name = _VALUE_OPTIONS[key]
            if field_name == "repo_type":
                if value not in {"model", "dataset"}:
                    raise SimpleDownloadError("简单下载模式目前只支持 model 或 dataset。")
                values[field_name] = value
            elif field_name == "max_workers":
                values[field_name] = _coerce_positive_int(key, value)
            elif field_name in {"include", "exclude"}:
                list_values = values[field_name]
                assert isinstance(list_values, list)
                list_values.append(value)
            else:
                values[field_name] = value
            i += 1
            continue
        if token.startswith("-"):
            raise SimpleDownloadError(f"暂不支持的命令参数：{token}")

        positionals.append(token)
        i += 1

    if not positionals:
        raise SimpleDownloadError("下载命令中缺少 org/model 模型 ID。")
    repo_type = str(values["repo_type"])
    raw_repo_id = positionals[0]
    for prefix in ("datasets/", "models/"):
        if raw_repo_id.startswith(prefix):
            raw_repo_id = raw_repo_id[len(prefix) :]
            break
    repo_id = _validate_repo_id(raw_repo_id)
    # hf download org/model path/to/file 中的额外位置参数也是待下载文件。
    if len(positionals) > 1:
        include_values = values["include"]
        assert isinstance(include_values, list)
        include_values.extend(positionals[1:])

    return ModelRequest(
        repo_id=repo_id,
        repo_type=repo_type,
        revision=values.get("revision") if isinstance(values.get("revision"), str) else None,  # type: ignore[arg-type]
        local_dir=values.get("local_dir") if isinstance(values.get("local_dir"), str) else None,
        cache_dir=values.get("cache_dir") if isinstance(values.get("cache_dir"), str) else None,
        max_workers=values.get("max_workers") if isinstance(values.get("max_workers"), int) else None,
        include=tuple(values["include"]),  # type: ignore[arg-type]
        exclude=tuple(values["exclude"]),  # type: ignore[arg-type]
        force_download=bool(values.get("force_download", False)),
        preferred_endpoint=preferred_endpoint,
    )


def parse_model_input(raw: str) -> ModelRequest:
    if not isinstance(raw, str) or not raw.strip():
        raise SimpleDownloadError("请输入模型链接、org/model 或 hf download 命令。")

    # 允许用户粘贴带反斜杠换行的一整段命令。
    text = re.sub(r"\\\r?\n", " ", raw).strip()
    first_line = text.splitlines()[0].strip()
    if not first_line:
        raise SimpleDownloadError("请输入模型链接、org/model 或 hf download 命令。")

    # org/hf、org/huggingface-cli 本身也是合法模型 ID，不能因为最后一段像
    # CLI 命令名就进入命令解析器。
    if _MODEL_ID_RE.fullmatch(first_line):
        return ModelRequest(repo_id=_validate_repo_id(first_line))

    if first_line.startswith("hf://"):
        return _parse_hf_uri(first_line)

    if first_line.startswith(("http://", "https://")):
        return _parse_web_url(first_line)

    try:
        return _parse_command(first_line)
    except SimpleDownloadError as command_error:
        # 没有命令特征时，再按裸 org/model 处理；有明确 hf 命令但参数错误则直接报错。
        if "hf 或 huggingface-cli" not in str(command_error):
            raise

    raise SimpleDownloadError(
        "无法识别输入。请粘贴 https://huggingface.co/org/model 链接、org/model 或 hf download 命令。"
    )


def _parse_hf_uri(text: str) -> ModelRequest:
    """解析 hf://org/model 和 hf://datasets/org/data 形式。"""
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise SimpleDownloadError("hf:// 链接格式不正确，请重新复制。") from exc
    segments = [unquote(part) for part in parts.path.split("/") if part]
    host = unquote(parts.netloc)
    repo_type = "model"
    if host in {"datasets", "models"} and len(segments) >= 2:
        kind = host
        repo_id = f"{segments.pop(0)}/{segments.pop(0)}"
        repo_type = "dataset" if kind == "datasets" else "model"
    elif host and segments:
        repo_id = f"{host}/{segments.pop(0)}"
    else:
        repo_id = ""
    if not repo_id or segments:
        raise SimpleDownloadError("hf:// 链接应类似 hf://org/model 或 hf://datasets/org/data。")
    return ModelRequest(repo_id=_validate_repo_id(repo_id), repo_type=repo_type)


@dataclass(frozen=True, slots=True)
class RemoteFile:
    path: str
    size: int
    size_known: bool = True


@dataclass(frozen=True, slots=True)
class RepoPlan:
    request: ModelRequest
    endpoint: str
    files: tuple[RemoteFile, ...]

    @property
    def total_bytes(self) -> int:
        return sum(item.size for item in self.files if item.size_known)

    @property
    def unknown_size_files(self) -> tuple[str, ...]:
        return tuple(item.path for item in self.files if not item.size_known)


@dataclass(frozen=True, slots=True)
class SpaceReport:
    total_bytes: int
    existing_bytes: int
    remaining_bytes: int
    safety_bytes: int
    required_bytes: int
    available_bytes: int
    enough: bool
    checked_path: Path
    unknown_size_files: tuple[str, ...] = ()


def candidate_endpoints(request: ModelRequest) -> tuple[str, ...]:
    candidates: list[str] = []
    if request.preferred_endpoint:
        candidates.append(_endpoint_origin(request.preferred_endpoint))
    configured = os.environ.get("HF_ENDPOINT", "").strip()
    if configured:
        candidates.append(_endpoint_origin(configured))
    candidates.extend([OFFICIAL_ENDPOINT, MIRROR_ENDPOINT])
    return tuple(dict.fromkeys(candidates))


def resolve_hf_token(endpoint: str) -> str | None:
    if endpoint.rstrip("/") != OFFICIAL_ENDPOINT:
        return None
    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    if token:
        return token.strip() or None
    hf_home = os.environ.get("HF_HOME", "").strip()
    token_file = Path(hf_home).expanduser() / "token" if hf_home else Path.home() / ".cache" / "huggingface" / "token"
    try:
        token = token_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def _open_json_url(url: str, *, timeout: float, headers: dict[str, str]):
    return urlopen(Request(url, headers=headers), timeout=timeout)


def _endpoint_origin(value: str) -> str:
    try:
        parts = urlsplit(value.strip())
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError as exc:
        raise SimpleDownloadError("HF_ENDPOINT 或链接中的下载来源格式不正确。") from exc
    if parts.scheme not in {"http", "https"} or not host:
        raise SimpleDownloadError("下载来源必须是完整的 http(s) 地址，例如 https://huggingface.co。")
    if parts.username is not None or parts.password is not None:
        raise SimpleDownloadError("下载来源地址不能包含用户名或密码。")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if (parts.scheme == "https" and port == 443) or (parts.scheme == "http" and port == 80):
        port = None
    netloc = host if port is None else f"{host}:{port}"
    return f"{parts.scheme}://{netloc}"


def _next_page_url(response, current_url: str, endpoint: str) -> str | None:
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    link_header = headers.get("Link")
    if not link_header:
        return None
    for item in link_header.split(","):
        if 'rel="next"' not in item:
            continue
        start = item.find("<")
        end = item.find(">", start + 1)
        if start < 0 or end < 0:
            continue
        next_url = urljoin(current_url, item[start + 1 : end])
        if _endpoint_origin(next_url) != endpoint:
            raise SimpleDownloadError("模型清单翻页地址离开了当前下载来源，已停止以保护 token。")
        return next_url
    return None


def _matches_hf_pattern(path: str, patterns: tuple[str, ...]) -> bool:
    """与 huggingface_hub 的 fnmatchcase 行为保持一致（* 可跨目录）。"""
    normalized_path = path.replace("\\", "/")
    for raw_pattern in patterns:
        pattern = raw_pattern.replace("\\", "/")
        if pattern.endswith("/"):
            pattern += "*"
        if fnmatchcase(normalized_path, pattern):
            return True
    return False


def fetch_repo_plan(
    request: ModelRequest,
    *,
    endpoints: list[str] | tuple[str, ...] | None = None,
    opener=_open_json_url,
    timeout: float = 10.0,
    token_provider=resolve_hf_token,
) -> RepoPlan:
    endpoints = tuple(endpoints or candidate_endpoints(request))
    api_kind = "models" if request.repo_type == "model" else "datasets"
    revision = quote(request.revision or "main", safe="")
    repo_id = quote(request.repo_id, safe="/")
    last_error: Exception | None = None
    saw_auth_error = False
    saw_not_found = False

    for raw_endpoint in endpoints:
        endpoint = _endpoint_origin(raw_endpoint)
        url = (
            f"{endpoint}/api/{api_kind}/{repo_id}/tree/{revision}"
            "?recursive=true&expand=true"
        )
        files_by_path: dict[str, RemoteFile] = {}
        invalid_payload = False
        try:
            while url:
                headers = {"User-Agent": "hf-downloader-simple/0.1"}
                token = token_provider(endpoint)
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                with opener(url, timeout=timeout, headers=headers) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                    next_url = _next_page_url(response, url, endpoint)

                if not isinstance(payload, list):
                    last_error = SimpleDownloadError("模型清单返回格式不正确。")
                    invalid_payload = True
                    break

                for item in payload:
                    if not isinstance(item, dict) or item.get("type") != "file":
                        continue
                    path = item.get("path")
                    if not isinstance(path, str) or not path:
                        continue
                    relative = PurePosixPath(path)
                    if relative.is_absolute() or ".." in relative.parts:
                        raise SimpleDownloadError(f"模型清单包含不安全路径：{path}")
                    size = item.get("size")
                    size_known = isinstance(size, int) and size >= 0
                    if not size_known:
                        lfs = item.get("lfs")
                        if isinstance(lfs, dict) and isinstance(lfs.get("size"), int):
                            size = lfs["size"]
                            size_known = True
                    files_by_path[path] = RemoteFile(
                        path=path,
                        size=int(size or 0),
                        size_known=size_known,
                    )
                url = next_url
        except HTTPError as exc:
            if exc.code in {401, 403}:
                saw_auth_error = True
            elif exc.code == 404:
                saw_not_found = True
            last_error = exc
            exc.close()
            continue
        except (URLError, TimeoutError, OSError, UnicodeError, json.JSONDecodeError) as exc:
            last_error = exc
            continue

        if invalid_payload:
            continue

        all_files = tuple(files_by_path.values())
        files = tuple(
            item
            for item in all_files
            if not (request.exclude and _matches_hf_pattern(item.path, request.exclude))
            and (not request.include or _matches_hf_pattern(item.path, request.include))
        )
        return RepoPlan(request=request, endpoint=endpoint, files=tuple(files))

    if saw_auth_error:
        raise SimpleDownloadError(
            "该模型需要授权，或当前登录 token 没有权限。"
            "请先在终端运行 hf auth login 并确认已接受模型页面的使用条款，然后重试。"
        ) from last_error
    if saw_not_found:
        raise SimpleDownloadError(
            "没有找到这个模型、数据集或指定版本。请检查 org/model、链接和 revision 是否正确；"
            "如果是私有仓库，请先运行 hf auth login。"
        ) from last_error
    raise SimpleDownloadError(
        "暂时无法获取模型文件清单。请检查网络、代理或镜像状态；也可以稍后在本窗口直接重试。"
    ) from last_error


def safe_relative_path(root: Path, repo_path: str) -> Path:
    relative = PurePosixPath(repo_path)
    if relative.is_absolute() or ".." in relative.parts:
        raise SimpleDownloadError(f"模型清单包含不安全路径：{repo_path}")
    return root.joinpath(*relative.parts)


def nearest_existing_ancestor(path: Path) -> Path:
    candidate = path
    while not candidate.exists():
        if candidate.parent == candidate:
            return Path.cwd()
        candidate = candidate.parent
    return candidate


def find_missing_volume(
    destination: Path,
    *,
    system: str | None = None,
    volumes_root: Path = Path("/Volumes"),
) -> Path | None:
    """发现 macOS 外置卷未挂载，避免把 /Volumes/X 误建到系统盘。"""
    platform_name = sys.platform if system is None else system
    if platform_name == "Darwin":
        parts = destination.absolute().parts
        if len(parts) >= 3 and parts[:2] == ("/", "Volumes"):
            volume = volumes_root / parts[2]
            if not volume.exists():
                return volume
    elif platform_name == "Windows" and destination.drive:
        drive_root = Path(destination.drive + os.sep)
        if not drive_root.exists():
            return drive_root
    return None


def ensure_writable_directory(destination: Path) -> None:
    try:
        destination.mkdir(parents=True, exist_ok=True)
        fd, probe_name = tempfile.mkstemp(prefix=".hf-write-check-", dir=destination)
        os.close(fd)
        try:
            Path(probe_name).unlink()
        except OSError:
            pass
    except OSError as exc:
        raise SimpleDownloadError(
            f"无法写入保存目录：{destination}。请检查外接硬盘是否已连接、文件夹是否存在，"
            "或更换一个有写入权限的位置。"
        ) from exc


def estimate_existing_bytes(destination: Path, files: tuple[RemoteFile, ...]) -> int:
    existing = 0
    for item in files:
        target = safe_relative_path(destination, item.path)
        try:
            st = target.stat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            if item.size_known:
                existing += min(st.st_size, item.size)
            else:
                existing += st.st_size
    return existing


def check_disk_space(
    destination: Path,
    files: tuple[RemoteFile, ...],
    *,
    usage=shutil.disk_usage,
) -> SpaceReport:
    total = sum(item.size for item in files if item.size_known)
    unknown = tuple(item.path for item in files if not item.size_known)
    existing = estimate_existing_bytes(destination, files)
    remaining = max(0, total - existing)
    safety = math.ceil(remaining * 0.10) if remaining > 0 else 0
    required = remaining + safety
    checked_path = nearest_existing_ancestor(destination)
    available = int(usage(checked_path).free)
    return SpaceReport(
        total_bytes=total,
        existing_bytes=existing,
        remaining_bytes=remaining,
        safety_bytes=safety,
        required_bytes=required,
        available_bytes=available,
        enough=available >= required,
        checked_path=checked_path,
        unknown_size_files=unknown,
    )


def find_hf_executable(
    *,
    env: dict[str, str] | None = None,
    which=shutil.which,
    candidates: tuple[str | Path, ...] | None = None,
) -> str:
    environment = dict(os.environ if env is None else env)
    possible: list[Path] = []
    configured = environment.get("HF_DOWNLOADER_HF_BIN")
    if configured:
        possible.append(Path(configured).expanduser())

    found = which("hf", path=environment.get("PATH"))
    if found:
        possible.append(Path(found))

    if candidates is None:
        home = Path.home()
        candidates = (
            home / ".local" / "bin" / "hf",
            home / ".hf-cli" / "venv" / "bin" / "hf",
            Path("/opt/homebrew/bin/hf"),
            Path("/usr/local/bin/hf"),
        )
    possible.extend(Path(item) for item in candidates)

    for candidate in possible:
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        except OSError:
            continue
    raise SimpleDownloadError(
        "没有找到官方 hf 命令。请先安装 huggingface-hub 的 hf 命令，或设置 HF_DOWNLOADER_HF_BIN。"
    )


def build_download_argv(
    hf_bin: str,
    request: ModelRequest,
    destination: Path,
    *,
    workers: int = 8,
) -> list[str]:
    argv = [
        hf_bin,
        "download",
        request.repo_id,
        "--repo-type",
        request.repo_type,
    ]
    if request.revision:
        argv.extend(["--revision", request.revision])
    argv.extend(["--local-dir", str(destination)])
    argv.extend(["--max-workers", str(request.max_workers or workers)])
    for pattern in request.include:
        argv.extend(["--include", pattern])
    for pattern in request.exclude:
        argv.extend(["--exclude", pattern])
    if request.force_download:
        argv.append("--force-download")
    return argv


def build_download_env(
    endpoint: str,
    destination: Path,
    *,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["HF_ENDPOINT"] = endpoint
    env["HF_XET_CACHE"] = str(destination / ".cache" / "huggingface" / "xet")
    env["PYTHONUNBUFFERED"] = "1"
    if endpoint.rstrip("/") != OFFICIAL_ENDPOINT:
        env["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
        env.pop("HF_TOKEN", None)
        env.pop("HUGGING_FACE_HUB_TOKEN", None)
    return env


@dataclass(frozen=True, slots=True)
class ProgressSnapshot:
    final_bytes: int
    incomplete_bytes: int
    downloaded_bytes: int
    total_bytes: int
    completed_files: int
    total_files: int
    percent: float
    elapsed_seconds: float
    sampled_at: float
    speed_bytes_per_second: float | None = None
    eta_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class VerificationReport:
    total_files: int
    ok_files: int
    missing: tuple[str, ...] = ()
    size_mismatches: tuple[tuple[str, int, int], ...] = ()
    unverified_files: tuple[str, ...] = ()

    @property
    def success(self) -> bool:
        return not self.missing and not self.size_mismatches and self.ok_files == self.total_files


def scan_incomplete_bytes(destination: Path) -> int:
    download_dir = destination / ".cache" / "huggingface" / "download"
    if not download_dir.is_dir():
        return 0

    total = 0
    for root, _dirs, files in os.walk(download_dir):
        for name in files:
            if name.startswith("._") or not name.endswith(".incomplete"):
                continue
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


def scan_xet_cache_bytes(destination: Path) -> int:
    xet_dir = destination / ".cache" / "huggingface" / "xet"
    if not xet_dir.is_dir():
        return 0

    total = 0
    for root, _dirs, files in os.walk(xet_dir):
        root_path = Path(root)
        try:
            relative_root = root_path.relative_to(xet_dir)
        except ValueError:
            continue
        if relative_root.parts and relative_root.parts[0] == "logs":
            continue
        for name in files:
            if name.startswith("._") or name.endswith(".log"):
                continue
            try:
                total += (root_path / name).stat().st_size
            except OSError:
                continue
    return total


def measure_progress(
    destination: Path,
    files: tuple[RemoteFile, ...],
    *,
    previous: ProgressSnapshot | None = None,
    now: float | None = None,
    started_at: float | None = None,
) -> ProgressSnapshot:
    current_time = time.monotonic() if now is None else now
    start_time = current_time if started_at is None else started_at
    total_bytes = sum(item.size for item in files if item.size_known)

    final_bytes = 0
    completed_files = 0
    for item in files:
        target = safe_relative_path(destination, item.path)
        try:
            st = target.stat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if item.size_known:
            final_bytes += min(st.st_size, item.size)
            if st.st_size >= item.size:
                completed_files += 1
        else:
            final_bytes += st.st_size

    raw_incomplete = scan_incomplete_bytes(destination)
    raw_xet = scan_xet_cache_bytes(destination)
    remaining_for_cache = max(0, total_bytes - final_bytes)
    incomplete_bytes = min(raw_incomplete, remaining_for_cache)
    # Xet 缓存块和 .incomplete 可能是同一批数据的不同落盘阶段，取较大值避免重复累计。
    active_cache_bytes = min(remaining_for_cache, max(raw_incomplete, raw_xet))
    downloaded_bytes = min(total_bytes, final_bytes + active_cache_bytes) if total_bytes else final_bytes
    percent = round(100.0 * downloaded_bytes / total_bytes, 1) if total_bytes else 0.0

    speed: float | None = None
    eta: float | None = None
    if previous is not None:
        elapsed_sample = current_time - previous.sampled_at
        if elapsed_sample > 0:
            speed = max(0.0, (downloaded_bytes - previous.downloaded_bytes) / elapsed_sample)
            remaining = max(0, total_bytes - downloaded_bytes)
            if speed > 0:
                eta = remaining / speed

    return ProgressSnapshot(
        final_bytes=final_bytes,
        incomplete_bytes=incomplete_bytes,
        downloaded_bytes=downloaded_bytes,
        total_bytes=total_bytes,
        completed_files=completed_files,
        total_files=len(files),
        percent=percent,
        elapsed_seconds=max(0.0, current_time - start_time),
        sampled_at=current_time,
        speed_bytes_per_second=speed,
        eta_seconds=eta,
    )


def format_bytes(value: int | float) -> str:
    value = float(value)
    if value < 1024:
        return f"{int(value)} B"
    units = ("KiB", "MiB", "GiB", "TiB", "PiB")
    for unit in units:
        value /= 1024
        if value < 1024 or unit == units[-1]:
            return f"{value:.2f} {unit}"
    return f"{value:.2f} PiB"


def format_duration(seconds: int | float | None) -> str:
    if seconds is None:
        return "未知"
    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}时{minutes:02d}分"
    if minutes:
        return f"{minutes}分{secs:02d}秒"
    return f"{secs}秒"


def verify_download(destination: Path, files: tuple[RemoteFile, ...]) -> VerificationReport:
    missing: list[str] = []
    mismatches: list[tuple[str, int, int]] = []
    unverified: list[str] = []
    ok_files = 0

    for item in files:
        target = safe_relative_path(destination, item.path)
        try:
            st = target.stat()
        except OSError:
            missing.append(item.path)
            continue
        if not stat.S_ISREG(st.st_mode):
            missing.append(item.path)
            continue
        if item.size_known and st.st_size != item.size:
            mismatches.append((item.path, st.st_size, item.size))
            continue
        ok_files += 1
        if not item.size_known:
            unverified.append(item.path)

    return VerificationReport(
        total_files=len(files),
        ok_files=ok_files,
        missing=tuple(missing),
        size_mismatches=tuple(mismatches),
        unverified_files=tuple(unverified),
    )


def format_progress_line(snapshot: ProgressSnapshot) -> str:
    if snapshot.speed_bytes_per_second is None:
        speed_text = "计算中"
    else:
        speed_text = f"{format_bytes(snapshot.speed_bytes_per_second)}/s"
    if snapshot.eta_seconds is None or snapshot.speed_bytes_per_second in (None, 0):
        eta_text = "计算中"
    else:
        eta_text = format_duration(snapshot.eta_seconds)
    if snapshot.total_bytes == 0:
        progress_text = f"已下载 {format_bytes(snapshot.downloaded_bytes)}（文件大小未知）"
    else:
        progress_text = (
            f"进度 {snapshot.percent:5.1f}% | "
            f"{format_bytes(snapshot.downloaded_bytes)}/{format_bytes(snapshot.total_bytes)}"
        )
    return (
        f"{progress_text} | 文件 {snapshot.completed_files}/{snapshot.total_files} | "
        f"速度 {speed_text} | 预计剩余 {eta_text} | 已用 {format_duration(snapshot.elapsed_seconds)}"
    )


def normalize_interrupt_code(exit_code: int | None) -> int:
    if exit_code in {130, 143, -2, -15}:
        return 130
    return int(exit_code if exit_code is not None else 1)


AUTH_ERROR_MARKERS = (
    "requires approval",
    "gated",
    "unauthorized",
    "forbidden",
    "invalid token",
    "authentication failed",
    "401",
    "403",
)


def classify_download_log(log_text: str) -> str | None:
    text = log_text.lower()
    if any(marker in text for marker in AUTH_ERROR_MARKERS):
        return "auth"
    if "429" in text or "too many requests" in text or "rate limit" in text:
        return "rate_limit"
    if any(marker in text for marker in ("no space left", "enospc", "disk full", "quota exceeded")):
        return "disk"
    if any(marker in text for marker in ("timed out", "timeout", "connection", "network", "temporary failure")):
        return "network"
    return None


def diagnose_download_log(
    log_text: str,
    *,
    endpoint: str | None = None,
    repo_id: str | None = None,
) -> str:
    kind = classify_download_log(log_text)
    if kind == "auth":
        model_url = f"https://huggingface.co/{repo_id}" if repo_id else "https://huggingface.co/<org>/<model>"
        lines = [
            "这是模型访问授权或登录权限问题，不是磁盘或断点续传故障。",
            f"1. 用浏览器打开 {model_url}，登录下载所用的 Hugging Face 账号；"
            "如果页面显示许可或访问申请，请先同意条款（如需人工审批，则等待通过）。",
            "2. 在能访问 Hugging Face 的终端运行 hf auth login，确认使用同一账号，"
            "或重新配置具有 Read 权限的 token；可用 hf auth whoami 检查当前账号。",
        ]
        if endpoint and endpoint.rstrip("/") != OFFICIAL_ENDPOINT:
            lines.append(
                "3. 当前使用的是非官方镜像；程序不会向镜像发送 HF token。"
                "gated/私有模型请改用官方源：为 huggingface.co 配置可用代理或 VPN，"
                "并在启动前执行 unset HF_ENDPOINT，然后重新运行。"
            )
        else:
            lines.append("3. 授权生效后重新运行并使用相同保存位置即可续传；权限未变化时反复输入 r 没有作用。")
        return "\n".join(lines)
    if kind == "rate_limit":
        return "下载来源当前限流。请等待几分钟后重试，或切换网络/镜像后重试。"
    if kind == "disk":
        return "磁盘空间或配额不足。请清理空间或更换保存位置后重试。"
    if kind == "network":
        return "网络连接不稳定或被代理/防火墙拦截。请检查网络和代理后重试；已完成的缓存可以续传。"
    return "请查看上方最后几行原始错误；若无法判断，可保留日志并寻求技术支持。"


def _emit_download_failure_log(
    log_path: Path,
    output=print,
    *,
    endpoint: str | None = None,
    repo_id: str | None = None,
) -> str | None:
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    log_text = "\n".join(lines[-80:])
    if lines:
        output("\n官方工具最后输出：")
        for line in lines[-20:]:
            if line.strip():
                output("  " + _redact_error(line[-500:]))
        guidance = diagnose_download_log(log_text, endpoint=endpoint, repo_id=repo_id)
        for guidance_line in guidance.splitlines():
            output(guidance_line)
    output(f"完整下载日志：{log_path}")
    return classify_download_log(log_text)


class DownloadExitCode(int):
    """Integer process exit code with non-visible failure metadata for the wizard."""

    def __new__(cls, value: int, *, log_path: Path, failure_kind: str | None):
        instance = int.__new__(cls, value)
        instance.log_path = log_path
        instance.failure_kind = failure_kind
        return instance


def run_download_with_monitor(
    argv: list[str],
    env: dict[str, str],
    destination: Path,
    files: tuple[RemoteFile, ...],
    *,
    popen=subprocess.Popen,
    monitor_interval: float = 5.0,
    sleep=time.sleep,
    output=print,
) -> int:
    destination.mkdir(parents=True, exist_ok=True)
    log_dir = destination / ".hf-downloader" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_fd, log_name = tempfile.mkstemp(prefix=f"hf-{int(time.time())}-", suffix=".log", dir=log_dir)
    log_path = Path(log_name)
    log_handle = os.fdopen(log_fd, "w", encoding="utf-8")
    try:
        process = popen(
            argv,
            env=env,
            stdin=None,
            stdout=subprocess.DEVNULL,
            stderr=log_handle,
        )
    except Exception:
        log_handle.close()
        raise

    started_at = time.monotonic()
    previous: ProgressSnapshot | None = None
    last_print = float("-inf")
    try:
        try:
            while process.poll() is None:
                now = time.monotonic()
                if now - last_print >= monitor_interval:
                    snapshot = measure_progress(
                        destination,
                        files,
                        previous=previous,
                        now=now,
                        started_at=started_at,
                    )
                    output(format_progress_line(snapshot))
                    previous = snapshot
                    last_print = now
                sleep(0.2 if monitor_interval > 0 else 0.01)

            final_snapshot = measure_progress(
                destination,
                files,
                previous=previous,
                now=time.monotonic(),
                started_at=started_at,
            )
            output(format_progress_line(final_snapshot))
            return_code = int(process.returncode or 0)
            if return_code != 0:
                log_handle.flush()
                repo_id = argv[2] if len(argv) > 2 else None
                failure_kind = _emit_download_failure_log(
                    log_path,
                    output,
                    endpoint=env.get("HF_ENDPOINT"),
                    repo_id=repo_id,
                )
                return DownloadExitCode(return_code, log_path=log_path, failure_kind=failure_kind)
            return return_code
        except KeyboardInterrupt:
            output("\n收到中断，正在停止官方下载进程；已下载的缓存会保留。")
            process.terminate()
            try:
                try:
                    return_code = process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    return_code = process.wait()
            except KeyboardInterrupt:
                output("再次收到中断，正在强制停止下载进程。")
                process.kill()
                process.wait()
                return_code = 130
            output("已停止。再次运行相同模型和保存位置即可继续或补齐。")
            return normalize_interrupt_code(return_code)
    finally:
        log_handle.close()


def install_hf_cli(program_dir: str | Path, *, output=print) -> str:
    """把官方 CLI 安装到项目内独立虚拟环境，避免污染用户的全局 Python。"""
    venv_dir = Path(program_dir) / ".hf-cli"
    venv_python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    hf_bin = venv_dir / ("Scripts/hf.exe" if os.name == "nt" else "bin/hf")

    if not hf_bin.is_file():
        output("正在准备独立的下载环境，只需安装一次，通常需要 1–3 分钟...")
        result = subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=False)
        if result.returncode != 0 or not venv_python.is_file():
            raise SimpleDownloadError("无法创建独立 Python 环境。")
        result = subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--upgrade", "huggingface_hub[cli]"],
            check=False,
        )
        if result.returncode != 0:
            raise SimpleDownloadError("官方 hf 下载工具安装失败，可能是网络或 pip 不可用。")

    if not hf_bin.is_file():
        raise SimpleDownloadError("安装结束后仍未找到 hf 可执行文件。")
    return str(hf_bin)


def _read_line(input_fn, prompt: str) -> str | None:
    try:
        return input_fn(prompt)
    except (EOFError, StopIteration):
        return None


def run_wizard(
    program_dir: str | Path,
    *,
    input_fn=input,
    output=print,
    plan_provider=fetch_repo_plan,
    space_checker=check_disk_space,
    hf_finder=find_hf_executable,
    argv_builder=build_download_argv,
    env_builder=build_download_env,
    runner=run_download_with_monitor,
    verifier=verify_download,
    hf_installer=install_hf_cli,
    preset_model: str | None = None,
    preset_destination: str | None = None,
    yes: bool = False,
    allow_unknown_size: bool = False,
) -> int:
    paste_hint = "macOS 按 Command+V；Windows/Linux 按 Ctrl+V"
    output("=" * 72)
    output("Hugging Face 模型 / 数据集简易下载器")
    output("=" * 72)
    output("只需两步：① 复制并粘贴模型链接或 ID；② 选择保存位置。")
    output(f"粘贴方法：{paste_hint}，然后按回车。")
    output("下载中保持窗口打开；按 Ctrl+C 可暂停，之后用相同模型和位置续传。")
    output("=" * 72)

    if preset_model is not None:
        request = parse_model_input(preset_model)
    else:
        while True:
            output("\n第 1 步 / 共 2 步：粘贴模型链接、org/model 或 hf download 命令")
            output("示例：https://huggingface.co/org/model 或 org/model")
            raw_model = _read_line(input_fn, "模型内容 > ")
            if raw_model is None:
                output("\n已取消。重新运行 python3 download_model.py 即可再次开始。")
                return 130
            try:
                request = parse_model_input(raw_model)
                break
            except SimpleDownloadError as exc:
                output(f"没有识别成功：{exc}")
                output("请复制完整链接或 org/model 后重试；也可以按 Ctrl+C 退出。")

    output(f"已识别：{request.repo_id}（{'数据集' if request.repo_type == 'dataset' else '模型'}）")
    model_name = model_folder_name(request)
    default_path = resolve_destination("", program_dir, request)

    raw_destination = preset_destination
    destination_is_preset = raw_destination is not None
    if yes and raw_destination is None:
        raw_destination = ""
        destination_is_preset = True
    while True:
        if not destination_is_preset:
            output("\n第 2 步 / 共 2 步：选择保存位置")
            output(f"直接回车使用：{default_path}")
            output("也可以粘贴或拖入一个【上级文件夹】，程序会自动创建模型子文件夹。")
            output(f"不需要手动创建 {model_name} 文件夹。")
            output(f"若拖入的文件夹本身名为 {model_name}，则直接使用，不会重复嵌套。")
            raw_destination = _read_line(input_fn, "保存位置（回车用默认目录）> ")
            if raw_destination is None:
                output("\n已取消。")
                return 130
        destination_is_preset = False
        destination = resolve_destination(raw_destination, program_dir, request)

        missing_volume = find_missing_volume(destination)
        if missing_volume is not None:
            output(f"\n保存位置所在磁盘可能未连接：{missing_volume}")
            output("请先连接硬盘；也可以改选其他文件夹。不要把 /Volumes 下的空路径误当成已连接的外接盘。")
            if yes:
                return 4
            answer = _read_line(input_fn, "回车重新选择位置，输入 q 退出 > ")
            if answer is None or answer.strip().lower() == "q":
                return 4
            continue

        output(f"模型文件夹：{destination}")
        reselect_destination = False

        while True:
            output("\n正在获取文件清单和大小；官方源较慢时会自动尝试镜像，请稍候...")
            try:
                plan = plan_provider(request)
                report = space_checker(destination, plan.files)
            except (SimpleDownloadError, OSError) as exc:
                output(f"\n获取下载信息失败：{exc}")
                if yes:
                    return 5
                answer = _read_line(input_fn, "回车重试，d 更换保存位置，q 退出 > ")
                if answer is None:
                    return 130
                choice = (answer or "").strip().lower()
                if choice == "q":
                    return 1
                if choice == "d":
                    reselect_destination = True
                    break
                continue

            output("\n下载前检查")
            output(f"  仓库：{plan.request.repo_id}（{plan.request.repo_type}）")
            if plan.request.revision:
                output(f"  版本：{plan.request.revision}")
            output(f"  来源：{plan.endpoint}")
            output(f"  选中文件：{len(plan.files)} 个")
            size_label = "已知文件总大小" if report.unknown_size_files else "模型总大小"
            output(f"  {size_label}：{format_bytes(report.total_bytes)}")
            output(f"  已有正式文件：{format_bytes(report.existing_bytes)}")
            output(f"  预计还需下载：{format_bytes(report.remaining_bytes)}")
            output(f"  建议预留空间（含 10% 余量）：{format_bytes(report.required_bytes)}")
            output(f"  所在磁盘可用：{format_bytes(report.available_bytes)}（{report.checked_path}）")

            if not plan.files:
                output("\n没有选中任何文件。可能是 include/exclude 规则不匹配，或这是一个空仓库。")
                output("请检查官方命令中的文件筛选参数后重新粘贴。")
                return 2

            if report.unknown_size_files:
                output(f"  注意：{len(report.unknown_size_files)} 个文件大小未知，以上空间估算不包含它们。")
                for path in report.unknown_size_files[:5]:
                    output(f"    - {path}")

            if not report.enough:
                output("\n【磁盘空间可能不足，暂不开始】")
                output(
                    f"已知文件还需约 {format_bytes(report.required_bytes)}（含缓存和安全余量），"
                    f"当前只有 {format_bytes(report.available_bytes)} 可用。"
                )
                if yes:
                    return 4
                answer = _read_line(input_fn, "回车更换位置，r 重新检查，q 退出 > ")
                if answer is None:
                    return 4
                choice = (answer or "").strip().lower()
                if choice == "q":
                    return 4
                if choice == "r":
                    continue
                reselect_destination = True
                break

            if report.unknown_size_files and not allow_unknown_size:
                output("无法保证未知大小文件不会耗尽磁盘。继续前请确认磁盘还有充足空间。")
                if yes:
                    return 4
                answer = _read_line(input_fn, "确认继续请输入 y；直接回车更换位置；q 退出 > ")
                if answer is None:
                    return 130
                choice = (answer or "").strip().lower()
                if choice == "q":
                    return 4
                if choice != "y":
                    reselect_destination = True
                    break

            try:
                ensure_writable_directory(destination)
            except SimpleDownloadError as exc:
                output(f"\n{exc}")
                if yes:
                    return 4
                answer = _read_line(input_fn, "回车更换位置，q 退出 > ")
                if answer is None:
                    return 4
                if (answer or "").strip().lower() == "q":
                    return 4
                reselect_destination = True
                break
            break

        if reselect_destination:
            continue
        break

    try:
        hf_bin = hf_finder()
    except SimpleDownloadError:
        hf_bin = None
        local_hf = Path(program_dir) / ".hf-cli" / ("Scripts/hf.exe" if os.name == "nt" else "bin/hf")
        try:
            if local_hf.is_file() and os.access(local_hf, os.X_OK):
                hf_bin = str(local_hf)
        except OSError:
            pass
    if hf_bin is None:
        output("\n首次使用需要官方 hf 下载工具；程序可以把它安装到项目内的独立环境，不影响系统 Python。")
        if not yes:
            answer = _read_line(input_fn, "现在自动安装？直接回车=安装，n=退出 > ")
            if answer is None:
                return 1
            choice = (answer or "").strip().lower()
            if choice in {"", "y", "yes"}:
                try:
                    hf_bin = hf_installer(program_dir, output=output)
                except (SimpleDownloadError, OSError, subprocess.SubprocessError) as exc:
                    output(f"自动安装未完成：{exc}")
        if hf_bin is None:
            output("也可以手动执行下面的命令，然后重新运行本程序：")
            output('  python3 -m pip install -U "huggingface_hub[cli]"')
            output("若已安装但仍找不到，请设置 HF_DOWNLOADER_HF_BIN 为 hf 的完整路径。")
            return 1

    argv = argv_builder(hf_bin, plan.request, destination)
    env = env_builder(plan.endpoint, destination)
    output("\n官方下载命令（不会显示或发送镜像 token）：")
    output("  " + shlex.join(argv))

    if not yes:
        answer = _read_line(input_fn, "\n按回车开始下载；输入 q 取消 > ")
        if answer is None or answer.strip().lower() == "q":
            output("已取消，尚未开始下载。")
            return 130 if answer is None else 0

    output("\n开始下载。每 5 秒刷新进度；网络波动时官方工具会自动重试，请不要关闭窗口。")
    output("如果看到英文警告，先不要操作；下载命令结束后，程序会给出中文结果。")

    while True:
        runner_result = runner(argv, env, destination, plan.files)
        exit_code = normalize_interrupt_code(runner_result)
        if exit_code == 130:
            output("\n已暂停。重新运行本程序，并选择同一个模型和保存位置即可续传。")
            return 130
        if exit_code != 0:
            output(f"\n下载未完成，官方工具退出码：{exit_code}。已下载的缓存通常会保留。")
            if getattr(runner_result, "failure_kind", None) == "auth":
                output("\n访问权限尚未满足。请先完成上面的网页授权和登录，再重新运行；不必继续重试本次下载。")
                return exit_code if 0 <= exit_code <= 255 else 1
            if yes:
                return exit_code if 0 <= exit_code <= 255 else 1
            answer = _read_line(input_fn, "输入 r 后回车立即重试；直接回车退出 > ")
            if answer is None:
                return exit_code if 0 <= exit_code <= 255 else 1
            if (answer or "").strip().lower() == "r":
                continue
            output("稍后重新运行本程序，填写相同模型和位置即可续传。")
            return exit_code if 0 <= exit_code <= 255 else 1

        output("\n下载进程已结束，正在核对文件数量和大小...")
        verification = verifier(destination, plan.files)
        if verification.success:
            output("\n" + "=" * 72)
            output("下载完成")
            output("=" * 72)
            output(f"文件检查：{verification.ok_files}/{verification.total_files} 个文件均已找到。")
            if verification.unverified_files:
                output(f"其中 {len(verification.unverified_files)} 个文件因清单缺少大小，只能确认存在，无法核对大小。")
            else:
                output("所有选中文件的大小均与清单一致。")
            output(f"保存位置：{destination}")
            if sys.platform == "darwin":
                output("在 Finder 中打开：")
                output(f"  open {shlex.quote(str(destination))}")
            elif os.name == "nt":
                output("在文件资源管理器中打开：")
                output(f"  explorer {shlex.quote(str(destination))}")
            else:
                output("在文件管理器中打开（如已安装 xdg-open）：")
                output(f"  xdg-open {shlex.quote(str(destination))}")
            output("说明：这里核对的是文件存在性和大小，不等同于 SHA256 内容校验。")
            if not yes:
                answer = _read_line(input_fn, "输入 o 后回车可直接打开文件夹；直接回车结束 > ")
                if answer is not None and answer.strip().lower() == "o":
                    if sys.platform == "darwin":
                        open_command = ["open", str(destination)]
                    elif os.name == "nt":
                        open_command = ["explorer", str(destination)]
                    else:
                        open_command = ["xdg-open", str(destination)]
                    try:
                        subprocess.run(open_command, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    except OSError:
                        output("未能自动打开，请复制上面的命令手动打开。")
            return 0

        output("\n本地文件核对未通过，可能是下载尚未完整落盘：")
        for path, actual, expected in verification.size_mismatches[:20]:
            output(f"  大小不符：{path}（实际 {actual}，预期 {expected}）")
        for path in verification.missing[:20]:
            output(f"  缺失：{path}")
        if len(verification.size_mismatches) + len(verification.missing) > 20:
            output("  其余异常文件未全部列出。")
        if yes:
            return 5
        answer = _read_line(input_fn, "输入 r 后回车重新补齐；直接回车退出 > ")
        if answer is None:
            return 5
        if (answer or "").strip().lower() == "r":
            continue
        output("请重新运行本程序并使用相同保存位置，官方工具会继续补齐。")
        return 5


def _build_main_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="download_model.py",
        description="Hugging Face 模型/数据集中文简易下载向导。不带参数运行即可交互下载。",
    )
    parser.add_argument("--model", "-m", help="预设模型链接、org/model 或 hf download 命令")
    parser.add_argument("--dest", "-d", help="预设保存位置；按向导规则视为模型上级文件夹")
    parser.add_argument("--yes", "-y", action="store_true", help="跳过开始下载确认（适合已确认过的自动化场景）")
    parser.add_argument(
        "--allow-unknown-size",
        action="store_true",
        help="清单缺少文件大小时仍允许下载；请自行确认磁盘空间",
    )
    parser.add_argument("--debug", action="store_true", help="出错时显示完整 Python 调试信息")
    parser.add_argument("--version", action="version", version="hf-downloader-simple 0.1.0")
    return parser


def main(
    program_dir: str | Path | None = None,
    argv: list[str] | tuple[str, ...] | None = None,
) -> int:
    # 兼容 main([...]) 的标准 argv 调用方式，同时保留旧的 main(program_dir)。
    if isinstance(program_dir, (list, tuple)) and argv is None:
        argv = program_dir
        program_dir = None
    try:
        args = _build_main_parser().parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        return int(exc.code if isinstance(exc.code, int) else 0)

    root = Path(program_dir).expanduser().resolve() if program_dir is not None else Path.cwd()
    try:
        return run_wizard(
            root,
            preset_model=args.model,
            preset_destination=args.dest,
            yes=args.yes,
            allow_unknown_size=args.allow_unknown_size,
        )
    except SimpleDownloadError as exc:
        print(f"\n无法继续：{_redact_error(str(exc))}")
        print("请按上面的提示调整后重试；也可以重新运行程序。")
        return 1
    except KeyboardInterrupt:
        print("\n已取消。")
        return 130
    except Exception as exc:
        if args.debug:
            raise
        print("\n程序遇到未预期的问题，已下载的文件通常不会丢失。")
        print(f"错误信息：{type(exc).__name__}: {_redact_error(str(exc))}")
        print("可重新运行；若仍失败，请使用 --debug 重现，并复制完整终端输出反馈。")
        return 1


def _redact_error(message: str) -> str:
    message = re.sub(r"hf_[A-Za-z0-9_-]{8,}", "hf_***", message)
    message = re.sub(r"(?i)(Bearer\s+)[^\s]+", r"\1***", message)
    return message
