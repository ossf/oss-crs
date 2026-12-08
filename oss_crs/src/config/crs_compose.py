# SPDX-License-Identifier: MIT
import hashlib
import re
import json
from enum import Enum
from pathlib import Path
from typing import Any, Optional
from pydantic import BaseModel, Field, field_validator, model_validator
import yaml

from ..cpuset import parse_cpuset, map_cpuset, create_cpu_mapping
from ..env_schema import validate_additional_env_keys
from ..memory import parse_memory
from .mcp import mcp_gateway_name, validate_mcp_server_name

CRS_ENTRY_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


class CRSSource(BaseModel):
    """Source configuration for a CRS entry."""

    url: Optional[str] = None
    ref: Optional[str] = None
    local_path: Optional[str] = None

    @model_validator(mode="after")
    def validate_source(self):
        if self.local_path is not None:
            if self.url is not None or self.ref is not None:
                raise ValueError("'local_path' cannot be combined with 'url' or 'ref'")
        if self.url is not None:
            if self.local_path is not None:
                raise ValueError("'url' cannot be combined with 'local_path'")
            if self.ref is None:
                raise ValueError("'ref' is required when 'url' is provided")
        if self.url is None and self.local_path is None:
            raise ValueError("Either 'url' or 'local_path' must be provided")

        return self


REPO_ROOT = Path(__file__).resolve().parents[3]
REGISTRY_DIR = REPO_ROOT / "registry"


def resolve_registry_local_path(local_path: str, repo_root: Path = REPO_ROOT) -> Path:
    """Resolve a registry entry's ``local_path``.

    Registry files ship with the repository, so a relative path is taken
    relative to the repository root rather than the caller's working directory.
    """
    path = Path(local_path).expanduser()
    return path if path.is_absolute() else (repo_root / path).resolve()


def resolve_source_from_registry(
    crs_name: str, registry_dir: Path = REGISTRY_DIR
) -> CRSSource:
    """Resolve CRS source from the registry directory.

    Looks up registry/<crs-name>.yaml and returns a CRSSource. A relative
    ``local_path`` is resolved against the repository root.
    """
    registry_file = registry_dir / f"{crs_name}.yaml"
    if not registry_file.exists():
        raise ValueError(
            f"CRS '{crs_name}' has no 'source' and is not in the registry. "
            f"Expected registry file: {registry_file}"
        )
    with open(registry_file) as f:
        data = yaml.safe_load(f)
    source_data = data.get("source")
    if source_data is None:
        raise ValueError(f"Registry file {registry_file} is missing 'source' field")
    source = CRSSource(**source_data)
    if source.local_path is not None:
        source.local_path = str(resolve_registry_local_path(source.local_path))
    return source


class ResourceConfig(BaseModel):
    """Base resource configuration with cpuset and memory."""

    cpuset: str
    memory: str
    llm_budget: Optional[int] = Field(default=None, gt=0)

    @field_validator("cpuset")
    @classmethod
    def validate_cpuset(cls, v: str) -> str:
        parse_cpuset(v)
        return v

    @field_validator("memory")
    @classmethod
    def validate_memory(cls, v: str) -> str:
        parse_memory(v)
        return v


class CRSEntry(ResourceConfig):
    """Configuration for a single CRS entry.

    When 'source' is omitted, it will be resolved from the registry
    during CRSComposeConfig.from_dict() using the CRS entry name.
    """

    source: Optional[CRSSource] = None
    additional_env: dict[str, str] = Field(default_factory=dict)
    mcp_servers: Optional[list[str]] = None

    @field_validator("mcp_servers")
    @classmethod
    def validate_mcp_servers(cls, names: Optional[list[str]]) -> Optional[list[str]]:
        for name in names or []:
            validate_mcp_server_name(name)
        return names

    @field_validator("additional_env", mode="before")
    @classmethod
    def coerce_none_env(cls, v):
        return v if v is not None else {}

    @field_validator("additional_env")
    @classmethod
    def validate_additional_env(cls, v: dict[str, str]) -> dict[str, str]:
        return validate_additional_env_keys(v, scope="CRSEntry.additional_env")


class RunEnv(Enum):
    LOCAL = "local"
    AZURE = "azure"


