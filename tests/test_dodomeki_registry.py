import copy
import json
from pathlib import Path
import subprocess
from typing import Any

import pytest

from dodomeki_registry import registry_from_export
from git_runner import GitRunner
from registry import RegistryError

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "export-format-1.json"


def test_normative_export_rejects_a_repository_linked_to_multiple_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    export = replace_fixture_root(export, tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for repository in export["repositories"]:
        Path(repository["path"]).mkdir(parents=True)

    with pytest.raises(RegistryError, match="AMBIGUOUS_REPOSITORY_LINK"):
        registry_from_export(export, lambda _path: pytest.fail("duplicate link must fail before Git lookup"))


def replace_fixture_root(value: Any, root: Path) -> Any:
    if isinstance(value, str):
        return value.replace("/FIXTURE", str(root))
    if isinstance(value, list):
        return [replace_fixture_root(item, root) for item in value]
    if isinstance(value, dict):
        return {key: replace_fixture_root(item, root) for key, item in value.items()}
    return value


def make_repo(path: Path, alias: str, url: str) -> None:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", alias, url], check=True)


def test_success_fixture_maps_repository_fields_and_unique_remote_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
    next(project for project in export["projects"] if project["id"] == "lab")["repositories"] = []
    export = replace_fixture_root(export, tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    repository_paths = {
        "erp-addons": tmp_path / "Developer" / "repo" / "erp",
        "lib": tmp_path / "Developer" / "repo" / "lib",
    }
    plans_path = tmp_path / "Developer" / "plans" / "erp"
    (tmp_path / "registry").mkdir()
    (tmp_path / "registry" / "dodomeki.db").touch()
    plans_path.mkdir(parents=True)
    make_repo(repository_paths["erp-addons"], "fork", "git@github.com:acme/erp.git")
    make_repo(repository_paths["lib"], "vendor", "https://github.com/me/lib")

    registry = registry_from_export(
        export,
        lambda path: GitRunner(path).run("remote-list", ["remote", "-v"]),
    )

    assert registry.approved_roots == tuple(sorted(repository_paths.values()))
    records = {record.project_id: record for record in registry.projects}
    assert set(records) == {"erp-addons", "lib"}
    assert records["erp-addons"].remote == "fork"
    assert records["erp-addons"].default_branch == "main"
    assert records["erp-addons"].project_name == "ERP"
    assert records["erp-addons"].client_name == "Acme"
    assert records["erp-addons"].kind == "odoo"
    assert records["erp-addons"].ownership == "client"
    assert records["erp-addons"].plans_path == plans_path
    assert records["erp-addons"].plans_category is None
    assert records["erp-addons"].plans_slug is None
    assert records["lib"].remote == "vendor"
    assert records["lib"].default_branch is None
    assert records["lib"].kind == "odoo"
    assert records["lib"].ownership == "third-party"
    assert records["lib"].plans_path == plans_path


def test_repository_linked_to_a_project_without_plans_has_no_derived_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    export = copy.deepcopy(json.loads(FIXTURE_PATH.read_text(encoding="utf-8")))
    next(project for project in export["projects"] if project["id"] == "erp")["repositories"].remove("lib")
    export = replace_fixture_root(export, tmp_path)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    repo_paths = {
        "erp-addons": tmp_path / "Developer" / "repo" / "erp",
        "lib": tmp_path / "Developer" / "repo" / "lib",
    }
    (tmp_path / "Developer" / "plans" / "erp").mkdir(parents=True)
    make_repo(repo_paths["erp-addons"], "fork", "git@github.com:acme/erp.git")
    make_repo(repo_paths["lib"], "vendor", "https://github.com/me/lib")

    registry = registry_from_export(
        export,
        lambda path: GitRunner(path).run("remote-list", ["remote", "-v"]),
    )

    lib = registry.get("lib")
    assert lib is not None
    assert lib.project_name == "Lab"
    assert lib.plans_path is None
    assert lib.plans_category is None
    assert lib.plans_slug is None


def minimal_export(tmp_path: Path) -> dict:
    repo = tmp_path / "repo"
    repo.mkdir()
    return {
        "format": 1,
        "registry": str(tmp_path / "registry.db"),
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
            "path": str(repo),
            "remote": "https://github.com/acme/repo.git",
            "ownership": "future-owner",
            "base_branch": None,
        }],
    }


@pytest.mark.parametrize(
    "listing",
    [
        "",
        "first https://github.com/acme/repo.git (fetch)\n"
        "first https://github.com/acme/repo.git (push)\n"
        "second https://github.com/acme/repo.git (fetch)\n"
        "second https://github.com/acme/repo.git (push)\n",
    ],
)
def test_remote_alias_must_match_exactly_one_alias(tmp_path: Path, listing: str) -> None:
    with pytest.raises(RegistryError, match="AMBIGUOUS_REMOTE_ALIAS"):
        registry_from_export(minimal_export(tmp_path), lambda _path: listing)



