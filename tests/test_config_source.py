import json
import sys
import types
from pathlib import Path

import pytest

import config
from registry import Registry, RegistryError, load_registry


def write_config(tmp_path: Path, text: str | None) -> Path:
    path = tmp_path / "config.json"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    return path


def set_default_path(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    monkeypatch.setattr(config, "DEFAULT_CONFIG_PATH", path)


@pytest.mark.parametrize(
    ("text", "expected_code"),
    [
        (None, None),
        ("", None),
        ("  \n", None),
        ("not-json", "INVALID_CONFIG"),
        ("[]", "INVALID_CONFIG_VERSION"),
        ("{}", "INVALID_CONFIG_VERSION"),
        ('{"version": 1, "approvedRoots": [], "projects": []}', None),
    ],
)
def test_legacy_inputs_match_the_existing_loader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    text: str | None,
    expected_code: str | None,
) -> None:
    path = write_config(tmp_path, text)
    set_default_path(monkeypatch, path)

    if expected_code is not None:
        with pytest.raises(RegistryError, match=expected_code) as dispatched:
            config.load_default_registry()
        with pytest.raises(RegistryError, match=expected_code) as legacy:
            load_registry(path)
        assert type(dispatched.value) is type(legacy.value)
    else:
        assert config.load_default_registry() == load_registry(path)


def test_unreadable_config_keeps_the_legacy_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.touch()
    set_default_path(monkeypatch, path)
    read_text = Path.read_text

    def read_or_fail(self: Path, *args: object, **kwargs: object) -> str:
        if self == path:
            raise PermissionError("test unreadable config")
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_or_fail)

    with pytest.raises(RegistryError, match="INVALID_CONFIG"):
        config.load_default_registry()


def test_explicit_config_source_preserves_the_legacy_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = write_config(
        tmp_path,
        json.dumps({"version": 1, "source": "config", "approvedRoots": [], "projects": []}),
    )
    set_default_path(monkeypatch, path)

    assert config.load_default_registry() == load_registry(path)


def test_dodomeki_source_dispatches_to_its_server_side_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_config(tmp_path, json.dumps({"version": 1, "source": "dodomeki"}))
    set_default_path(monkeypatch, path)
    calls: list[Path] = []
    expected = Registry((), ())
    module = types.ModuleType("dodomeki_registry")
    module.load_dodomeki_registry = lambda config_path: calls.append(config_path) or expected
    monkeypatch.setitem(sys.modules, "dodomeki_registry", module)

    result = config.load_default_registry()

    assert result is expected
    assert calls == [path]


def test_dodomeki_failure_is_not_replaced_by_the_config_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_config(tmp_path, json.dumps({"version": 1, "source": "dodomeki"}))
    set_default_path(monkeypatch, path)
    module = types.ModuleType("dodomeki_registry")

    def fail(_config_path: Path) -> Registry:
        raise RegistryError("DODOMEKI_EXPORT_FAILED")

    module.load_dodomeki_registry = fail
    monkeypatch.setitem(sys.modules, "dodomeki_registry", module)

    with pytest.raises(RegistryError, match="DODOMEKI_EXPORT_FAILED"):
        config.load_default_registry()


@pytest.mark.parametrize("source", ["unknown", None, 7, []])
def test_unknown_or_non_string_source_has_a_stable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: object
) -> None:
    path = write_config(tmp_path, json.dumps({"version": 1, "source": source}))
    set_default_path(monkeypatch, path)

    with pytest.raises(RegistryError, match="UNKNOWN_REGISTRY_SOURCE"):
        config.load_default_registry()


def test_invalid_version_takes_precedence_over_the_source_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_config(tmp_path, json.dumps({"version": 2, "source": "unknown"}))
    set_default_path(monkeypatch, path)

    with pytest.raises(RegistryError, match="INVALID_CONFIG_VERSION"):
        config.load_default_registry()


def test_dodomeki_config_rejects_extra_keys_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_config(tmp_path, json.dumps({"version": 1, "source": "dodomeki", "projects": []}))
    set_default_path(monkeypatch, path)
    module = types.ModuleType("dodomeki_registry")
    module.load_dodomeki_registry = lambda _config_path: pytest.fail("invalid config reached loader")
    monkeypatch.setitem(sys.modules, "dodomeki_registry", module)

    with pytest.raises(RegistryError, match="INVALID_DODOMEKI_CONFIG"):
        config.load_default_registry()
