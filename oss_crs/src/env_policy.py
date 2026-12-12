# SPDX-License-Identifier: MIT
from dataclasses import dataclass
import re
from typing import Iterator, Mapping

from .ca_certs import ca_env
from .env_schema import (
    RESERVED_SYSTEM_EXACT,
    RESERVED_SYSTEM_PREFIXES,
    is_reserved_system_key,
)

# OSS-Fuzz env vars that must be set in every build/test container.
# Mapping: env var name -> target_env dict key.
OSS_FUZZ_TARGET_ENV = {
    "FUZZING_ENGINE": "engine",
    "SANITIZER": "sanitizer",
    "ARCHITECTURE": "architecture",
    "FUZZING_LANGUAGE": "language",
}

ENV_BRACED_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?+])(.*))?\Z", re.S)
ENV_BARE_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")


@dataclass
class EnvPlan:
    effective_env: dict[str, str]
    warnings: list[str]


def _scan_references(text: str) -> Iterator[tuple[str, str | None, str]]:
    """Yield (name, operator, payload) for every shell reference in text.

    Braces are counted rather than matched with a single regex, so a default
    may itself contain a braced reference: `${A:-${B}}`. An escaped `$$` is
    skipped, and a reference that is never closed is left alone.
    """
    index = 0
    length = len(text)
    while index < length:
        if text[index] != "$" or (index > 0 and text[index - 1] == "$"):
            index += 1
            continue
        if index + 1 < length and text[index + 1] == "{":
            depth = 0
            cursor = index + 1
            while cursor < length:
                if text[cursor] == "{":
                    depth += 1
                elif text[cursor] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                cursor += 1
            if cursor >= length:
                index += 1
                continue
            match = ENV_BRACED_RE.match(text[index + 2 : cursor])
            if match:
                yield match.group(1), match.group(2), match.group(3) or ""
            index = cursor + 1
            continue
        match = ENV_BARE_RE.match(text, index)
        if match:
            yield match.group(1), None, ""
            index = match.end()
            continue
        index += 1


def unresolved_env_references(value: object, host_envs: set[str]) -> set[str]:
    """Return host env names referenced by value that are not available now."""
    unresolved: set[str] = set()
    pending = [str(value)]
    while pending:
        for env_name, operator, payload in _scan_references(pending.pop()):
            if operator in ("-", ":-", "+", ":+"):
                # The default (or alternate) text of an optional reference is
                # only expanded when the reference itself is missing or set,
                # but the variables it names still have to resolve at that
                # point. Scan it so `${TOKEN:-$FALLBACK}` does not pass as
                # resolved while FALLBACK is absent from the host environment.
                if payload:
                    pending.append(payload)
                continue
            if env_name not in host_envs:
                unresolved.add(env_name)
    return unresolved


def additional_env_value_is_resolved(value: object, host_envs: set[str]) -> bool:
    """Return whether a compose additional_env value can be resolved now."""
    return not unresolved_env_references(value, host_envs)


