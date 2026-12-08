import subprocess
from pathlib import Path

import pytest

from git_runner import GitRunner, GitRunnerError


def init_repo(path: Path) -> None:
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "remote", "add", "origin", "https://github.com/acme/repo.git"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(path), "remote", "add", "fork", "ssh://git@github.com/davide/repo.git"],
        check=True,
    )


def test_remote_list_is_allowlisted_and_returns_fetch_and_push_urls(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_repo(repo)

    output = GitRunner(repo).run("remote-list", ["remote", "-v"])

    records = {tuple(line.split()) for line in output.splitlines()}
    assert records == {
        ("origin", "https://github.com/acme/repo.git", "(fetch)"),
        ("origin", "https://github.com/acme/repo.git", "(push)"),
        ("fork", "ssh://git@github.com/davide/repo.git", "(fetch)"),
        ("fork", "ssh://git@github.com/davide/repo.git", "(push)"),
    }


def test_remote_list_rejects_any_other_arguments(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    init_repo(repo)

    with pytest.raises(GitRunnerError) as exc:
        GitRunner(repo).run("remote-list", ["remote", "set-url", "origin", "https://evil.invalid/repo.git"])
    assert exc.value.code == "GIT_ARGUMENTS_NOT_ALLOWED"
