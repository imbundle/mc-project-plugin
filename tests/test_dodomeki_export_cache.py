from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

import dodomeki_registry
from registry import RegistryError


def _export_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], Path, Path, Path]:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    repository_path = tmp_path / "repository"
    repository_path.mkdir()
    registry_path = tmp_path / "dodomeki.db"
    registry_path.touch()
    executable = tmp_path / "bin" / "dodomeki"
    executable.parent.mkdir()
    executable.write_text("fake executable\n", encoding="utf-8")
    executable.chmod(0o755)
    config_path = tmp_path / "config.json"
    config_path.write_text('{"version":1,"source":"dodomeki"}', encoding="utf-8")
    export = {
        "format": 1,
        "registry": str(registry_path),
        "clients": [{"id": "client", "name": "Client"}],
        "projects": [{
            "id": "project",
            "client": "client",
            "name": "Project",
            "kind": "future-kind",
            "plans": None,
            "repositories": ["repo"],
        }],
        "repositories": [{
            "id": "repo",
            "path": str(repository_path),
            "remote": "https://github.com/acme/repo.git",
            "ownership": "future-owner",
            "base_branch": None,
        }],
    }
    return export, config_path, registry_path, executable


@pytest.fixture(autouse=True)
def reset_export_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dodomeki_registry, "_EXPORT_CACHE", None)


def test_injected_runner_loads_export_without_starting_a_real_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    calls: list[tuple[list[str], float]] = []

    def runner(argv: list[str], timeout: float) -> str:
        calls.append((argv, timeout))
        return json.dumps(export)

    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"
    registry = loader(
        config_path,
        argv=[str(executable), "--db", str(registry_path), "export"],
        runner=runner,
        remote_listing=lambda _path: "source https://github.com/acme/repo.git (fetch)\nsource https://github.com/acme/repo.git (push)\n",
    )

    assert registry.get("repo") is not None
    assert registry.get("repo").default_branch is None
    assert calls == [([str(executable), "--db", str(registry_path), "export"], calls[0][1])]
    assert 0 < calls[0][1] <= 5


def test_cache_reuses_export_but_rechecks_remote_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    export_calls = 0
    remote_calls = 0

    def runner(_argv: list[str], _timeout: float) -> str:
        nonlocal export_calls
        export_calls += 1
        return json.dumps(export)

    def remote_listing(_path: Path) -> str:
        nonlocal remote_calls
        remote_calls += 1
        alias = "origin" if remote_calls == 1 else "fork"
        return f"{alias} https://github.com/acme/repo.git (fetch)\n{alias} https://github.com/acme/repo.git (push)\n"

    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"
    args = {
        "argv": [str(executable), "--db", str(registry_path), "export"],
        "runner": runner,
        "remote_listing": remote_listing,
    }
    first = loader(config_path, **args)
    second = loader(config_path, **args)

    assert first.get("repo").remote == "origin"
    assert second.get("repo").remote == "fork"
    assert export_calls == 1
    assert remote_calls == 2


