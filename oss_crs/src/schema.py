# SPDX-License-Identifier: MIT
"""JSON Schemas for OSS-CRS configuration files, for editor support.

The schemas describe the files as written on disk, which differs from the
Pydantic models in a few places: CRS entries are top-level keys of a compose
file, ``crs_run_phase`` lists modules directly, ``target_build_phase`` may be a
bare list, and several rules live in Python validators. Those are expressed
here so an editor can flag the same mistakes ``oss-crs`` would.

One deliberate difference: unknown keys are rejected so editors catch typos
such as ``memroy:``. At runtime, Pydantic ignores unknown keys.

The generated files are committed under ``schemas/``; regenerate them with
``oss-crs schema --write`` (a unit test fails when they are out of date).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from pydantic.json_schema import models_json_schema

from .config.crs import CRSConfig, VALID_REQUIRED_INPUT_NAMES
from .config.crs_compose import (
    CRS_ENTRY_NAME_RE,
    CRSEntry,
    LLMConfig,
    ResourceConfig,
    RunEnv,
)

DRAFT = "https://json-schema.org/draft/2020-12/schema"
SCHEMA_BASE_URL = "https://raw.githubusercontent.com/ossf/oss-crs/main/schemas"
SCHEMAS_DIR = Path(__file__).resolve().parents[2] / "schemas"

# Mirrors of the Python validators (cpuset.py, memory.py, env_schema.py,
# config/mcp.py, config/crs.py). Kept as JSON Schema (ECMA-262) regexes.
CPUSET_PATTERN = r"^\s*\d+(-\d+)?(,\d+(-\d+)?)*\s*$"
MEMORY_PATTERN = r"^\s*\d+(\.\d+)?\s*([bB]|[kKmMgGtT][bB]?)\s*$"
ENV_KEY_PATTERN = r"^[A-Za-z_][A-Za-z0-9_]*$"
MCP_SERVER_NAME_PATTERN = r"^[A-Za-z0-9_]+$"
DOCKERFILE_PATTERN = r"^(oss-crs-infra:.+|.*Dockerfile.*)$"
NO_PARENT_DIR_PATTERN = r"^(?!.*\.\.).*$"
HCL_PATTERN = r"\.hcl$"
NON_BLANK_PATTERN = r"\S"

COMPOSE_RESERVED_KEYS = (
    "run_env",
    "docker_registry",
    "oss_crs_infra",
    "llm_config",
    "extra_ca_certs",
)

_PYDANTIC_NOISE = ("title",)


def _strip_noise(node: Any) -> Any:
    """Drop Pydantic's auto-generated titles; keep descriptions and defaults."""
    if isinstance(node, dict):
        return {
            k: _strip_noise(v)
            for k, v in node.items()
            if not (k in _PYDANTIC_NOISE and isinstance(v, str)) or k == "properties"
        }
    if isinstance(node, list):
        return [_strip_noise(v) for v in node]
    return node


def _close_objects(node: Any) -> None:
    """Reject unknown keys on every object that lists its properties."""
    if isinstance(node, dict):
        if (
            node.get("type") == "object"
            and "properties" in node
            and "additionalProperties" not in node
        ):
            node["additionalProperties"] = False
        for value in node.values():
            _close_objects(value)
    elif isinstance(node, list):
        for value in node:
            _close_objects(value)


def _env_map(description: str) -> dict:
    return {
        "type": "object",
        "description": description,
        "propertyNames": {"pattern": ENV_KEY_PATTERN},
        "additionalProperties": {"type": "string"},
    }


def _removed_key() -> dict:
    return {
        "deprecated": True,
        "description": "No longer used by OSS-CRS; this key is ignored and can "
        "be removed.",
    }


def _defs(*models: type) -> dict[str, Any]:
    _, schema = models_json_schema(
        [(model, "validation") for model in models],
        ref_template="#/$defs/{model}",
    )
    return _strip_noise(schema.get("$defs", {}))


# ---------------------------------------------------------------------------
# compose.yaml
# ---------------------------------------------------------------------------