class LLMConfig(BaseModel):
    """Configuration for LLMs used in CRS."""

    class LiteLLMConfig(BaseModel):
        class Mode(Enum):
            INTERNAL = "internal"
            EXTERNAL = "external"

        class InternalConfig(BaseModel):
            config_path: Optional[str] = None

            @field_validator("config_path")
            @classmethod
            def validate_config_path(cls, v: Optional[str]) -> Optional[str]:
                if v is None:
                    return None
                path = Path(v).expanduser().resolve()
                if not path.exists():
                    raise ValueError(f"config_path does not exist: '{v}'")
                if not path.is_file():
                    raise ValueError(f"config_path is not a file: '{v}'")
                return str(path)

        class ExternalConfig(BaseModel):
            url: Optional[str] = None
            url_env: Optional[str] = None
            key: Optional[str] = None
            key_env: Optional[str] = None

            @model_validator(mode="after")
            def validate_external_fields(self):
                if (self.url is None) == (self.url_env is None):
                    raise ValueError(
                        "litellm.external must set exactly one of 'url' or 'url_env'"
                    )
                if (self.key is None) == (self.key_env is None):
                    raise ValueError(
                        "litellm.external must set exactly one of 'key' or 'key_env'"
                    )
                return self

        mode: Mode
        model_check: bool = True
        internal: Optional[InternalConfig] = None
        external: Optional[ExternalConfig] = None

        @model_validator(mode="after")
        def validate_mode_blocks(self):
            if self.mode == self.Mode.INTERNAL:
                if self.external is not None:
                    raise ValueError(
                        "litellm.external cannot be set when litellm.mode=internal"
                    )
            if self.mode == self.Mode.EXTERNAL:
                if self.external is None:
                    raise ValueError(
                        "litellm.external is required when litellm.mode=external"
                    )
                if self.internal is not None:
                    raise ValueError(
                        "litellm.internal cannot be set when litellm.mode=external"
                    )
            return self

    litellm: LiteLLMConfig


