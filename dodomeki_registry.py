from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import threading
import time
from typing import Callable, Sequence

from git_runner import GitRunner, GitRunnerError
from registry import PROJECT_ID_RE, ProjectRecord, Registry, RegistryError, REMOTE_ALIAS_RE, _with_process_epoch
from repository_context import public_remote_url

_EXPORT_TIMEOUT_SECONDS = 5.0
_EXPORT_MAX_BYTES = 5 * 1024 * 1024
_EXPORT_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class _ExportCache:
    key: tuple[str, int, int, str, int, int]
    registry_path: Path
    payload: object


_EXPORT_CACHE: _ExportCache | None = None


def _subprocess_export(argv: Sequence[str], timeout: float) -> str:
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            shell=False,
            bufsize=0,
        )
        output = bytearray()
        deadline = time.monotonic() + timeout
        with selectors.DefaultSelector() as selector:
            if process.stdout is None:
                raise RegistryError("DODOMEKI_EXPORT_FAILED")
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map() or process.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(list(argv), timeout)
                if selector.get_map():
                    for key, _ in selector.select(remaining):
                        chunk = os.read(key.fd, min(65536, _EXPORT_MAX_BYTES + 1 - len(output)))
                        if chunk:
                            output.extend(chunk)
                            if len(output) > _EXPORT_MAX_BYTES:
                                raise RegistryError("DODOMEKI_EXPORT_FAILED")
                        else:
                            selector.unregister(key.fileobj)
                else:
                    time.sleep(min(0.01, remaining))
        remaining = max(0.0, deadline - time.monotonic())
        if process.wait(timeout=remaining) != 0:
            raise RegistryError("DODOMEKI_EXPORT_FAILED")
        return output.decode("utf-8")
    except RegistryError:
        raise
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise RegistryError("DODOMEKI_EXPORT_FAILED") from exc
    finally:
        if process is not None:
            try:
                if process.poll() is None:
                    process.kill()
                process.wait()
            except (OSError, subprocess.SubprocessError):
                pass
            if process.stdout is not None:
                process.stdout.close()


def _export_json(argv: Sequence[str], runner: Callable[[Sequence[str], float], str] | None) -> object:
    try:
        output = (runner or _subprocess_export)(argv, _EXPORT_TIMEOUT_SECONDS)
        if not isinstance(output, str) or len(output.encode("utf-8")) > _EXPORT_MAX_BYTES:
            raise RegistryError("DODOMEKI_EXPORT_FAILED")
        return json.loads(output)
    except RegistryError:
        raise
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError, TypeError, RecursionError) as exc:
        raise RegistryError("DODOMEKI_EXPORT_FAILED") from exc


def _command(argv: Sequence[str] | None) -> list[str]:
    if argv is None:
        try:
            executable = shutil.which("dodomeki") or str(Path.home() / ".local" / "bin" / "dodomeki")
            resolved = Path(executable).resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise RegistryError("DODOMEKI_EXPORT_FAILED") from exc
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            raise RegistryError("DODOMEKI_EXPORT_FAILED")
        return [str(resolved), "export"]

    command = list(argv)
    if len(command) not in {2, 4} or not command[0] or command[-1] != "export":
        raise RegistryError("DODOMEKI_EXPORT_FAILED")
    if len(command) == 4 and (command[1] != "--db" or not Path(command[2]).is_absolute()):
        raise RegistryError("DODOMEKI_EXPORT_FAILED")
    try:
        executable = Path(command[0]).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise RegistryError("DODOMEKI_EXPORT_FAILED") from exc
    if not executable.is_file():
        raise RegistryError("DODOMEKI_EXPORT_FAILED")
    command[0] = str(executable)
    return command


def load_dodomeki_registry(
    config_path: Path,
    *,
    argv: Sequence[str] | None = None,
    runner: Callable[[Sequence[str], float], str] | None = None,
    remote_listing: Callable[[Path], str] | None = None,
) -> Registry:
    command = _command(argv)
    executable = Path(command[0])
    registry_hint = _registry_hint(command)
    global _EXPORT_CACHE
    with _EXPORT_CACHE_LOCK:
        if _cache_is_fresh(_EXPORT_CACHE, registry_hint, executable):
            raw = _EXPORT_CACHE.payload
        else:
            raw = _export_json(command, runner)
            registry_path = _export_registry_path(raw)
            if registry_hint and registry_path != registry_hint:
                raise RegistryError("REGISTRY_REPOSITORY_INVALID")
            _EXPORT_CACHE = _ExportCache(_cache_key(registry_path, executable), registry_path, raw)
    registry = registry_from_export(raw, remote_listing)
    return _with_process_epoch(config_path, registry)


