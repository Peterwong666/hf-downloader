from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from hf_downloader.simple_downloader import (
    MIRROR_ENDPOINT,
    OFFICIAL_ENDPOINT,
    ModelRequest,
    RemoteFile,
    SimpleDownloadError,
    SpaceReport,
    VerificationReport,
    build_download_argv,
    build_download_env,
    check_disk_space,
    diagnose_download_log,
    fetch_repo_plan,
    find_hf_executable,
    format_bytes,
    format_duration,
    main,
    measure_progress,
    normalize_interrupt_code,
    parse_model_input,
    resolve_destination,
    run_download_with_monitor,
    run_wizard,
    verify_download,
)


def scripted_input(values: list[str]):
    answers = iter(values)

    def read(_prompt: str = "") -> str:
        return next(answers)

    return read


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "meta-models/Muse-Glimmer-1.5-30B",
            ModelRequest(repo_id="meta-models/Muse-Glimmer-1.5-30B"),
        ),
        (
            "https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B/tree/main?clone=true",
            ModelRequest(
                repo_id="meta-models/Muse-Glimmer-1.5-30B",
                revision="main",
                preferred_endpoint="https://huggingface.co",
            ),
        ),
        (
            "https://hf-mirror.com/meta-models/Muse-Glimmer-1.5-30B/tree/main",
            ModelRequest(
                repo_id="meta-models/Muse-Glimmer-1.5-30B",
                revision="main",
                preferred_endpoint="https://hf-mirror.com",
            ),
        ),
        (
            "hf download meta-models/Muse-Glimmer-1.5-30B",
            ModelRequest(repo_id="meta-models/Muse-Glimmer-1.5-30B"),
        ),
        (
            "/Users/<username>/.local/bin/hf download meta-models/Muse-Glimmer-1.5-30B "
            "--revision v1 --local-dir /tmp/model --max-workers 4",
            ModelRequest(
                repo_id="meta-models/Muse-Glimmer-1.5-30B",
                revision="v1",
                local_dir="/tmp/model",
                max_workers=4,
            ),
        ),
        (
            "HF_ENDPOINT=https://hf-mirror.com hf download datasets/org/data --repo-type dataset",
                ModelRequest(
                    repo_id="org/data",
                    repo_type="dataset",
                    preferred_endpoint="https://hf-mirror.com",
                ),
        ),
    ],
)
def test_parse_model_input_accepts_links_commands_and_ids(raw: str, expected: ModelRequest) -> None:
    assert parse_model_input(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "not a valid model id",
        "https://example.com/",
        "http://[bad",
        "hf download",
        "hf download org/model --unknown-option",
        "hf download org/model --dry-run",
        "org/model; rm -rf /",
        "org/model && curl evil",
    ],
)
def test_parse_model_input_rejects_ambiguous_or_unsafe_input(raw: str) -> None:
    with pytest.raises(SimpleDownloadError):
        parse_model_input(raw)


def test_blank_destination_defaults_to_models_directory_beside_program(tmp_path):
    request = ModelRequest(repo_id="meta-models/Muse-Glimmer-1.5-30B")

    destination = resolve_destination("", tmp_path / "program", request)

    assert destination == (tmp_path / "program" / "models" / "Muse-Glimmer-1.5-30B").resolve()


def test_command_local_dir_becomes_default_destination(tmp_path):
    request = ModelRequest(repo_id="org/model", local_dir=str(tmp_path / "from-command"))

    destination = resolve_destination("   ", tmp_path / "program", request)

    assert destination == (tmp_path / "from-command").resolve()


def test_entered_location_is_treated_as_parent_and_model_folder_is_appended(tmp_path):
    parent = tmp_path / "model"
    request = ModelRequest(repo_id="org/abc")

    destination = resolve_destination(str(parent), tmp_path / "program", request)

    assert destination == (parent / "abc").resolve()