def test_cache_invalidates_when_registry_mtime_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    calls = 0

    def runner(_argv: list[str], _timeout: float) -> str:
        nonlocal calls
        calls += 1
        return json.dumps(export)

    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"
    args = {
        "argv": [str(executable), "--db", str(registry_path), "export"],
        "runner": runner,
        "remote_listing": lambda _path: "source https://github.com/acme/repo.git (fetch)\nsource https://github.com/acme/repo.git (push)\n",
    }
    loader(config_path, **args)
    stat = registry_path.stat()
    os.utime(registry_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    loader(config_path, **args)

    assert calls == 2


def test_cache_invalidates_when_command_uses_another_registry_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    second_registry_path = tmp_path / "other-dodomeki.db"
    second_registry_path.touch()
    second_export = json.loads(json.dumps(export))
    second_export["registry"] = str(second_registry_path)
    second_export["projects"][0]["name"] = "Second Project"
    calls = 0

    def runner(argv: list[str], _timeout: float) -> str:
        nonlocal calls
        calls += 1
        return json.dumps(second_export if argv[2] == str(second_registry_path) else export)

    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"
    common = {
        "runner": runner,
        "remote_listing": lambda _path: "source https://github.com/acme/repo.git (fetch)\nsource https://github.com/acme/repo.git (push)\n",
    }
    loader(config_path, argv=[str(executable), "--db", str(registry_path), "export"], **common)
    second = loader(config_path, argv=[str(executable), "--db", str(second_registry_path), "export"], **common)

    assert calls == 2
    assert second.get("repo").project_name == "Second Project"


def test_cache_invalidates_when_registry_size_changes_without_mtime_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    calls = 0

    def runner(_argv: list[str], _timeout: float) -> str:
        nonlocal calls
        calls += 1
        return json.dumps(export)

    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"
    args = {
        "argv": [str(executable), "--db", str(registry_path), "export"],
        "runner": runner,
        "remote_listing": lambda _path: "source https://github.com/acme/repo.git (fetch)\nsource https://github.com/acme/repo.git (push)\n",
    }
    loader(config_path, **args)
    stat = registry_path.stat()
    registry_path.write_bytes(b"registry changed size")
    os.utime(registry_path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    loader(config_path, **args)

    assert calls == 2


def test_cache_tracks_executable_realpath_mtime_and_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    calls = 0

    def runner(_argv: list[str], _timeout: float) -> str:
        nonlocal calls
        calls += 1
        return json.dumps(export)

    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"
    args = {"runner": runner, "remote_listing": lambda _path: "source https://github.com/acme/repo.git (fetch)\nsource https://github.com/acme/repo.git (push)\n"}
    command = lambda path: [str(path), "--db", str(registry_path), "export"]
    loader(config_path, argv=command(executable), **args)
    stat = executable.stat()
    executable.write_text("fake executable with changed size\n", encoding="utf-8")
    os.utime(executable, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    loader(config_path, argv=command(executable), **args)
    stat = executable.stat()
    os.utime(executable, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    loader(config_path, argv=command(executable), **args)
    other_executable = tmp_path / "other-dodomeki"
    other_executable.write_text(executable.read_text(encoding="utf-8"), encoding="utf-8")
    other_executable.chmod(0o755)
    loader(config_path, argv=command(other_executable), **args)

    assert calls == 4


def test_cache_reuses_export_through_an_executable_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    executable_alias = tmp_path / "bin" / "dodomeki-alias"
    executable_alias.symlink_to(executable)
    calls = 0

    def runner(_argv: list[str], _timeout: float) -> str:
        nonlocal calls
        calls += 1
        return json.dumps(export)

    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"
    args = {
        "runner": runner,
        "remote_listing": lambda _path: "source https://github.com/acme/repo.git (fetch)\nsource https://github.com/acme/repo.git (push)\n",
    }
    loader(config_path, argv=[str(executable), "--db", str(registry_path), "export"], **args)
    loader(config_path, argv=[str(executable_alias), "--db", str(registry_path), "export"], **args)

    assert calls == 1


def test_export_timeout_is_a_stable_registry_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)

    def timeout(argv: list[str], seconds: float) -> str:
        raise subprocess.TimeoutExpired(argv, seconds)

    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"
    with pytest.raises(RegistryError, match="DODOMEKI_EXPORT_FAILED"):
        loader(
            config_path,
            argv=[str(executable), "--db", str(registry_path), "export"],
            runner=timeout,
        )


def test_subprocess_runner_is_bounded_shell_free_and_discards_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    original_popen = subprocess.Popen

    def popen(argv: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        calls.append((argv, kwargs))
        return original_popen(
            [sys.executable, "-c", "import os; os.write(1, b'{}'); os.write(2, b'should be discarded')"],
            **kwargs,
        )

    monkeypatch.setattr(dodomeki_registry.subprocess, "Popen", popen)
    output = dodomeki_registry._subprocess_export(["/usr/bin/dodomeki", "export"], 5.0)

    assert output == "{}"
    argv, kwargs = calls[0]
    assert argv == ["/usr/bin/dodomeki", "export"]
    assert kwargs["shell"] is False
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.PIPE
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["bufsize"] == 0


def test_subprocess_timeout_is_translated_to_export_failure(tmp_path: Path) -> None:
    executable = tmp_path / "slow-dodomeki"
    executable.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(10)\n", encoding="utf-8")
    executable.chmod(0o755)
    start = time.monotonic()

    with pytest.raises(RegistryError, match="DODOMEKI_EXPORT_FAILED"):
        dodomeki_registry._subprocess_export([str(executable), "export"], 0.02)
    assert time.monotonic() - start < 1


def test_subprocess_output_limit_stops_the_producer_before_completion(tmp_path: Path) -> None:
    marker = tmp_path / "producer-finished"
    executable = tmp_path / "noisy-dodomeki"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import os\n"
        "for _ in range(256): os.write(1, b'x' * 65536)\n"
        f"with open({str(marker)!r}, 'w', encoding='utf-8') as output: output.write('complete')\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)

    with pytest.raises(RegistryError, match="DODOMEKI_EXPORT_FAILED"):
        dodomeki_registry._export_json([str(executable), "export"], None)

    assert not marker.exists(), "output cap must terminate the exporter before it completes"


def test_export_output_over_five_mib_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    export["unknown"] = "x" * (5 * 1024 * 1024)
    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"

    with pytest.raises(RegistryError, match="DODOMEKI_EXPORT_FAILED"):
        loader(
            config_path,
            argv=[str(executable), "--db", str(registry_path), "export"],
            runner=lambda _argv, _timeout: json.dumps(export),
            remote_listing=lambda _path: "source https://github.com/acme/repo.git (fetch)\nsource https://github.com/acme/repo.git (push)\n",
        )


def test_invalid_json_export_is_a_visible_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"

    with pytest.raises(RegistryError, match="DODOMEKI_EXPORT_FAILED"):
        loader(
            config_path,
            argv=[str(executable), "--db", str(registry_path), "export"],
            runner=lambda _argv, _timeout: "not-json",
        )


def test_unsupported_format_is_not_replaced_by_a_config_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    export["format"] = 2
    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"

    with pytest.raises(RegistryError, match="UNSUPPORTED_DODOMEKI_FORMAT"):
        loader(
            config_path,
            argv=[str(executable), "--db", str(registry_path), "export"],
            runner=lambda _argv, _timeout: json.dumps(export),
        )


def test_missing_dodomeki_executable_is_a_visible_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    path = tmp_path / "path"
    home.mkdir()
    path.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(path))

    with pytest.raises(RegistryError, match="DODOMEKI_EXPORT_FAILED"):
        dodomeki_registry._command(None)


def test_default_command_falls_back_to_home_local_bin_when_not_in_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    path = tmp_path / "path"
    home.mkdir()
    path.mkdir()
    executable = home / ".local" / "bin" / "dodomeki"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(path))

    assert dodomeki_registry.shutil.which("dodomeki") is None
    assert dodomeki_registry._command(None) == [str(executable.resolve(strict=True)), "export"]


def test_default_command_is_resolved_by_server_and_has_no_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    calls: list[list[str]] = []

    def runner(argv: list[str], _timeout: float) -> str:
        calls.append(argv)
        return json.dumps(export)

    monkeypatch.setattr(dodomeki_registry.shutil, "which", lambda name: str(executable) if name == "dodomeki" else None)
    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"
    loader(config_path, runner=runner, remote_listing=lambda _path: "source https://github.com/acme/repo.git (fetch)\nsource https://github.com/acme/repo.git (push)\n")

    assert calls == [[str(executable.resolve()), "export"]]


def test_unbounded_arguments_are_rejected_before_runner_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _export, config_path, _registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    calls = 0

    def runner(_argv: list[str], _timeout: float) -> str:
        nonlocal calls
        calls += 1
        return "{}"

    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"
    with pytest.raises(RegistryError, match="DODOMEKI_EXPORT_FAILED"):
        loader(config_path, argv=[str(executable), "sh", "-c", "touch /tmp/unsafe", "export"], runner=runner)
    assert calls == 0


def test_cache_reruns_when_registry_file_disappears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export, config_path, registry_path, executable = _export_fixture(tmp_path, monkeypatch)
    calls = 0

    def runner(_argv: list[str], _timeout: float) -> str:
        nonlocal calls
        calls += 1
        if calls > 1:
            registry_path.touch()
        return json.dumps(export)

    loader = getattr(dodomeki_registry, "load_dodomeki_registry", None)
    assert callable(loader), "the Dodomeki loader must be available"
    args = {
        "argv": [str(executable), "--db", str(registry_path), "export"],
        "runner": runner,
        "remote_listing": lambda _path: "source https://github.com/acme/repo.git (fetch)\nsource https://github.com/acme/repo.git (push)\n",
    }
    loader(config_path, **args)
    registry_path.unlink()
    loader(config_path, **args)

    assert calls == 2