def _export_registry_path(export: object) -> Path:
    if not isinstance(export, dict) or type(export.get("format")) is not int or export["format"] != 1:
        raise RegistryError("UNSUPPORTED_DODOMEKI_FORMAT")
    path = Path(_text(export.get("registry")))
    if not path.is_absolute():
        raise RegistryError("REGISTRY_REPOSITORY_INVALID")
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise RegistryError("REGISTRY_REPOSITORY_INVALID") from exc


def _registry_hint(command: Sequence[str]) -> Path | None:
    if len(command) != 4:
        return None
    try:
        return Path(command[2]).resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise RegistryError("DODOMEKI_EXPORT_FAILED") from exc


def _cache_key(registry_path: Path, executable: Path) -> tuple[str, int, int, str, int, int]:
    try:
        registry_file = registry_path.resolve(strict=True)
        executable_file = executable.resolve(strict=True)
        if not registry_file.is_file() or not executable_file.is_file():
            raise RegistryError("DODOMEKI_EXPORT_FAILED")
        registry_stat = registry_file.stat()
        executable_stat = executable_file.stat()
    except (OSError, RuntimeError) as exc:
        raise RegistryError("DODOMEKI_EXPORT_FAILED") from exc
    return (
        str(registry_file),
        registry_stat.st_mtime_ns,
        registry_stat.st_size,
        str(executable_file),
        executable_stat.st_mtime_ns,
        executable_stat.st_size,
    )


def _cache_is_fresh(cache: _ExportCache | None, registry_hint: Path | None, executable: Path) -> bool:
    if cache is None or (registry_hint is not None and registry_hint != cache.registry_path):
        return False
    try:
        return cache.key == _cache_key(cache.registry_path, executable)
    except RegistryError:
        return False


def _text(value: object, code: str = "REGISTRY_REPOSITORY_INVALID") -> str:
    if not isinstance(value, str) or not value or value != value.strip() or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise RegistryError(code)
    return value


def _id(value: object) -> str:
    identifier = _text(value)
    if not PROJECT_ID_RE.fullmatch(identifier):
        raise RegistryError("REGISTRY_REPOSITORY_INVALID")
    return identifier


def _plans_path(value: object) -> Path | None:
    if value is None:
        return None
    path_text = _text(value)
    candidate = Path(path_text)
    root = (Path.home() / "Developer" / "plans").resolve(strict=False)
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise RegistryError("REGISTRY_REPOSITORY_INVALID") from exc
    if not candidate.is_absolute() or resolved == root or not resolved.is_relative_to(root):
        raise RegistryError("REGISTRY_REPOSITORY_INVALID")
    return resolved


def _repository_path(value: object) -> Path:
    path_text = _text(value)
    candidate = Path(path_text)
    try:
        path = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise RegistryError("REGISTRY_REPOSITORY_INVALID") from exc
    if not candidate.is_absolute() or not path.is_dir():
        raise RegistryError("REGISTRY_REPOSITORY_INVALID")
    return path


def _remote_alias(path: Path, expected_url: str, remote_listing: Callable[[Path], str]) -> str:
    try:
        output = remote_listing(path)
    except (GitRunnerError, OSError) as exc:
        raise RegistryError("REGISTRY_REPOSITORY_INVALID") from exc
    if not isinstance(output, str):
        raise RegistryError("REGISTRY_REPOSITORY_INVALID")
    aliases: set[str] = set()
    for line in output.splitlines():
        fields = line.split()
        if len(fields) != 3 or fields[2] not in {"(fetch)", "(push)"}:
            raise RegistryError("REGISTRY_REPOSITORY_INVALID")
        alias, remote_url, _direction = fields
        if not REMOTE_ALIAS_RE.fullmatch(alias):
            raise RegistryError("REGISTRY_REPOSITORY_INVALID")
        if remote_url == expected_url:
            aliases.add(alias)
    if len(aliases) != 1:
        raise RegistryError("AMBIGUOUS_REMOTE_ALIAS")
    return next(iter(aliases))