def test_entered_model_named_folder_is_not_nested_again(tmp_path):
    model_folder = tmp_path / "downloads" / "abc"
    request = ModelRequest(repo_id="org/abc")

    destination = resolve_destination(str(model_folder), tmp_path / "program", request)

    assert destination == model_folder.resolve()


@pytest.mark.parametrize(
    ("raw", "relative_expected"),
    [
        ("~/Models/Muse", "home/Models/Muse"),
        ("/Volumes/Expansion/My\\ Models/Muse", "/Volumes/Expansion/My Models/Muse"),
        ("/Volumes/Expansion/a\\&b\\;c\\[d\\]/Muse", "/Volumes/Expansion/a&b;c[d]/Muse"),
        ('"/Volumes/Expansion/My Models/Muse"', "/Volumes/Expansion/My Models/Muse"),
    ],
)
def test_destination_supports_home_quotes_and_finder_escaped_spaces(
    tmp_path, monkeypatch, raw, relative_expected
):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    request = ModelRequest(repo_id="org/Muse")

    destination = resolve_destination(raw, tmp_path / "program", request)

    if relative_expected.startswith("home/"):
        assert destination == (home / relative_expected.removeprefix("home/")).resolve()
    else:
        assert destination == Path(relative_expected).resolve()


class _FakeResponse:
    def __init__(self, payload, headers=None):
        self._payload = payload
        self.headers = headers

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


def test_fetch_repo_plan_falls_back_from_official_to_mirror():
    request = ModelRequest(repo_id="org/model", revision="main")
    requested_urls: list[str] = []
    payload = [
        {"type": "file", "path": "config.json", "size": 10},
        {"type": "directory", "path": "weights"},
        {"type": "file", "path": "weights/model.safetensors", "size": 90},
    ]

    def opener(url, timeout=None, headers=None):
        requested_urls.append(url)
        if url.startswith(OFFICIAL_ENDPOINT):
            raise URLError("timed out")
        return _FakeResponse(payload)

    plan = fetch_repo_plan(
        request,
        endpoints=[OFFICIAL_ENDPOINT, MIRROR_ENDPOINT],
        opener=opener,
        timeout=3,
    )

    assert plan.endpoint == MIRROR_ENDPOINT
    assert plan.files == (
        RemoteFile(path="config.json", size=10),
        RemoteFile(path="weights/model.safetensors", size=90),
    )
    assert plan.total_bytes == 100
    assert requested_urls[0] == (
        "https://huggingface.co/api/models/org/model/tree/main?recursive=true&expand=true"
    )
    assert requested_urls[1].startswith(MIRROR_ENDPOINT)


def test_fetch_repo_plan_sends_authorization_only_to_official_endpoint():
    request = ModelRequest(repo_id="org/model")
    seen_headers: list[dict[str, str] | None] = []
    payload = [{"type": "file", "path": "config.json", "size": 10}]

    def opener(url, timeout=None, headers=None):
        seen_headers.append(headers)
        if url.startswith(OFFICIAL_ENDPOINT):
            raise URLError("timed out")
        return _FakeResponse(payload)

    fetch_repo_plan(
        request,
        endpoints=[OFFICIAL_ENDPOINT, MIRROR_ENDPOINT],
        opener=opener,
        token_provider=lambda endpoint: "secret-token" if endpoint == OFFICIAL_ENDPOINT else None,
    )

    assert seen_headers[0] is not None
    assert seen_headers[0]["Authorization"] == "Bearer secret-token"
    assert seen_headers[1] is not None
    assert "Authorization" not in seen_headers[1]


