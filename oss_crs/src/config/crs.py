# SPDX-License-Identifier: MIT
import re
from pathlib import Path
from enum import Enum
from typing import Optional, Set

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from ..env_schema import ENV_KEY_PATTERN, validate_additional_env_keys
from .target import FuzzingEngine, TargetLanguage, TargetSanitizer, TargetArch

# Prefix for framework-provided infrastructure modules (e.g., "oss-crs-infra:default-builder")
OSS_CRS_INFRA_PREFIX = "oss-crs-infra:"


class PreparePhase(BaseModel):
    """Configuration for the prepare phase."""

    hcl: str

    @field_validator("hcl")
    @classmethod
    def validate_hcl(cls, v: str) -> str:
        if not v.endswith(".hcl"):
            raise ValueError("hcl file must have .hcl extension")
        return v


def _validate_dockerfile_value(v: Optional[str]) -> Optional[str]:
    """Validate a dockerfile field value.

    Accepts:
    - None (optional dockerfile)
    - Framework module reference: "oss-crs-infra:<module-name>"
    - File path containing "Dockerfile" or ending with ".Dockerfile"
    """
    if v is None:
        return None
    if v.startswith(OSS_CRS_INFRA_PREFIX):
        module_name = v[len(OSS_CRS_INFRA_PREFIX) :]
        if not module_name:
            raise ValueError("oss-crs-infra: module name cannot be empty")
        return v
    if not v.endswith(".Dockerfile") and "Dockerfile" not in v:
        raise ValueError(
            "must be a valid Dockerfile path or oss-crs-infra:<module> reference"
        )
    return v


class BuildConfig(BaseModel):
    """Configuration for a single build step.

    The dockerfile field is always required — use an oss-crs-infra:<module>
    reference for framework-provided builds (e.g., oss-crs-infra:default-builder).
    """

    name: str
    dockerfile: str
    outputs: list[str] = Field(default_factory=list)
    additional_env: dict[str, str] = Field(default_factory=dict)

    @field_validator("dockerfile")
    @classmethod
    def validate_dockerfile(cls, v: str) -> str:
        result = _validate_dockerfile_value(v)
        assert result is not None
        return result

    @field_validator("outputs")
    @classmethod
    def validate_outputs(cls, v: list[str]) -> list[str]:
        for output in v:
            if ".." in output:
                raise ValueError(f"output path cannot contain '..': {output}")
        return v

    @field_validator("additional_env")
    @classmethod
    def validate_additional_env(cls, v: dict[str, str]) -> dict[str, str]:
        return validate_additional_env_keys(v, scope="BuildConfig.additional_env")


class TargetBuildPhase(BaseModel):
    """Configuration for the target build phase."""

    builds: list[BuildConfig] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def parse_builds(cls, data) -> dict:
        """Parse builds from raw dictionary data."""
        # Handle bare list format (backward compat)
        if isinstance(data, list):
            return {"builds": data}
        if isinstance(data, dict):
            return data
        raise ValueError("target_build_phase must be a list or dict")


class CRSRunPhaseModule(BaseModel):
    """Configuration for a single CRS run phase module.

    A module's run image is always *prebuilt* by the framework and consumed
    read-only at run time. The build phase is selected by ``target_dependent``:

    - ``target_dependent: true`` (default): the image depends on the specific target
      (e.g. ``FROM ${target_base_image}``) and is built during the
      build-target phase, keyed by the target hash. Its tag is derived as
      ``oss-crs-runner:<crs>-<module>-<target_hash>``.
    - ``target_dependent: false``: the image is target-independent and is built
      once during the prepare phase. Its tag is derived by the framework as
      ``oss-crs-runner:<crs>-<module>``.

    ``dockerfile`` is always required and may be a file path or an
    ``oss-crs-infra:<module>`` reference.
    """

    dockerfile: str
    target_dependent: bool = True
    additional_env: dict[str, str] = Field(default_factory=dict)

    @field_validator("dockerfile")
    @classmethod
    def validate_dockerfile(cls, v: str) -> str:
        result = _validate_dockerfile_value(v)
        assert result is not None
        return result

    @field_validator("additional_env")
    @classmethod
    def validate_additional_env(cls, v: dict[str, str]) -> dict[str, str]:
        return validate_additional_env_keys(v, scope="CRSRunPhaseModule.additional_env")


class CRSRunPhase(BaseModel):
    """Configuration for the CRS run phase."""

    modules: dict[str, CRSRunPhaseModule] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def parse_modules(cls, data: dict) -> dict:
        """Parse modules from raw dictionary data."""
        return {"modules": {k: v for k, v in data.items()}}


class TargetMode(Enum):
    FULL = "full"
    DELTA = "delta"


# TODO: Decouple CRS supported-target defaults from TargetConfig enum definitions.
DEFAULT_SUPPORTED_SANITIZERS = frozenset(
    {
        TargetSanitizer.ASAN,
        TargetSanitizer.MSAN,
        TargetSanitizer.UBSAN,
    }
)

DEFAULT_SUPPORTED_ARCHITECTURES = frozenset(
    {
        TargetArch.X86_64,
        TargetArch.I386,
    }
)

DEFAULT_SUPPORTED_ENGINES = frozenset(
    {
        FuzzingEngine.LIBFUZZER,
        FuzzingEngine.AFL,
        FuzzingEngine.HONGGFUZZ,
        FuzzingEngine.CENTIPEDE,
    }
)