def registry_from_export(
    export: object,
    remote_listing: Callable[[Path], str] | None = None,
) -> Registry:
    if not isinstance(export, dict) or type(export.get("format")) is not int or export["format"] != 1:
        raise RegistryError("UNSUPPORTED_DODOMEKI_FORMAT")
    registry_path = Path(_text(export.get("registry")))
    if not registry_path.is_absolute():
        raise RegistryError("REGISTRY_REPOSITORY_INVALID")
    clients_raw = export.get("clients")
    projects_raw = export.get("projects")
    repositories_raw = export.get("repositories")
    if not isinstance(clients_raw, list) or not isinstance(projects_raw, list) or not isinstance(repositories_raw, list):
        raise RegistryError("REGISTRY_REPOSITORY_INVALID")

    clients: dict[str, str] = {}
    for item in clients_raw:
        if not isinstance(item, dict):
            raise RegistryError("REGISTRY_REPOSITORY_INVALID")
        client_id = _id(item.get("id"))
        client_name = _text(item.get("name"))
        if client_id in clients:
            raise RegistryError("REGISTRY_REPOSITORY_INVALID")
        clients[client_id] = client_name

    projects: dict[str, dict[str, object]] = {}
    links: dict[str, list[str]] = defaultdict(list)
    for item in projects_raw:
        if not isinstance(item, dict):
            raise RegistryError("REGISTRY_REPOSITORY_INVALID")
        project_id = _id(item.get("id"))
        client_id = _id(item.get("client"))
        repository_ids = item.get("repositories")
        if project_id in projects or client_id not in clients or not isinstance(repository_ids, list):
            raise RegistryError("REGISTRY_REPOSITORY_INVALID")
        project = {
            "name": _text(item.get("name")),
            "client_name": clients[client_id],
            "kind": _text(item.get("kind")),
            "plans_path": _plans_path(item.get("plans")),
        }
        projects[project_id] = project
        seen_repositories: set[str] = set()
        for value in repository_ids:
            repository_id = _id(value)
            if repository_id in seen_repositories:
                raise RegistryError("REGISTRY_REPOSITORY_INVALID")
            seen_repositories.add(repository_id)
            links[repository_id].append(project_id)

    repositories: dict[str, dict[str, object]] = {}
    for item in repositories_raw:
        if not isinstance(item, dict):
            raise RegistryError("REGISTRY_REPOSITORY_INVALID")
        repository_id = _id(item.get("id"))
        remote_url = _text(item.get("remote"))
        if repository_id in repositories or public_remote_url(remote_url) is None:
            raise RegistryError("REGISTRY_REPOSITORY_INVALID")
        base_branch = item.get("base_branch")
        if base_branch is not None:
            base_branch = _text(base_branch)
        repositories[repository_id] = {
            "path": _repository_path(item.get("path")),
            "remote_url": remote_url,
            "ownership": _text(item.get("ownership")),
            "base_branch": base_branch,
        }

    if any(len(project_ids) > 1 for project_ids in links.values()):
        raise RegistryError("AMBIGUOUS_REPOSITORY_LINK")
    if set(links) - repositories.keys():
        raise RegistryError("AMBIGUOUS_REPOSITORY_LINK")

    remote_listing = remote_listing or (lambda path: GitRunner(path).run("remote-list", ["remote", "-v"]))
    records: list[ProjectRecord] = []
    roots: set[Path] = set()
    for repository_id in sorted(repositories):
        project_ids = links.get(repository_id, [])
        if not project_ids:
            continue
        project = projects[project_ids[0]]
        repository = repositories[repository_id]
        path = repository["path"]
        assert isinstance(path, Path)
        roots.add(path)
        records.append(
            ProjectRecord(
                project_id=repository_id,
                name=repository_id,
                path=path,
                enabled=True,
                remote=_remote_alias(path, repository["remote_url"], remote_listing),
                default_branch=repository["base_branch"],
                plans_category=None,
                plans_slug=None,
                plans_path=project["plans_path"],
                project_name=project["name"],
                client_name=project["client_name"],
                kind=project["kind"],
                ownership=repository["ownership"],
            )
        )
    return Registry(tuple(sorted(roots)), tuple(records))