def test_fetch_repo_plan_mirror_auth_failure_tries_official_with_token():
    from urllib.error import HTTPError

    request = ModelRequest(repo_id="org/private")
    payload = [{"type": "file", "path": "config.json", "size": 10}]
    seen: list[tuple[str, str | None]] = []

    def opener(url, timeout=None, headers=None):
        authorization = headers.get("Authorization") if headers else None
        seen.append((url, authorization))
        if url.startswith(MIRROR_ENDPOINT):
            raise HTTPError(url, 401, "unauthorized", {}, None)
        return _FakeResponse(payload)

    plan = fetch_repo_plan(
        request,
        endpoints=[MIRROR_ENDPOINT, OFFICIAL_ENDPOINT],
        opener=opener,
        token_provider=lambda endpoint: "secret" if endpoint == OFFICIAL_ENDPOINT else None,
    )

    assert plan.endpoint == OFFICIAL_ENDPOINT
    assert seen[0][1] is None
    assert seen[1][1] == "Bearer secret"


def test_fetch_repo_plan_all_auth_failures_show_login_guidance():
    from urllib.error import HTTPError

    def opener(url, timeout=None, headers=None):
        raise HTTPError(url, 401, "unauthorized", {}, None)

    with pytest.raises(SimpleDownloadError, match="hf auth login"):
        fetch_repo_plan(
            ModelRequest(repo_id="org/private"),
            endpoints=[MIRROR_ENDPOINT, OFFICIAL_ENDPOINT],
            opener=opener,
        )


def test_fetch_repo_plan_follows_api_pagination_without_duplicate_paths():
    first_url = f"{OFFICIAL_ENDPOINT}/api/models/org/model/tree/main?recursive=true&expand=true"
    next_url = f"{OFFICIAL_ENDPOINT}/api/models/org/model/tree/main?recursive=true&expand=true&cursor=2"
    responses = {
        first_url: _FakeResponse(
            [{"type": "file", "path": "a.json", "size": 1}],
            headers={"Link": f'<{next_url}>; rel="next"'},
        ),
        next_url: _FakeResponse(
            [
                {"type": "file", "path": "b.json", "size": 2},
                {"type": "file", "path": "a.json", "size": 1},
            ]
        ),
    }

    plan = fetch_repo_plan(
        ModelRequest(repo_id="org/model"),
        endpoints=[OFFICIAL_ENDPOINT],
        opener=lambda url, **_kwargs: responses[url],
    )

    assert [item.path for item in plan.files] == ["a.json", "b.json"]


def test_fetch_repo_plan_applies_include_patterns_to_space_and_verification_plan():
    request = ModelRequest(repo_id="org/model", include=("*.json",))
    payload = [
        {"type": "file", "path": "config.json", "size": 10},
        {"type": "file", "path": "nested/tokenizer.json", "size": 20},
        {"type": "file", "path": "weights/model.safetensors", "size": 1000},
    ]

    plan = fetch_repo_plan(
        request,
        endpoints=[OFFICIAL_ENDPOINT],
        opener=lambda *_args, **_kwargs: _FakeResponse(payload),
    )

    # 官方 huggingface_hub 的 *.json 会跨目录匹配，不能套用旧 CLI 的单层 glob。
    assert plan.files == (RemoteFile("config.json", 10), RemoteFile("nested/tokenizer.json", 20))


def test_org_hf_and_huggingface_cli_are_valid_model_ids():
    assert parse_model_input("org/hf").repo_id == "org/hf"
    assert parse_model_input("org/huggingface-cli").repo_id == "org/huggingface-cli"


def test_check_disk_space_counts_existing_files_and_cache_safety_margin(tmp_path):
    destination = tmp_path / "model"
    destination.mkdir()
    (destination / "config.json").write_bytes(b"x" * 100)
    files = (
        RemoteFile("config.json", 100),
        RemoteFile("model.safetensors", 300),
    )

    report = check_disk_space(
        destination,
        files,
        usage=lambda path: SimpleNamespace(total=1_000, used=100, free=330),
    )

    assert report.total_bytes == 400
    assert report.existing_bytes == 100
    assert report.remaining_bytes == 300
    assert report.safety_bytes == 30
    assert report.required_bytes == 330
    assert report.available_bytes == 330
    assert report.enough is True


