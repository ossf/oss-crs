# SPDX-License-Identifier: MIT
"""Layer several CRS Compose files into one configuration.

``oss-crs`` accepts ``--compose-file`` more than once. The first file is the
base and every later file is an *override* that is deep-merged over the result
so far, in the order given on the command line:

* mappings merge key by key, recursively;
* scalars and lists in a later file replace the earlier value;
* a CRS entry's ``source`` is always replaced as a whole, because its fields
  are mutually exclusive alternatives (``url``/``ref`` versus ``local_path``);
* ``!reset`` removes a key (for example a whole CRS entry, or ``llm_config``);
* ``!override`` replaces a mapping as a whole instead of merging into it.

Relative paths inside every file keep their single-file meaning: they are
resolved against the current working directory, not the file's directory.
"""

from __future__ import annotations

import copy
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

# Top-level keys that are not CRS entries. Kept in sync with
# CRSComposeConfig.from_dict.
RESERVED_KEYS = frozenset(
    {
        "run_env",
        "docker_registry",
        "oss_crs_infra",
        "llm_config",
        "extra_ca_certs",
    }
)

# Keys of a CRS entry whose value is replaced, never merged.
ATOMIC_ENTRY_KEYS = frozenset({"source"})


class ComposeMergeError(ValueError):
    """A compose file could not be read or layered."""


class _Reset:
    """Marker for ``!reset``: delete the key from the merged result."""

    _instance: "_Reset | None" = None

    def __new__(cls) -> "_Reset":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "!reset"


RESET = _Reset()


class Override:
    """Marker for ``!override``: replace the value instead of merging."""

    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        self.value = value

    def __repr__(self) -> str:
        return f"!override {self.value!r}"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Override) and other.value == self.value

    __hash__ = None  # type: ignore[assignment]


class _Loader(yaml.SafeLoader):
    """SafeLoader that understands ``!reset`` and ``!override``."""


def _construct_reset(loader: yaml.SafeLoader, node: yaml.Node) -> _Reset:
    return RESET


def _construct_override(loader: yaml.SafeLoader, node: yaml.Node) -> Override:
    if isinstance(node, yaml.MappingNode):
        value: Any = loader.construct_mapping(node, deep=True)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node, deep=True)
    else:
        # Resolve the scalar as if it were untagged, so `!override 4` stays an
        # int while `!override "4"` stays a string.
        assert isinstance(node, yaml.ScalarNode)
        plain = node.style is None
        tag = loader.resolve(yaml.ScalarNode, node.value, (plain, not plain))
        value = loader.construct_object(
            yaml.ScalarNode(tag, node.value, node.start_mark, node.end_mark),
            deep=True,
        )
    return Override(value)


_Loader.add_constructor("!reset", _construct_reset)
_Loader.add_constructor("!override", _construct_override)


def parse_layer(text: str, source: str = "<string>") -> dict[str, Any]:
    """Parse one compose layer. An empty document is an empty layer."""
    try:
        data = yaml.load(text, Loader=_Loader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as exc:
        raise ComposeMergeError(f"{source}: invalid YAML: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ComposeMergeError(
            f"{source}: a compose file must be a mapping at the top level, "
            f"got {type(data).__name__}"
        )
    for key in data:
        if not isinstance(key, str):
            raise ComposeMergeError(
                f"{source}: top-level keys must be strings, got {key!r}"
            )
    return data


def load_layer(path: Path) -> dict[str, Any]:
    """Read and parse one compose file."""
    try:
        text = Path(path).read_text()
    except FileNotFoundError as exc:
        raise ComposeMergeError(f"{path}: compose file not found") from exc
    except IsADirectoryError as exc:
        raise ComposeMergeError(f"{path}: is a directory, not a compose file") from exc
    except OSError as exc:
        raise ComposeMergeError(f"{path}: cannot read compose file: {exc}") from exc
    return parse_layer(text, str(path))


def strip_markers(value: Any) -> Any:
    """Return *value* with ``!override`` unwrapped and ``!reset`` removed."""
    if isinstance(value, Override):
        return strip_markers(value.value)
    if isinstance(value, dict):
        return {k: strip_markers(v) for k, v in value.items() if v is not RESET}
    if isinstance(value, list):
        return [strip_markers(v) for v in value if v is not RESET]
    return value


def _is_atomic(path: tuple[str, ...]) -> bool:
    return (
        len(path) == 2 and path[0] not in RESERVED_KEYS and path[1] in ATOMIC_ENTRY_KEYS
    )


def merge(
    base: dict[str, Any], override: dict[str, Any], _path: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Deep-merge *override* over *base* and return a new mapping.

    Neither argument is modified. Markers in *override* are applied; markers
    left in *base* are passed through untouched so that :func:`strip_markers`
    can remove them once, at the end.
    """
    result = dict(base)
    for key, value in override.items():
        path = (*_path, str(key))
        if value is RESET:
            result.pop(key, None)
        elif isinstance(value, Override) or _is_atomic(path):
            result[key] = strip_markers(value)
        elif isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge(result[key], value, path)
        else:
            result[key] = strip_markers(value)
    return result


def merge_layers(layers: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Merge already-parsed layers in order; the first one is the base."""
    merged: dict[str, Any] = {}
    for layer in layers:
        merged = merge(merged, copy.deepcopy(layer))
    return strip_markers(merged)


def load_compose_files(paths: Sequence[Path]) -> dict[str, Any]:
    """Read every compose file in *paths* and merge them in order."""
    if not paths:
        raise ComposeMergeError("at least one compose file is required")
    return merge_layers([load_layer(Path(p)) for p in paths])


def describe_sources(paths: Sequence[Path]) -> str:
    """Human-readable list of the files that make up a configuration."""
    names = [str(p) for p in paths]
    if len(names) == 1:
        return names[0]
    return f"{names[0]} (with overrides: {', '.join(names[1:])})"
