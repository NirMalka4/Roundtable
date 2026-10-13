"""Byte-preserving output and fail-closed capture limits."""

from __future__ import annotations

import subprocess

import pytest

from roundtable.inputs import _gitexec
from roundtable.inputs._gitexec import GitError, GitOutputLimitError, GitProfile, run_git


@pytest.mark.parametrize("payload", [b"abcd", "éé".encode(), b"\xff", b"a\r\nb\n"])
@pytest.mark.parametrize("over_limit", [False, True])
@pytest.mark.parametrize("check", [False, True])
def test_decoded_output_byte_limit_boundary(monkeypatch, payload, over_limit, check):
    decoded = payload.decode("utf-8", "replace")
    size = len(decoded.encode("utf-8"))
    cap = size - 1 if over_limit else size
    monkeypatch.setattr(_gitexec, "MAX_BUFFER", cap)
    monkeypatch.setattr(
        _gitexec.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(["git"], 0, payload, b""),
    )
    if over_limit:
        with pytest.raises(GitOutputLimitError):
            run_git(["diff"], ".", check=check)
    else:
        result = run_git(["diff"], ".", check=check)
        assert result.stdout == decoded
        assert result.stderr == ""
        assert result.returncode == 0


@pytest.mark.parametrize("check", [False, True])
def test_git_exit_failure_contract_is_preserved(monkeypatch, check):
    monkeypatch.setattr(
        _gitexec.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(["git"], 128, b"", b"fatal: failure\n"),
    )
    if check:
        with pytest.raises(GitError) as error:
            run_git(["log"], ".", check=check)
        assert error.value.args_list == ["log"]
        assert error.value.returncode == 128
        assert error.value.stderr == "fatal: failure\n"
    else:
        result = run_git(["log"], ".", check=check)
        assert result.stdout == ""
        assert result.stderr == "fatal: failure\n"
        assert result.returncode == 128


def test_every_command_receives_isolated_long_path_replace_and_hook_policy(monkeypatch):
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(_gitexec.subprocess, "run", fake_run)
    run_git(["rev-parse", "HEAD"], ".")

    command = captured["command"]
    assert command[:4] == ["git", "--no-replace-objects", "-c", "core.longpaths=true"]
    assert any(arg.startswith("core.hooksPath=") for arg in command)
    assert captured["env"]["GIT_CONFIG_NOSYSTEM"] == "1"
    assert captured["env"]["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_context_diff_disables_external_diff_and_textconv(monkeypatch):
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(_gitexec.subprocess, "run", fake_run)
    run_git(["diff", "a" * 40 + "..." + "b" * 40], ".")
    diff_index = captured["command"].index("diff")
    assert captured["command"][diff_index + 1 : diff_index + 3] == [
        "--no-ext-diff",
        "--no-textconv",
    ]


def test_credentials_are_redacted_from_result_and_error(monkeypatch):
    url = "https://user:super-secret@example.invalid/repo?token=query-secret"
    stderr = f"fatal: unable to access {url}: super-secret query-secret".encode()
    monkeypatch.setattr(
        _gitexec.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 128, b"", stderr),
    )
    result = run_git(["fetch", url], ".", check=False)
    assert "super-secret" not in result.stderr
    assert "query-secret" not in result.stderr
    with pytest.raises(GitError) as error:
        run_git(["fetch", url], ".")
    assert "super-secret" not in str(error.value)
    assert "query-secret" not in str(error.value)


def test_http_authorization_uses_child_env_not_argv_and_redacts_git_echo(monkeypatch):
    captured = {}
    header = "Authorization: Basic deliberately-secret-token"

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(
            command,
            128,
            b"",
            f"fatal: echoed {header} and deliberately-secret-token".encode(),
        )

    monkeypatch.setattr(_gitexec.subprocess, "run", fake_run)
    result = run_git(
        ["fetch", "--prune", "origin"],
        ".",
        check=False,
        http_extra_header=header,
    )

    argv = captured["command"]
    assert header not in argv
    assert "deliberately-secret-token" not in " ".join(argv)
    config_env = next(arg for arg in argv if arg.startswith("--config-env=http.extraheader="))
    env_name = config_env.rsplit("=", 1)[-1]
    assert captured["env"][env_name] == header
    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert captured["env"]["GIT_ASKPASS"] == ""
    assert "credential.helper=" in argv
    assert "deliberately-secret-token" not in result.stderr

    with pytest.raises(GitError) as error:
        run_git(["fetch", "origin"], ".", http_extra_header=header)
    assert "deliberately-secret-token" not in str(error.value)


def test_non_network_git_receives_no_authorization_config(monkeypatch):
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(_gitexec.subprocess, "run", fake_run)
    run_git(["rev-parse", "HEAD"], ".")

    assert not any(arg.startswith("--config-env=http.extraheader=") for arg in captured["command"])
    assert "ROUNDTABLE_GIT_HTTP_AUTHORIZATION" not in captured["env"]


def test_local_import_profile_allows_only_file_transport(monkeypatch):
    captured = {}

    def fake_run(command, **kwargs):
        captured["env"] = kwargs["env"]
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(_gitexec.subprocess, "run", fake_run)
    run_git(
        ["fetch", "/explicit/local/repository", "a" * 40],
        ".",
        profile=GitProfile.LOCAL_IMPORT,
    )

    assert captured["env"]["GIT_ALLOW_PROTOCOL"] == "file"
    assert captured["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert captured["env"]["GIT_CONFIG_GLOBAL"] == _gitexec.os.devnull


def test_timeout_exception_redacts_captured_authorization(monkeypatch):
    header = "Authorization: Bearer deliberately-secret-token"

    def time_out(command, **_kwargs):
        raise subprocess.TimeoutExpired(
            command,
            1,
            output=f"echoed {header}".encode(),
            stderr=b"echoed deliberately-secret-token",
        )

    monkeypatch.setattr(_gitexec.subprocess, "run", time_out)

    with pytest.raises(subprocess.TimeoutExpired) as error:
        run_git(["fetch", "origin"], ".", http_extra_header=header)

    assert b"deliberately-secret-token" not in error.value.output
    assert b"deliberately-secret-token" not in error.value.stderr