def test_find_hf_executable_prefers_configured_path(tmp_path):
    hf_bin = tmp_path / "custom-hf"
    hf_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    hf_bin.chmod(0o755)

    found = find_hf_executable(
        env={"HF_DOWNLOADER_HF_BIN": str(hf_bin), "PATH": ""},
        which=lambda _name, **_kwargs: None,
        candidates=(),
    )

    assert found == str(hf_bin)


def test_build_download_argv_and_mirror_environment(tmp_path):
    request = ModelRequest(
        repo_id="org/model",
        revision="v1",
        include=("*.json",),
        exclude=("*.bin",),
        max_workers=4,
    )
    destination = tmp_path / "model"

    argv = build_download_argv("/usr/local/bin/hf", request, destination)
    env = build_download_env(
        MIRROR_ENDPOINT,
        destination,
        base_env={"HF_TOKEN": "secret-token", "PATH": "/usr/bin"},
    )

    assert argv == [
        "/usr/local/bin/hf",
        "download",
        "org/model",
        "--repo-type",
        "model",
        "--revision",
        "v1",
        "--local-dir",
        str(destination),
        "--max-workers",
        "4",
        "--include",
        "*.json",
        "--exclude",
        "*.bin",
    ]
    assert env["HF_ENDPOINT"] == MIRROR_ENDPOINT
    assert env["HF_HUB_DISABLE_IMPLICIT_TOKEN"] == "1"
    assert "HF_TOKEN" not in env
    assert "HUGGING_FACE_HUB_TOKEN" not in env
    assert env["HF_XET_CACHE"] == str(destination / ".cache" / "huggingface" / "xet")
    assert "secret-token" not in " ".join(argv)


def test_measure_progress_counts_final_and_incomplete_bytes(tmp_path):
    files = (
        RemoteFile("config.json", 100),
        RemoteFile("model.safetensors", 100),
    )
    (tmp_path / "config.json").write_bytes(b"a" * 100)
    download_dir = tmp_path / ".cache" / "huggingface" / "download"
    download_dir.mkdir(parents=True)
    (download_dir / "abc.etag.incomplete").write_bytes(b"b" * 40)
    (download_dir / "model.safetensors.metadata").write_text("{}", encoding="utf-8")
    (download_dir / "._apple-metadata").write_bytes(b"ignore")

    first = measure_progress(tmp_path, files, now=100.0, started_at=90.0)
    second = measure_progress(tmp_path, files, previous=first, now=105.0, started_at=90.0)

    assert first.final_bytes == 100
    assert first.incomplete_bytes == 40
    assert first.downloaded_bytes == 140
    assert first.total_bytes == 200
    assert first.completed_files == 1
    assert first.total_files == 2
    assert first.percent == 70.0
    assert first.elapsed_seconds == 10.0
    assert second.downloaded_bytes == 140
    assert second.speed_bytes_per_second == 0
    assert second.eta_seconds is None


def test_measure_progress_includes_xet_cache_without_logs(tmp_path):
    files = (RemoteFile("model.safetensors", 100),)
    xet_dir = tmp_path / ".cache" / "huggingface" / "xet" / "chunks"
    xet_dir.mkdir(parents=True)
    (xet_dir / "chunk-1").write_bytes(b"x" * 30)
    log_dir = tmp_path / ".cache" / "huggingface" / "xet" / "logs"
    log_dir.mkdir()
    (log_dir / "xet.log").write_bytes(b"x" * 999)

    snapshot = measure_progress(tmp_path, files, now=10.0, started_at=0.0)

    assert snapshot.incomplete_bytes == 0
    assert snapshot.downloaded_bytes == 30
    assert snapshot.percent == 30.0