class SupportedTarget(BaseModel):
    """Configuration for supported targets."""

    mode: Set[TargetMode]
    language: Set[TargetLanguage]
    sanitizer: Set[TargetSanitizer] = Field(
        default_factory=lambda: set(DEFAULT_SUPPORTED_SANITIZERS)
    )
    architecture: Set[TargetArch] = Field(
        default_factory=lambda: set(DEFAULT_SUPPORTED_ARCHITECTURES)
    )
    fuzzing_engine: Set[FuzzingEngine] = Field(
        default_factory=lambda: set(DEFAULT_SUPPORTED_ENGINES)
    )


class CRSType(Enum):
    BUG_FINDING = "bug-finding"
    BUG_FIXING = "bug-fixing"
    BUG_FIXING_ENSEMBLE = "bug-fixing-ensemble"
    BUG_FINDING_TRIAGE = "bug-finding-triage"
    SEED_FILTER = "seed-filter"
    HARNESS_GEN = "harness-gen"
    AUDITING = "auditing"


VALID_REQUIRED_INPUT_NAMES: set[str] = {
    "diff",
    "pov",
    "seed",
    "bug-candidate",
    "report",
    "patch",
}

# Accepted shape for a required_llms entry: a LiteLLM model name / alias
# (model_name in a litellm config, or an OpenAI-compatible model id such as
# "gpt-4o", "us.anthropic.claude-3-7-sonnet", "llama3.2:latest", or
# "registry.io/org/model"). Whitespace, empty strings, URLs, and control
# characters never appear in real model names and would only surface later as
# a confusing "not defined in the LiteLLM config" launch failure.
LLM_MODEL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-/:+~@]*$")


class CRSConfig(BaseModel):
    """Root configuration for a CRS."""

    name: str
    type: Set[CRSType]
    version: str
    docker_registry: str = ""
    prepare_phase: Optional[PreparePhase] = None
    target_build_phase: Optional[TargetBuildPhase] = None

    crs_run_phase: CRSRunPhase
    supported_target: SupportedTarget

    required_llms: Optional[list[str]] = Field(default=None)
    required_inputs: Optional[list[str]] = Field(default=None)
    required_envs: Optional[list[str]] = Field(default=None)

    @property
    def is_bug_fixing(self) -> bool:
        return (
            CRSType.BUG_FIXING in self.type or CRSType.BUG_FIXING_ENSEMBLE in self.type
        )

    @property
    def is_bug_fixing_ensemble(self) -> bool:
        return CRSType.BUG_FIXING_ENSEMBLE in self.type

    @property
    def is_triage(self) -> bool:
        return CRSType.BUG_FINDING_TRIAGE in self.type

    @property
    def is_seed_filter(self) -> bool:
        return CRSType.SEED_FILTER in self.type

    @property
    def is_harness_gen(self) -> bool:
        return CRSType.HARNESS_GEN in self.type

    @property
    def is_auditing(self) -> bool:
        return CRSType.AUDITING in self.type

    @field_validator("version")
    @classmethod
    def validate_version(cls, v: str) -> str:
        # TODO: Improve version validation if needed
        v = v.strip()  # Remove leading/trailing whitespace
        if not v:
            raise ValueError("version cannot be empty")
        return v

    @field_validator("docker_registry")
    @classmethod
    def validate_docker_registry(cls, v: str) -> str:
        # TODO: Improve docker_registry validation if needed
        return v.strip()

    @field_validator("required_llms")
    @classmethod
    def validate_required_llms(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return v
        invalid: list[str] = []
        names: list[str] = []
        for name in v:
            stripped = name.strip()
            # "//" only ever appears in URLs (e.g. an accidentally pasted
            # base_url); real model names never contain consecutive slashes.
            if (
                not stripped
                or "//" in stripped
                or not LLM_MODEL_NAME_PATTERN.match(stripped)
            ):
                invalid.append(name)
                continue
            names.append(stripped)
        if invalid:
            raise ValueError(
                f"Invalid LLM model names: {sorted(set(invalid))}. "
                "Each entry must be a non-empty model name/alias with no "
                "whitespace or URLs, starting with an alphanumeric and using "
                "only characters from [A-Za-z0-9._-/:+~@]"
            )
        return list(set(names))

    @field_validator("required_inputs")
    @classmethod
    def validate_required_inputs(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return v
        invalid = set(v) - VALID_REQUIRED_INPUT_NAMES
        if invalid:
            raise ValueError(
                f"Unknown input names: {sorted(invalid)}. "
                f"Valid names: {sorted(VALID_REQUIRED_INPUT_NAMES)}"
            )
        return list(set(v))  # Remove duplicates

    @field_validator("required_envs")
    @classmethod
    def validate_required_envs(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return v
        invalid = [name for name in v if not ENV_KEY_PATTERN.match(str(name))]
        if invalid:
            raise ValueError(
                f"Invalid environment variable names: {sorted(set(invalid))}. "
                "Expected pattern: [A-Za-z_][A-Za-z0-9_]*"
            )
        return list(set(v))  # Remove duplicates

    @classmethod
    def from_yaml(cls, yaml_content: str) -> "CRSConfig":
        """Parse CRS config from YAML string."""
        data = yaml.safe_load(yaml_content)
        return cls.from_dict(data)

    @classmethod
    def from_yaml_file(cls, filepath: Path) -> "CRSConfig":
        """Parse CRS config from YAML file."""
        with open(filepath.resolve(), "r") as f:
            return cls.from_yaml(f.read())

    @classmethod
    def from_dict(cls, data: dict) -> "CRSConfig":
        """Parse CRS config from dictionary."""
        return cls.model_validate(data)


if __name__ == "__main__":
    import sys

    config = CRSConfig.from_yaml_file(Path(sys.argv[1]))
    print(config)