def _merge_envs(*env_maps: Mapping[str, str] | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    for env_map in env_maps:
        if not env_map:
            continue
        merged.update({k: str(v) for k, v in env_map.items()})
    return merged


def _resolve_env(
    *,
    phase: str,
    base_env: Mapping[str, str] | None,
    user_layers: list[Mapping[str, str] | None],
    system_env: Mapping[str, str] | None,
    scope: str,
) -> EnvPlan:
    base = _merge_envs(base_env)
    user = _merge_envs(*user_layers)
    system = _merge_envs(system_env)

    warnings: list[str] = []
    reserved_attempts = sorted(key for key in user if is_reserved_system_key(key))
    if reserved_attempts:
        warning_keys = ", ".join(reserved_attempts)
        warnings.append(
            f"ENV001 [{phase}/{scope}] Reserved keys were provided; framework-owned values override user-provided values: {warning_keys}"
        )
    unknown_reserved = sorted(
        key
        for key in user
        if any(key.startswith(prefix) for prefix in RESERVED_SYSTEM_PREFIXES)
        and key not in system
    )
    if unknown_reserved:
        warnings.append(
            f"ENV002 [{phase}/{scope}] User provided reserved namespace keys not owned by this phase: "
            + ", ".join(unknown_reserved)
        )

    effective = dict(base)
    effective.update(user)
    # Reserved exact keys should always be final when present in base.
    for key in RESERVED_SYSTEM_EXACT:
        if key in base:
            effective[key] = base[key]
    # Reserved system keys are always final.
    effective.update(system)
    return EnvPlan(effective_env=effective, warnings=warnings)


def build_prepare_env(
    *,
    base_env: Mapping[str, str],
    crs_additional_env: Mapping[str, str] | None,
    version: str,
    scope: str,
) -> EnvPlan:
    return _resolve_env(
        phase="prepare",
        base_env=base_env,
        user_layers=[crs_additional_env],
        system_env={"VERSION": version},
        scope=scope,
    )


def build_target_builder_env(
    *,
    target_env: Mapping[str, str],
    run_env_type: str,
    build_id: str,
    crs_additional_env: Mapping[str, str] | None,
    build_additional_env: Mapping[str, str] | None,
    harness: str | None = None,
    include_fetch_dir: bool = False,
    scope: str,
) -> EnvPlan:
    base_env = {
        "HELPER": "True",
        "RUN_FUZZER_MODE": "interactive",
        **{k: target_env[v] for k, v in OSS_FUZZ_TARGET_ENV.items()},
        "PROJECT_NAME": target_env["name"],
    }
    system_env = {
        "OSS_CRS_RUN_ENV_TYPE": run_env_type,
        "OSS_CRS_CURRENT_PHASE": "build-target",
        "OSS_CRS_BUILD_ID": build_id,
        "OSS_CRS_BUILD_OUT_DIR": "/OSS_CRS_BUILD_OUT_DIR",
        "OSS_CRS_TARGET": target_env["name"],
        "OSS_CRS_PROJ_PATH": "/OSS_CRS_PROJ_PATH",
        "OSS_CRS_TARGET_PROJ_DIR": "/OSS_CRS_PROJ_PATH",
        "OSS_CRS_REPO_PATH": target_env["repo_path"],
        "OSS_CRS_FUZZ_PROJ": "/OSS_CRS_FUZZ_PROJ",
        "OSS_CRS_TARGET_SOURCE": "/OSS_CRS_TARGET_SOURCE",
    }
    if harness:
        system_env["OSS_CRS_TARGET_HARNESS"] = harness
    if include_fetch_dir:
        system_env["OSS_CRS_FETCH_DIR"] = "/OSS_CRS_FETCH_DIR"
    return _resolve_env(
        phase="build",
        base_env=base_env,
        # Keep user (compose entry) precedence consistent across phases.
        # build_additional_env from crs.yaml acts as default/fallback.
        user_layers=[build_additional_env, crs_additional_env],
        system_env=system_env,
        scope=scope,
    )


def build_run_service_env(
    *,
    target_env: Mapping[str, str],
    sanitizer: str,
    run_env_type: str,
    crs_name: str,
    module_name: str,
    run_id: str,
    cpuset: str,
    memory_limit: str,
    module_additional_env: Mapping[str, str] | None,
    crs_additional_env: Mapping[str, str] | None,
    scope: str,
    harness: str | None = None,
    source_only: bool = False,
    include_fetch_dir: bool = False,
    llm_api_url: str | None = None,
    llm_api_key: str | None = None,
    extra_ca_mounted: bool = False,
) -> EnvPlan:
    base_env = {}
    if not source_only:
        base_env["HELPER"] = "True"
        base_env["RUN_FUZZER_MODE"] = "interactive"
        # SANITIZER is excluded: its value always comes from the resolved
        # sanitizer argument below, never from target_env.
        base_env.update(
            {
                k: target_env[v]
                for k, v in OSS_FUZZ_TARGET_ENV.items()
                if k != "SANITIZER"
            }
        )
        base_env["SANITIZER"] = sanitizer
    base_env["PROJECT_NAME"] = target_env["name"]
    if extra_ca_mounted:
        # Values name the in-container mount point, not the host path.
        # base_env, not system_env: a CRS that manages its own trust store can
        # still override these via additional_env.
        base_env.update(ca_env())
    # Preserve existing behavior: module env first, CRS env last.
    system_env = {
        "OSS_CRS_RUN_ENV_TYPE": run_env_type,
        "OSS_CRS_CURRENT_PHASE": "run",
        "OSS_CRS_NAME": crs_name,
        "OSS_CRS_SERVICE_NAME": f"{crs_name}_{module_name}",
        "OSS_CRS_TARGET": target_env["name"],
        "OSS_CRS_RUN_ID": run_id,
        "OSS_CRS_CPUSET": cpuset,
        "OSS_CRS_MEMORY_LIMIT": memory_limit,
        "OSS_CRS_SUBMIT_DIR": "/OSS_CRS_SUBMIT_DIR",
        "OSS_CRS_SHARED_DIR": "/OSS_CRS_SHARED_DIR",
        "OSS_CRS_LOG_DIR": "/OSS_CRS_LOG_DIR",
        "OSS_CRS_TARGET_SOURCE": "/OSS_CRS_TARGET_SOURCE",
    }
    if source_only:
        system_env["OSS_CRS_REPO_PATH"] = "/OSS_CRS_TARGET_SOURCE"
    else:
        system_env["OSS_CRS_PROJ_PATH"] = "/OSS_CRS_PROJ_PATH"
        system_env["OSS_CRS_REPO_PATH"] = target_env["repo_path"]
        system_env["OSS_CRS_BUILD_OUT_DIR"] = "/OSS_CRS_BUILD_OUT_DIR"
        system_env["OSS_CRS_REBUILD_OUT_DIR"] = "/OSS_CRS_REBUILD_OUT_DIR"
        system_env["BUILDER_MODULE"] = "builder-sidecar"
        system_env["OSS_CRS_FUZZ_PROJ"] = "/OSS_CRS_FUZZ_PROJ"
    if harness:
        system_env["OSS_CRS_TARGET_HARNESS"] = harness
    if include_fetch_dir:
        system_env["OSS_CRS_FETCH_DIR"] = "/OSS_CRS_FETCH_DIR"
    if llm_api_url:
        system_env["OSS_CRS_LLM_API_URL"] = llm_api_url
    if llm_api_key:
        system_env["OSS_CRS_LLM_API_KEY_FILE"] = "/run/secrets/oss_crs_llm_api_key"

    return _resolve_env(
        phase="run",
        base_env=base_env,
        user_layers=[module_additional_env, crs_additional_env],
        system_env=system_env,
        scope=scope,
    )