def test_remote_alias_ignores_other_valid_remote_entries(tmp_path: Path) -> None:
    export = minimal_export(tmp_path)
    listing = (
        "origin https://github.com/acme/repo.git (fetch)\n"
        "origin https://github.com/acme/repo.git (push)\n"
        "local-cache ../repo-cache.git (fetch)\n"
        "local-cache ../repo-cache.git (push)\n"
    )

    registry = registry_from_export(export, lambda _path: listing)

    assert registry.projects[0].remote == "origin"


def test_unknown_kind_ownership_and_export_keys_are_preserved_or_ignored(tmp_path: Path) -> None:
    export = minimal_export(tmp_path)
    export["added-in-format-1"] = {"ignored": True}
    export["schema_version"] = "future-informational-version"
    export["projects"][0]["new-project-key"] = "ignored"
    export["repositories"][0]["new-repository-key"] = "ignored"

    registry = registry_from_export(
        export,
        lambda _path: "source https://github.com/acme/repo.git (fetch)\n"
        "source https://github.com/acme/repo.git (push)\n",
    )

    record = registry.projects[0]
    assert (record.kind, record.ownership, record.default_branch) == ("future-kind", "future-owner", None)


@pytest.mark.parametrize("format_value", [2, True, "1"])
def test_only_integer_format_one_is_supported(tmp_path: Path, format_value: object) -> None:
    export = minimal_export(tmp_path)
    export["format"] = format_value

    with pytest.raises(RegistryError, match="UNSUPPORTED_DODOMEKI_FORMAT"):
        registry_from_export(export, lambda _path: pytest.fail("unsupported format must fail before Git lookup"))






def test_invalid_repository_identifier_is_rejected(tmp_path: Path) -> None:
    export = minimal_export(tmp_path)
    export["repositories"][0]["id"] = "bad/id"
    export["projects"][0]["repositories"] = ["bad/id"]

    with pytest.raises(RegistryError, match="REGISTRY_REPOSITORY_INVALID"):
        registry_from_export(
            export,
            lambda _path: "source https://github.com/acme/repo.git (fetch)\n"
            "source https://github.com/acme/repo.git (push)\n",
        )


def test_registry_path_must_be_absolute(tmp_path: Path) -> None:
    export = minimal_export(tmp_path)
    export["registry"] = "relative/dodomeki.db"

    with pytest.raises(RegistryError, match="REGISTRY_REPOSITORY_INVALID"):
        registry_from_export(
            export,
            lambda _path: "source https://github.com/acme/repo.git (fetch)\n"
            "source https://github.com/acme/repo.git (push)\n",
        )


def test_plans_path_outside_home_root_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    export = minimal_export(tmp_path)
    export["projects"][0]["plans"] = str(outside)

    with pytest.raises(RegistryError, match="REGISTRY_REPOSITORY_INVALID"):
        registry_from_export(export, lambda _path: pytest.fail("unsafe plans path must fail before Git lookup"))


def test_plans_symlink_escape_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    plans_root = home / "Developer" / "plans"
    plans_root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    escape = plans_root / "escape"
    escape.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    export = minimal_export(tmp_path)
    export["projects"][0]["plans"] = str(escape)

    with pytest.raises(RegistryError, match="REGISTRY_REPOSITORY_INVALID"):
        registry_from_export(export, lambda _path: pytest.fail("symlink escape must fail before Git lookup"))


def test_internal_plans_symlink_resolves_inside_the_approved_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    plans_root = home / "Developer" / "plans"
    plans_root.mkdir(parents=True)
    target = plans_root / "target"
    target.mkdir()
    internal = plans_root / "internal"
    internal.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    export = minimal_export(tmp_path)
    export["projects"][0]["plans"] = str(internal)

    registry = registry_from_export(
        export,
        lambda _path: "source https://github.com/acme/repo.git (fetch)\n"
        "source https://github.com/acme/repo.git (push)\n",
    )

    assert registry.projects[0].plans_path == target


def test_missing_repository_checkout_is_rejected_before_remote_lookup(tmp_path: Path) -> None:
    export = minimal_export(tmp_path)
    export["repositories"][0]["path"] = str(tmp_path / "missing")

    with pytest.raises(RegistryError, match="REGISTRY_REPOSITORY_INVALID"):
        registry_from_export(export, lambda _path: pytest.fail("missing checkout must fail before Git lookup"))