class CRSComposeConfig(BaseModel):
    """Root configuration for CRS Compose."""

    run_env: RunEnv
    docker_registry: str
    oss_crs_infra: ResourceConfig
    crs_entries: dict[str, CRSEntry] = Field(default_factory=dict)
    llm_config: Optional[LLMConfig] = None
    # Host path to a PEM bundle of additional trusted CAs, for endpoints whose
    # chain is valid but rooted in an internal CA. Supports ~ and ${VAR}.
    extra_ca_certs: Optional[str] = None

    @model_validator(mode="after")
    def validate_mcp_servers_require_internal_llm(self):
        users = sorted(
            name for name, entry in self.crs_entries.items() if entry.mcp_servers
        )
        if users:
            if (
                self.llm_config is None
                or self.llm_config.litellm.mode != self.llm_config.litellm.Mode.INTERNAL
            ):
                raise ValueError(
                    f"'mcp_servers' requires 'llm_config.litellm.mode: internal' "
                    f"(set by: {', '.join(users)})"
                )
        return self

    @model_validator(mode="after")
    def validate_mcp_gateway_names(self):
        owners: dict[str, str] = {}
        for crs_name, entry in self.crs_entries.items():
            for server_name in entry.mcp_servers or []:
                gateway_name = mcp_gateway_name(crs_name, server_name)
                if gateway_name in owners:
                    raise ValueError(
                        f"Duplicate MCP gateway name {gateway_name!r} for "
                        f"{owners[gateway_name]!r} and {crs_name!r}"
                    )
                owners[gateway_name] = crs_name
        return self

    @field_validator("docker_registry")
    @classmethod
    def validate_docker_registry(cls, v: str) -> str:
        # TODO: Add more robust validation for docker registry URL if needed
        return v

    @field_validator("crs_entries")
    @classmethod
    def validate_crs_entries_keys(cls, v: dict[str, CRSEntry]) -> dict[str, CRSEntry]:
        invalid_keys = [key for key in v if not CRS_ENTRY_NAME_RE.fullmatch(key)]
        if invalid_keys:
            raise ValueError(
                "CRS entry names must start with a letter or digit and "
                "contain only letters, digits, hyphens, and underscores "
                f"(max 128 characters). Invalid names: {', '.join(invalid_keys)}"
            )
        return v

    @classmethod
    def from_yaml(cls, yaml_content: str) -> "CRSComposeConfig":
        """Parse CRS Compose config from YAML string."""
        data = yaml.safe_load(yaml_content)
        return cls.from_dict(data)

    @classmethod
    def from_yaml_file(cls, filepath: str | Path) -> "CRSComposeConfig":
        """Parse CRS Compose config from YAML file."""
        with open(Path(filepath), "r") as f:
            return cls.from_yaml(f.read())

    @classmethod
    def from_dict(cls, data: dict) -> "CRSComposeConfig":
        """Parse CRS Compose config from dictionary."""
        RUN_ENV = "run_env"
        DOCKER_REGISTRY = "docker_registry"
        OSS_CRS_INFRA = "oss_crs_infra"
        LLM_CONFIG = "llm_config"
        EXTRA_CA_CERTS = "extra_ca_certs"
        run_env = data.get(RUN_ENV)
        docker_registry = data.get(DOCKER_REGISTRY)
        oss_crs_infra = data.get(OSS_CRS_INFRA)
        llm_config = data.get(LLM_CONFIG)
        if "mcp_servers" in data:
            raise ValueError(
                "Top-level 'mcp_servers' was moved per-CRS: place "
                "'mcp_servers:' under each CRS entry instead."
            )
        # Backward compatibility: old llm_config format
        # llm_config:
        #   litellm_config: /path/to/config.yaml
        if isinstance(llm_config, dict) and "litellm" not in llm_config:
            if "litellm_config" in llm_config:
                llm_config = {
                    "litellm": {
                        "mode": "internal",
                        "internal": {
                            "config_path": llm_config["litellm_config"],
                        },
                    }
                }

        reserved_keys = {
            RUN_ENV,
            DOCKER_REGISTRY,
            OSS_CRS_INFRA,
            LLM_CONFIG,
            EXTRA_CA_CERTS,
        }
        crs_entries = {
            key: value for key, value in data.items() if key not in reserved_keys
        }

        payload: dict[str, Any] = {
            RUN_ENV: run_env,
            DOCKER_REGISTRY: docker_registry,
            OSS_CRS_INFRA: oss_crs_infra,
            "crs_entries": crs_entries,
            LLM_CONFIG: llm_config,
            EXTRA_CA_CERTS: data.get(EXTRA_CA_CERTS),
        }
        config = cls.model_validate(payload)

        # Resolve missing sources from registry
        for name, entry in config.crs_entries.items():
            if entry.source is None:
                entry.source = resolve_source_from_registry(name)

        return config

    def md5_hash(self) -> str:
        """Compute MD5 hash of the configuration."""
        config_json = self.model_dump(exclude_none=True, mode="json")
        config_json = remove_keys(
            config_json,
            [
                "cpuset",
                "llm_budget",
                "memory",
                "additional_env",
                "llm_config",
                # A host-specific trust anchor must not relocate the workdir.
                "extra_ca_certs",
            ],
        )
        config_json = json.dumps(config_json)
        return hashlib.md5(config_json.encode()).hexdigest()[:12]

    def to_dict(self) -> dict:
        """Convert config to dictionary suitable for YAML output.

        Flattens crs_entries back to top-level keys (inverse of from_dict).
        Uses Pydantic's model_dump for serialization, then restructures for YAML format.
        """
        # Use Pydantic's model_dump for serialization
        # - mode='json': converts enums to values
        # - exclude_none=True: omits None fields
        # - exclude_defaults=True: omits fields with default values (e.g., empty additional_env)
        raw = self.model_dump(exclude_none=True, exclude_defaults=True, mode="json")

        # Extract and remove crs_entries - they'll be flattened to top-level
        crs_entries = raw.pop("crs_entries", {})

        # Flatten CRS entries to top-level keys
        for name, entry in crs_entries.items():
            raw[name] = entry

        return raw

    def to_yaml(self) -> str:
        """Serialize config to YAML string."""
        return yaml.dump(self.to_dict(), default_flow_style=False, sort_keys=False)

    def to_yaml_file(self, filepath: Path) -> None:
        """Write config to YAML file."""
        filepath.parent.mkdir(parents=True, exist_ok=True)
        with open(filepath, "w") as f:
            f.write(self.to_yaml())

    def map_cpus(self, cpus_pool: str) -> None:
        """Map virtual cpusets to a real CPU pool in-place.

        Args:
            cpus_pool: Real CPU pool to map to (e.g., '20-31' or '1-3,5,8-11')

        Raises:
            ValueError: If cpus_pool format is invalid or pool is too small
        """
        # Validate cpus_pool format
        parse_cpuset(cpus_pool)

        # Collect all cpusets from config
        all_cpusets = [self.oss_crs_infra.cpuset]
        for entry in self.crs_entries.values():
            all_cpusets.append(entry.cpuset)

        # Create and apply mapping
        cpu_mapping = create_cpu_mapping(all_cpusets, cpus_pool)
        self.oss_crs_infra.cpuset = map_cpuset(self.oss_crs_infra.cpuset, cpu_mapping)
        for entry in self.crs_entries.values():
            entry.cpuset = map_cpuset(entry.cpuset, cpu_mapping)


def remove_keys(d, keys_to_remove):
    if isinstance(d, dict):
        return {
            k: remove_keys(v, keys_to_remove)
            for k, v in d.items()
            if k not in keys_to_remove
        }
    elif isinstance(d, list):
        return [remove_keys(item, keys_to_remove) for item in d]
    return d


class CRSComposeEnv:
    def __init__(self, run_env: RunEnv):
        self.run_env = run_env

    def get_env(self) -> dict[str, str]:
        return {"type": self.run_env.value}


if __name__ == "__main__":
    import sys

    config = CRSComposeConfig.from_yaml_file(sys.argv[1])
    print(config)