def _patch_compose_defs(defs: dict[str, Any]) -> None:
    for name in ("ResourceConfig", "CRSEntry"):
        props = defs[name]["properties"]
        props["cpuset"].update(
            pattern=CPUSET_PATTERN,
            description="CPUs to pin to, e.g. '0-3' or '0,2,4-7'",
        )
        props["memory"].update(
            pattern=MEMORY_PATTERN,
            description="Memory limit, e.g. '8G', '512M' or '16GB'",
        )

    entry = defs["CRSEntry"]["properties"]
    entry["additional_env"] = {
        "anyOf": [
            _env_map("Extra environment variables for this CRS's containers"),
            {"type": "null"},
        ]
    }
    entry["mcp_servers"] = {
        "anyOf": [
            {
                "type": "array",
                "items": {"type": "string", "pattern": MCP_SERVER_NAME_PATTERN},
            },
            {"type": "null"},
        ],
        "description": "MCP servers (registry/mcp/<name>.yaml) exposed through "
        "the LiteLLM gateway; requires llm_config.litellm.mode: internal",
    }

    # CRSSource.validate_source: either url + ref, or local_path alone.
    defs["CRSSource"]["oneOf"] = [
        {
            "required": ["url", "ref"],
            "properties": {"url": {"type": "string"}, "ref": {"type": "string"}},
            "not": {"required": ["local_path"]},
        },
        {
            "required": ["local_path"],
            "properties": {"local_path": {"type": "string"}},
            "not": {"anyOf": [{"required": ["url"]}, {"required": ["ref"]}]},
        },
    ]

    # ExternalConfig: exactly one of url/url_env and one of key/key_env.
    external = defs["ExternalConfig"]
    external["allOf"] = [
        {"oneOf": [{"required": ["url"]}, {"required": ["url_env"]}]},
        {"oneOf": [{"required": ["key"]}, {"required": ["key_env"]}]},
    ]
    for key in ("url", "url_env", "key", "key_env"):
        external["properties"][key] = {"type": "string"}

    # LiteLLMConfig.validate_mode_blocks.
    litellm = defs["LiteLLMConfig"]
    litellm["allOf"] = [
        {
            "if": {"properties": {"mode": {"const": "internal"}}},
            "then": {"not": {"required": ["external"]}},
        },
        {
            "if": {"properties": {"mode": {"const": "external"}}},
            "then": {
                "required": ["external"],
                "not": {"required": ["internal"]},
            },
        },
    ]
    litellm["properties"]["internal"] = {"$ref": "#/$defs/InternalConfig"}
    litellm["properties"]["external"] = {"$ref": "#/$defs/ExternalConfig"}
    defs["InternalConfig"]["properties"]["config_path"] = {
        "type": "string",
        "description": "LiteLLM config file; defaults to the bundled config",
    }


def compose_schema() -> dict[str, Any]:
    """JSON Schema for a CRS compose file (``compose.yaml``)."""
    defs = _defs(ResourceConfig, CRSEntry, LLMConfig)
    _patch_compose_defs(defs)
    _close_objects(defs)

    reserved = list(COMPOSE_RESERVED_KEYS)
    schema: dict[str, Any] = {
        "$schema": DRAFT,
        "$id": f"{SCHEMA_BASE_URL}/compose.schema.json",
        "title": "OSS-CRS compose file",
        "description": "Top-level settings plus one entry per CRS, keyed by "
        "the CRS name. See docs/config/crs-compose.md.",
        "type": "object",
        "required": ["run_env", "docker_registry", "oss_crs_infra"],
        "properties": {
            "run_env": {"enum": [e.value for e in RunEnv]},
            "docker_registry": {"type": "string"},
            "oss_crs_infra": {
                "$ref": "#/$defs/ResourceConfig",
                "description": "CPUs and memory for the OSS-CRS infrastructure "
                "services",
            },
            "llm_config": {
                "anyOf": [
                    {"$ref": "#/$defs/LLMConfig"},
                    {
                        "type": "object",
                        "description": "Deprecated form of llm_config",
                        "required": ["litellm_config"],
                        "properties": {"litellm_config": {"type": "string"}},
                        "additionalProperties": False,
                    },
                    {"type": "null"},
                ]
            },
            "extra_ca_certs": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "description": "PEM bundle of extra trusted CAs for LLM "
                "endpoints; supports ~ and ${VAR}",
            },
        },
        "propertyNames": {
            "anyOf": [
                {"enum": reserved},
                {"pattern": CRS_ENTRY_NAME_RE.pattern},
            ],
        },
        "additionalProperties": {
            "$ref": "#/$defs/CRSEntry",
            "description": "A CRS entry. 'source' may be omitted for CRSs in "
            "registry/.",
        },
        "$defs": defs,
    }
    return schema


# ---------------------------------------------------------------------------
# oss-crs/crs.yaml
# ---------------------------------------------------------------------------