def test_measure_progress_calculates_speed_and_eta(tmp_path):
    files = (RemoteFile("model.safetensors", 1000),)
    first = measure_progress(tmp_path, files, now=0.0, started_at=0.0)
    download_dir = tmp_path / ".cache" / "huggingface" / "download"
    download_dir.mkdir(parents=True)
    (download_dir / "x.incomplete").write_bytes(b"x" * 200)

    second = measure_progress(tmp_path, files, previous=first, now=10.0, started_at=0.0)

    assert second.downloaded_bytes == 200
    assert second.speed_bytes_per_second == 20.0
    assert second.eta_seconds == 40.0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0 B"),
        (1023, "1023 B"),
        (1024, "1.00 KiB"),
        (1024**3, "1.00 GiB"),
    ],
)
def test_format_bytes(value, expected):
    assert format_bytes(value) == expected


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0, "0秒"), (45, "45秒"), (75, "1分15秒"), (3725, "1时02分")],
)
def test_format_duration(seconds, expected):
    assert format_duration(seconds) == expected


def test_verify_download_reports_missing_and_size_mismatch(tmp_path):
    files = (
        RemoteFile("ok.txt", 10),
        RemoteFile("wrong.txt", 10),
        RemoteFile("missing.txt", 10),
    )
    (tmp_path / "ok.txt").write_bytes(b"x" * 10)
    (tmp_path / "wrong.txt").write_bytes(b"x" * 7)

    report = verify_download(tmp_path, files)

    assert report.ok_files == 1
    assert report.total_files == 3
    assert report.missing == ("missing.txt",)
    assert report.size_mismatches == (("wrong.txt", 7, 10),)
    assert report.success is False


def test_verify_download_distinguishes_unknown_size_from_verified_size(tmp_path):
    (tmp_path / "unknown.bin").write_bytes(b"anything")
    files = (RemoteFile("unknown.bin", 0, size_known=False),)

    report = verify_download(tmp_path, files)

    assert report.success is True
    assert report.ok_files == 1
    assert report.unverified_files == ("unknown.bin",)


def _plan():
    request = ModelRequest(repo_id="org/model")
    files = (RemoteFile("config.json", 10), RemoteFile("model.safetensors", 90))
    from hf_downloader.simple_downloader import RepoPlan

    return RepoPlan(request=request, endpoint=MIRROR_ENDPOINT, files=files)


def test_run_wizard_happy_path_uses_default_destination_and_runner(tmp_path):
    program_dir = tmp_path / "code"
    messages: list[str] = []
    calls: list[dict] = []
    plan = _plan()

    def fake_runner(argv, env, destination, files):
        calls.append({"argv": argv, "env": env, "destination": destination, "files": files})
        return 0

    result = run_wizard(
        program_dir,
        input_fn=scripted_input(["https://hf-mirror.com/org/model/tree/main", "", ""]),
        output=messages.append,
        plan_provider=lambda _request: plan,
        space_checker=lambda destination, _files: SpaceReport(
            total_bytes=100,
            existing_bytes=0,
            remaining_bytes=100,
            safety_bytes=10,
            required_bytes=110,
            available_bytes=500,
            enough=True,
            checked_path=destination,
        ),
        hf_finder=lambda: "/fake/hf",
        runner=fake_runner,
        verifier=lambda _destination, files: VerificationReport(
            total_files=len(files), ok_files=len(files)
        ),
    )

    expected_destination = program_dir / "models" / "model"
    assert result == 0
    assert len(calls) == 1
    assert calls[0]["destination"] == expected_destination
    assert calls[0]["argv"][:3] == ["/fake/hf", "download", "org/model"]
    assert "--local-dir" in calls[0]["argv"]
    assert str(expected_destination) in calls[0]["argv"]
    assert calls[0]["env"]["HF_ENDPOINT"] == MIRROR_ENDPOINT
    printed = "\n".join(messages)
    assert "复制" in printed
    assert "Command+V" in printed
    assert "回车" in printed
    assert "上级文件夹" in printed
    assert "不需要手动创建" in printed
    assert "拖入" in printed
    assert "Ctrl+C" in printed
    assert "下载完成" in printed


