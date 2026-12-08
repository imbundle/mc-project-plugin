"""Deterministic configuration boundary for mc-project-plugin."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from registry import Registry, RegistryError, load_registry


DEFAULT_CONFIG_PATH = Path.home() / ".config" / "mission-control" / "mc-project-plugin" / "config.json"


def _read_source_config(config_path: Path) -> dict[str, object] | None:
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or raw.get("version") != 1 or "source" not in raw:
        return None
    return raw


def _load_config_source(config_path: Path, _raw: dict[str, object]) -> Registry:
    return load_registry(config_path)


def _load_dodomeki_source(config_path: Path, raw: dict[str, object]) -> Registry:
    if set(raw) != {"version", "source"}:
        raise RegistryError("INVALID_DODOMEKI_CONFIG")
    from dodomeki_registry import load_dodomeki_registry

    return load_dodomeki_registry(config_path)


_SOURCE_LOADERS: dict[str, Callable[[Path, dict[str, object]], Registry]] = {
    "config": _load_config_source,
    "dodomeki": _load_dodomeki_source,
}


def load_default_registry() -> Registry:
    source_config = _read_source_config(DEFAULT_CONFIG_PATH)
    if source_config is None:
        return load_registry(DEFAULT_CONFIG_PATH)
    source = source_config["source"]
    if not isinstance(source, str) or source not in _SOURCE_LOADERS:
        raise RegistryError("UNKNOWN_REGISTRY_SOURCE")
    return _SOURCE_LOADERS[source](DEFAULT_CONFIG_PATH, source_config)