def _patch_crs_defs(defs: dict[str, Any]) -> None:
    defs["PreparePhase"]["properties"]["hcl"].update(
        pattern=HCL_PATTERN, description="Docker Buildx bake file (.hcl)"
    )

    for name in ("BuildConfig", "CRSRunPhaseModule"):
        props = defs[name]["properties"]
        props["dockerfile"].update(
            pattern=DOCKERFILE_PATTERN,
            description="Path relative to the CRS root, or oss-crs-infra:<module>",
        )
        props["additional_env"] = _env_map("Extra environment variables")
    defs["BuildConfig"]["properties"]["outputs"]["items"]["pattern"] = (
        NO_PARENT_DIR_PATTERN
    )

    # Keys OSS-CRS no longer reads but that published CRSs still carry. They
    # are accepted and marked deprecated (editors show a warning, not an error).
    defs["BuildConfig"]["properties"]["snapshot"] = _removed_key()
    defs["CRSRunPhaseModule"]["properties"]["run_snapshot"] = _removed_key()

    # TargetBuildPhase.parse_builds accepts a bare list or {builds: [...]}.
    builds = {"type": "array", "items": {"$ref": "#/$defs/BuildConfig"}}
    defs["TargetBuildPhase"] = {
        "description": defs["TargetBuildPhase"].get("description", ""),
        "anyOf": [
            builds,
            {
                "type": "object",
                "properties": {"builds": builds},
                "additionalProperties": False,
            },
        ],
    }
    # CRSRunPhase.parse_modules: modules are written directly under the key.
    defs["CRSRunPhase"] = {
        "description": "Run-phase modules, keyed by module name",
        "type": "object",
        "additionalProperties": {"$ref": "#/$defs/CRSRunPhaseModule"},
    }


def crs_schema() -> dict[str, Any]:
    """JSON Schema for a CRS's ``oss-crs/crs.yaml``."""
    top = _strip_noise(CRSConfig.model_json_schema(ref_template="#/$defs/{model}"))
    defs = top.pop("$defs")
    _patch_crs_defs(defs)

    props = top["properties"]
    props["version"].update(pattern=NON_BLANK_PATTERN)
    props["type"]["minItems"] = 1
    for key, items in (
        ("required_inputs", {"enum": sorted(VALID_REQUIRED_INPUT_NAMES)}),
        ("required_envs", {"type": "string", "pattern": ENV_KEY_PATTERN}),
        ("required_llms", {"type": "string"}),
    ):
        props[key] = {"anyOf": [{"type": "array", "items": items}, {"type": "null"}]}
    props["run"] = _removed_key()
    props["target_build_phase"] = {
        "anyOf": [{"$ref": "#/$defs/TargetBuildPhase"}, {"type": "null"}]
    }
    props["prepare_phase"] = {
        "anyOf": [{"$ref": "#/$defs/PreparePhase"}, {"type": "null"}]
    }

    schema: dict[str, Any] = {
        "$schema": DRAFT,
        "$id": f"{SCHEMA_BASE_URL}/crs.schema.json",
        "title": "OSS-CRS CRS configuration (oss-crs/crs.yaml)",
        "description": "See docs/config/crs.md.",
        **{k: v for k, v in top.items() if k != "description"},
        "$defs": defs,
    }
    _close_objects(schema)
    return schema


SCHEMAS = {
    "compose": ("compose.schema.json", compose_schema),
    "crs": ("crs.schema.json", crs_schema),
}


def render(name: str) -> str:
    """The schema as committed: stable key order, two-space indent, newline."""
    _, build = SCHEMAS[name]
    return json.dumps(build(), indent=2, sort_keys=True) + "\n"


def write_all(directory: Path | None = None) -> list[Path]:
    directory = directory or SCHEMAS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for name, (file_name, _) in SCHEMAS.items():
        path = directory / file_name
        path.write_text(render(name))
        written.append(path)
    return written


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def add_schema_command(subparsers) -> None:
    parser = subparsers.add_parser(
        "schema",
        help="Print the JSON Schema for compose.yaml or crs.yaml (editor support)",
    )
    parser.add_argument(
        "kind",
        nargs="?",
        choices=sorted(SCHEMAS),
        help="Which schema to print",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help=f"Regenerate every schema under {SCHEMAS_DIR.name}/ instead of printing",
    )


def handle_schema(args) -> bool:
    if args.write:
        for path in write_all():
            print(f"Wrote {path}")
        return True
    if not args.kind:
        print("Error: name a schema (compose or crs) or pass --write", file=sys.stderr)
        return False
    sys.stdout.write(render(args.kind))
    return True