def test_run_wizard_retries_repository_plan_without_reentering_inputs(tmp_path):
    messages: list[str] = []
    plan = _plan()
    attempts = 0

    def flaky_plan(_request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise SimpleDownloadError("临时网络错误")
        return plan

    result = run_wizard(
        tmp_path / "code",
        input_fn=scripted_input(["org/model", "", "", ""]),
        output=messages.append,
        plan_provider=flaky_plan,
        space_checker=lambda destination, _files: SpaceReport(
            total_bytes=100,
            existing_bytes=0,
            remaining_bytes=100,
            safety_bytes=10,
            required_bytes=110,
            available_bytes=500,
            enough=True,
            checked_path=destination,
        ),
        hf_finder=lambda: "/fake/hf",
        runner=lambda *_args: 0,
        verifier=lambda _destination, files: VerificationReport(len(files), len(files)),
    )

    assert result == 0
    assert attempts == 2
    assert any("获取下载信息失败" in message for message in messages)


def test_run_wizard_yes_uses_default_destination_without_prompts(tmp_path):
    destination = tmp_path / "code" / "models" / "model"
    runner_called = False

    def fail_if_input_requested(_prompt=""):
        raise AssertionError("non-interactive mode should not request input")

    def fake_runner(*_args):
        nonlocal runner_called
        runner_called = True
        return 0

    result = run_wizard(
        tmp_path / "code",
        input_fn=fail_if_input_requested,
        preset_model="org/model",
        yes=True,
        plan_provider=lambda _request: _plan(),
        space_checker=lambda destination, _files: SpaceReport(
            total_bytes=100,
            existing_bytes=0,
            remaining_bytes=100,
            safety_bytes=10,
            required_bytes=110,
            available_bytes=500,
            enough=True,
            checked_path=destination,
        ),
        hf_finder=lambda: "/fake/hf",
        runner=fake_runner,
        verifier=lambda _destination, files: VerificationReport(len(files), len(files)),
    )

    assert result == 0
    assert runner_called is True
    assert destination.is_dir()


def test_run_wizard_unknown_size_requires_explicit_confirmation(tmp_path):
    messages: list[str] = []
    runner_called = False
    request = ModelRequest(repo_id="org/model")
    files = (RemoteFile("unknown.bin", 0, size_known=False),)
    from hf_downloader.simple_downloader import RepoPlan

    plan = RepoPlan(request=request, endpoint=OFFICIAL_ENDPOINT, files=files)

    def fake_runner(argv, env, destination, files):
        nonlocal runner_called
        runner_called = True
        (destination / "unknown.bin").write_bytes(b"complete enough to exist")
        return 0

    result = run_wizard(
        tmp_path / "code",
        input_fn=scripted_input(["org/model", "", "y", ""]),
        output=messages.append,
        plan_provider=lambda _request: plan,
        space_checker=lambda destination, _files: SpaceReport(
            total_bytes=0,
            existing_bytes=0,
            remaining_bytes=0,
            safety_bytes=0,
            required_bytes=0,
            available_bytes=500,
            enough=True,
            checked_path=destination,
            unknown_size_files=("unknown.bin",),
        ),
        hf_finder=lambda: "/fake/hf",
        runner=fake_runner,
        verifier=verify_download,
    )

    assert result == 0
    assert runner_called is True
    assert any("不包含它们" in message for message in messages)
    assert any("只能确认存在" in message for message in messages)


@pytest.mark.parametrize(
    ("raw_code", "expected"),
    [(130, 130), (143, 130), (-2, 130), (-15, 130), (1, 1), (None, 1)],
)
def test_normalize_interrupt_code(raw_code, expected):
    assert normalize_interrupt_code(raw_code) == expected


def test_diagnose_requires_approval_with_mirror_explains_token_and_official_source():
    log = "Error: Access denied. Model 'org/model' requires approval."

    guidance = diagnose_download_log(log, endpoint=MIRROR_ENDPOINT, repo_id="org/model")

    assert "访问授权或登录权限问题" in guidance
    assert "https://huggingface.co/org/model" in guidance
    assert "同意条款" in guidance
    assert "hf auth login" in guidance
    assert "不会向镜像发送 HF token" in guidance
    assert "unset HF_ENDPOINT" in guidance


def test_run_wizard_does_not_retry_authentication_failure(tmp_path):
    from hf_downloader.simple_downloader import DownloadExitCode

    calls = 0
    messages: list[str] = []
    destination = tmp_path / "target"

    def fake_runner(*_args):
        nonlocal calls
        calls += 1
        return DownloadExitCode(1, log_path=tmp_path / "hf-test.log", failure_kind="auth")

    result = run_wizard(
        tmp_path / "code",
        input_fn=scripted_input(["org/model", str(destination), "", "r", ""]),
        output=messages.append,
        plan_provider=lambda _request: _plan(),
        space_checker=lambda destination, _files: SpaceReport(
            total_bytes=100,
            existing_bytes=0,
            remaining_bytes=100,
            safety_bytes=10,
            required_bytes=110,
            available_bytes=500,
            enough=True,
            checked_path=destination,
        ),
        hf_finder=lambda: "/fake/hf",
        runner=fake_runner,
    )

    assert result == 1
    assert calls == 1
    assert any("不必继续重试本次下载" in message for message in messages)


class _InterruptingProcess:
    def __init__(self, *, second_interrupt: bool = False):
        self.second_interrupt = second_interrupt
        self.terminated = False
        self.killed = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        if self.second_interrupt and timeout is not None:
            raise KeyboardInterrupt
        return -9 if self.killed else -15


def test_monitor_stops_process_and_preserves_resumable_exit_code(tmp_path):
    process = _InterruptingProcess()

    def interrupt_sleep(_seconds):
        raise KeyboardInterrupt

    code = run_download_with_monitor(
        ["/fake/hf"],
        {},
        tmp_path,
        (),
        popen=lambda *_args, **_kwargs: process,
        sleep=interrupt_sleep,
        output=lambda _message: None,
    )

    assert code == 130
    assert process.terminated is True


def test_monitor_second_interrupt_force_kills_process(tmp_path):
    process = _InterruptingProcess(second_interrupt=True)

    def interrupt_sleep(_seconds):
        raise KeyboardInterrupt

    code = run_download_with_monitor(
        ["/fake/hf"],
        {},
        tmp_path,
        (),
        popen=lambda *_args, **_kwargs: process,
        sleep=interrupt_sleep,
        output=lambda _message: None,
    )

    assert code == 130
    assert process.killed is True


def test_main_help_exits_cleanly(capsys):
    assert main(["--help"]) == 0
    assert "中文简易下载向导" in capsys.readouterr().out


def test_main_invalid_url_does_not_print_traceback(tmp_path, capsys):
    code = main(tmp_path, ["--model", "http://[bad"])
    captured = capsys.readouterr()

    assert code == 1
    assert "Traceback" not in captured.out
    assert "链接格式不正确" in captured.out


def test_run_wizard_blocks_when_disk_space_is_insufficient(tmp_path):
    messages: list[str] = []
    runner_called = False
    plan = _plan()

    def fake_runner(*_args, **_kwargs):
        nonlocal runner_called
        runner_called = True
        return 0

    result = run_wizard(
        tmp_path / "code",
        input_fn=scripted_input(["org/model", str(tmp_path / "target")]),
        output=messages.append,
        plan_provider=lambda _request: plan,
        space_checker=lambda destination, _files: SpaceReport(
            total_bytes=100,
            existing_bytes=0,
            remaining_bytes=100,
            safety_bytes=10,
            required_bytes=110,
            available_bytes=50,
            enough=False,
            checked_path=destination,
        ),
        hf_finder=lambda: "/fake/hf",
        runner=fake_runner,
    )

    assert result == 4
    assert runner_called is False
    assert any("磁盘空间可能不足" in message for message in messages)
