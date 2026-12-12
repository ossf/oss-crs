# SPDX-License-Identifier: MIT
from oss_crs.src.env_policy import (
    additional_env_value_is_resolved,
    build_prepare_env,
    build_run_service_env,
    build_target_builder_env,
    unresolved_env_references,
)


def test_prepare_env_keeps_version_pinned() -> None:
    plan = build_prepare_env(
        base_env={"PATH": "/bin"},
        crs_additional_env={"VERSION": "user-version"},
        version="1.2.3",
        scope="test:prepare",
    )
    assert plan.effective_env["VERSION"] == "1.2.3"
    assert any("ENV001" in warning for warning in plan.warnings)


def test_additional_env_value_resolution_reports_unset_references() -> None:
    host_envs = {"SET_TOKEN"}

    assert additional_env_value_is_resolved("${SET_TOKEN}", host_envs)
    assert additional_env_value_is_resolved("${OPTIONAL_TOKEN:-fallback}", host_envs)
    assert additional_env_value_is_resolved("$$ESCAPED_TOKEN", host_envs)
    assert not additional_env_value_is_resolved("${MISSING_TOKEN}", host_envs)
    assert unresolved_env_references("${MISSING_TOKEN}-${SET_TOKEN}", host_envs) == {
        "MISSING_TOKEN"
    }


def test_optional_reference_scans_its_default_for_unset_variables() -> None:
    """A fallback default still has to resolve when the fallback is used."""
    host_envs = {"SET_TOKEN"}

    assert unresolved_env_references(
        "${MISSING_TOKEN:-$FALLBACK_TOKEN}", host_envs
    ) == {"FALLBACK_TOKEN"}
    assert unresolved_env_references("${MISSING_TOKEN:-$SET_TOKEN}", host_envs) == set()
    assert (
        unresolved_env_references("${MISSING_TOKEN:-plain-default}", host_envs) == set()
    )
    # Nested defaults recurse, bare and braced.
    assert unresolved_env_references("${A:-${B:-$DEEP_TOKEN}}", host_envs) == {
        "DEEP_TOKEN"
    }
    assert unresolved_env_references(
        "${MISSING_TOKEN:-${FALLBACK_TOKEN}}", host_envs
    ) == {"FALLBACK_TOKEN"}
    assert unresolved_env_references("${A:-${B:-${DEEP_TOKEN}}}", host_envs) == {
        "DEEP_TOKEN"
    }
    assert (
        unresolved_env_references("${MISSING_TOKEN:-${SET_TOKEN}}", host_envs) == set()
    )
    # An unterminated reference is left alone rather than guessed at.
    assert unresolved_env_references("${MISSING_TOKEN", host_envs) == set()
    # A default that names nothing unresolved stays resolved.
    assert additional_env_value_is_resolved("${MISSING_TOKEN:-$SET_TOKEN}", host_envs)


def test_build_target_env_compose_overrides_build_step_and_system_wins() -> None:
    plan = build_target_builder_env(
        target_env={
            "engine": "libfuzzer",
            "sanitizer": "address",
            "architecture": "x86_64",
            "name": "proj",
            "language": "c",
            "repo_path": "/src",
        },
        run_env_type="local",
        build_id="b123",
        crs_additional_env={"SANITIZER": "memory"},
        build_additional_env={
            "OSS_CRS_BUILD_ID": "user-build-id",
            "OSS_CRS_CUSTOM": "x",
            "SANITIZER": "undefined",
        },
        scope="test:build",
    )
    # Compose entry (user) wins over crs.yaml build-step env for user keys.
    assert plan.effective_env["SANITIZER"] == "memory"
    assert plan.effective_env["OSS_CRS_BUILD_ID"] == "b123"
    assert any("ENV001" in warning for warning in plan.warnings)
    assert any("ENV002" in warning for warning in plan.warnings)


def test_build_target_env_always_includes_target_source() -> None:
    plan = build_target_builder_env(
        target_env={
            "engine": "libfuzzer",
            "sanitizer": "address",
            "architecture": "x86_64",
            "name": "proj",
            "language": "c",
            "repo_path": "/src",
        },
        run_env_type="local",
        build_id="b123",
        crs_additional_env=None,
        build_additional_env=None,
        scope="test:build",
    )
    assert plan.effective_env["OSS_CRS_TARGET_SOURCE"] == "/OSS_CRS_TARGET_SOURCE"


def test_run_env_always_includes_target_source() -> None:
    plan = build_run_service_env(
        target_env={
            "engine": "libfuzzer",
            "architecture": "x86_64",
            "name": "proj",
            "language": "c",
            "repo_path": "/repo",
        },
        sanitizer="address",
        run_env_type="local",
        crs_name="crs-a",
        module_name="patcher",
        run_id="r1",
        cpuset="0-1",
        memory_limit="2G",
        module_additional_env=None,
        crs_additional_env=None,
        scope="test:run",
    )
    assert plan.effective_env["OSS_CRS_TARGET_SOURCE"] == "/OSS_CRS_TARGET_SOURCE"


def test_build_target_env_always_includes_fuzz_proj() -> None:
    plan = build_target_builder_env(
        target_env={
            "engine": "libfuzzer",
            "sanitizer": "address",
            "architecture": "x86_64",
            "name": "proj",
            "language": "c",
            "repo_path": "/src",
        },
        run_env_type="local",
        build_id="b123",
        crs_additional_env=None,
        build_additional_env=None,
        scope="test:build",
    )
    assert plan.effective_env["OSS_CRS_FUZZ_PROJ"] == "/OSS_CRS_FUZZ_PROJ"


def test_run_env_always_includes_fuzz_proj() -> None:
    plan = build_run_service_env(
        target_env={
            "engine": "libfuzzer",
            "architecture": "x86_64",
            "name": "proj",
            "language": "c",
            "repo_path": "/repo",
        },
        sanitizer="address",
        run_env_type="local",
        crs_name="crs-a",
        module_name="patcher",
        run_id="r1",
        cpuset="0-1",
        memory_limit="2G",
        module_additional_env=None,
        crs_additional_env=None,
        scope="test:run",
    )
    assert plan.effective_env["OSS_CRS_FUZZ_PROJ"] == "/OSS_CRS_FUZZ_PROJ"


def test_source_only_run_env_omits_build_and_fuzz_env() -> None:
    plan = build_run_service_env(
        target_env={
            "engine": "libfuzzer",
            "architecture": "x86_64",
            "name": "proj",
            "language": "c",
            "repo_path": "/repo",
        },
        sanitizer="address",
        run_env_type="local",
        crs_name="crs-a",
        module_name="auditor",
        run_id="r1",
        cpuset="0-1",
        memory_limit="2G",
        module_additional_env=None,
        crs_additional_env=None,
        source_only=True,
        scope="test:source-only-run",
    )

    assert "OSS_CRS_BUILD_OUT_DIR" not in plan.effective_env
    assert "OSS_CRS_REBUILD_OUT_DIR" not in plan.effective_env
    assert "OSS_CRS_FUZZ_PROJ" not in plan.effective_env
    assert "FUZZING_LANGUAGE" not in plan.effective_env
    assert "BUILDER_MODULE" not in plan.effective_env
    assert "OSS_CRS_PROJ_PATH" not in plan.effective_env
    assert "SANITIZER" not in plan.effective_env
    assert "ARCHITECTURE" not in plan.effective_env
    assert "FUZZING_ENGINE" not in plan.effective_env
    assert "HELPER" not in plan.effective_env
    assert "RUN_FUZZER_MODE" not in plan.effective_env
    assert plan.effective_env["OSS_CRS_REPO_PATH"] == "/OSS_CRS_TARGET_SOURCE"


def test_harnessed_run_env_includes_oss_fuzz_runtime_vars() -> None:
    """Harnessed runs keep HELPER, RUN_FUZZER_MODE, and all target env vars."""
    plan = build_run_service_env(
        target_env={
            "engine": "libfuzzer",
            "architecture": "x86_64",
            "name": "proj",
            "language": "c",
            "repo_path": "/repo",
        },
        sanitizer="address",
        run_env_type="local",
        crs_name="crs-a",
        module_name="patcher",
        run_id="r1",
        cpuset="0-1",
        memory_limit="2G",
        module_additional_env=None,
        crs_additional_env=None,
        scope="test:harnessed-run",
    )
    assert plan.effective_env["HELPER"] == "True"
    assert plan.effective_env["RUN_FUZZER_MODE"] == "interactive"
    assert plan.effective_env["FUZZING_ENGINE"] == "libfuzzer"
    assert plan.effective_env["SANITIZER"] == "address"
    assert plan.effective_env["ARCHITECTURE"] == "x86_64"
    assert plan.effective_env["FUZZING_LANGUAGE"] == "c"


def test_user_cannot_override_reserved_source_env_vars() -> None:
    """User-provided OSS_CRS_FUZZ_PROJ and OSS_CRS_TARGET_SOURCE are superseded by system values."""
    plan = build_target_builder_env(
        target_env={
            "engine": "libfuzzer",
            "sanitizer": "address",
            "architecture": "x86_64",
            "name": "proj",
            "language": "c",
            "repo_path": "/src",
        },
        run_env_type="local",
        build_id="b123",
        crs_additional_env={
            "OSS_CRS_FUZZ_PROJ": "/hacked",
            "OSS_CRS_TARGET_SOURCE": "/also-hacked",
        },
        build_additional_env=None,
        scope="test:build",
    )
    assert plan.effective_env["OSS_CRS_FUZZ_PROJ"] == "/OSS_CRS_FUZZ_PROJ"
    assert plan.effective_env["OSS_CRS_TARGET_SOURCE"] == "/OSS_CRS_TARGET_SOURCE"
    assert any("ENV001" in warning for warning in plan.warnings)


def test_run_env_preserves_existing_precedence_and_system_wins() -> None:
    plan = build_run_service_env(
        target_env={
            "engine": "libfuzzer",
            "architecture": "x86_64",
            "name": "proj",
            "language": "c",
            "repo_path": "/repo",
        },
        sanitizer="address",
        run_env_type="local",
        crs_name="crs-a",
        module_name="patcher",
        run_id="r1",
        cpuset="0-1",
        memory_limit="2G",
        module_additional_env={"MY_KEY": "module", "SHARED": "module"},
        crs_additional_env={
            "SHARED": "crs",
            "OSS_CRS_TARGET": "user-target",
            "SANITIZER": "memory",
        },
        scope="test:run",
        harness="h1",
        include_fetch_dir=True,
        llm_api_url="http://llm",
        llm_api_key="sk-test",
    )

    # CRS env wins over module env for user keys.
    assert plan.effective_env["SHARED"] == "crs"
    # Build-sensitive keys can be overridden by user env.
    assert plan.effective_env["SANITIZER"] == "memory"
    # Reserved key remains framework-owned.
    assert plan.effective_env["OSS_CRS_TARGET"] == "proj"
    assert plan.effective_env["OSS_CRS_TARGET_HARNESS"] == "h1"
    assert plan.effective_env["OSS_CRS_FETCH_DIR"] == "/OSS_CRS_FETCH_DIR"
    assert plan.effective_env["OSS_CRS_LLM_API_URL"] == "http://llm"
    assert (
        plan.effective_env["OSS_CRS_LLM_API_KEY_FILE"]
        == "/run/secrets/oss_crs_llm_api_key"
    )
    assert plan.effective_env["BUILDER_MODULE"] == "builder-sidecar"
    assert any("ENV001" in warning for warning in plan.warnings)


def test_run_env_injects_builder_module() -> None:
    """Framework must inject BUILDER_MODULE so CRS developers don't need to set it."""
    plan = build_run_service_env(
        target_env={
            "engine": "libfuzzer",
            "architecture": "x86_64",
            "name": "proj",
            "language": "c",
            "repo_path": "/repo",
        },
        sanitizer="address",
        run_env_type="local",
        crs_name="crs-a",
        module_name="patcher",
        run_id="r1",
        cpuset="0-1",
        memory_limit="2G",
        module_additional_env=None,
        crs_additional_env=None,
        scope="test:run",
    )
    assert plan.effective_env["BUILDER_MODULE"] == "builder-sidecar"


def test_run_env_builder_module_not_overridable_by_crs() -> None:
    """BUILDER_MODULE is a system env — CRS additional_env must not override it."""
    plan = build_run_service_env(
        target_env={
            "engine": "libfuzzer",
            "architecture": "x86_64",
            "name": "proj",
            "language": "c",
            "repo_path": "/repo",
        },
        sanitizer="address",
        run_env_type="local",
        crs_name="crs-a",
        module_name="patcher",
        run_id="r1",
        cpuset="0-1",
        memory_limit="2G",
        module_additional_env=None,
        crs_additional_env={"BUILDER_MODULE": "custom-builder"},
        scope="test:run",
    )
    # System env wins — framework always controls BUILDER_MODULE
    assert plan.effective_env["BUILDER_MODULE"] == "builder-sidecar"


_TARGET_ENV = {
    "engine": "libfuzzer",
    "architecture": "x86_64",
    "name": "proj",
    "language": "c",
    "repo_path": "/repo",
    "sanitizer": "address",
}


def _run_env(**overrides):
    kwargs = dict(
        target_env=_TARGET_ENV,
        sanitizer="address",
        run_env_type="local",
        crs_name="crs-a",
        module_name="finder",
        run_id="r1",
        cpuset="0-1",
        memory_limit="2G",
        module_additional_env=None,
        crs_additional_env=None,
        scope="test:run",
    )
    kwargs.update(overrides)
    return build_run_service_env(**kwargs)


def test_extra_ca_injects_bundle_env_vars() -> None:
    plan = _run_env(extra_ca_mounted=True)
    bundle = "/etc/oss-crs/ca/bundle.pem"
    assert plan.effective_env["SSL_CERT_FILE"] == bundle
    assert plan.effective_env["REQUESTS_CA_BUNDLE"] == bundle
    assert plan.effective_env["CURL_CA_BUNDLE"] == bundle
    # Node appends this to its built-in roots, so it gets the org certs alone.
    assert plan.effective_env["NODE_EXTRA_CA_CERTS"] == "/etc/oss-crs/ca/extra.pem"
    # Left unset so OpenSSL consumers keep the container's own hashed cert dir.
    assert "SSL_CERT_DIR" not in plan.effective_env
    assert plan.warnings == []


def test_extra_ca_absent_by_default() -> None:
    plan = _run_env()
    for key in (
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
    ):
        assert key not in plan.effective_env


def test_extra_ca_is_overridable_by_crs_env() -> None:
    """A CRS managing its own trust store must win, without a reserved-key warning."""
    plan = _run_env(
        extra_ca_mounted=True,
        crs_additional_env={"SSL_CERT_FILE": "/opt/crs/own-bundle.pem"},
    )
    assert plan.effective_env["SSL_CERT_FILE"] == "/opt/crs/own-bundle.pem"
    # Still injected for the clients the CRS did not override.
    assert plan.effective_env["REQUESTS_CA_BUNDLE"] == "/etc/oss-crs/ca/bundle.pem"
    assert plan.warnings == []


def test_extra_ca_injected_for_source_only_crs() -> None:
    """Source-only (auditing) CRSs call LLMs too."""
    plan = _run_env(extra_ca_mounted=True, source_only=True)
    assert plan.effective_env["SSL_CERT_FILE"] == "/etc/oss-crs/ca/bundle.pem"


def test_build_target_env_does_not_inject_ca() -> None:
    """Build-phase network traffic belongs to the docker daemon, not this env."""
    plan = build_target_builder_env(
        target_env=_TARGET_ENV,
        run_env_type="local",
        build_id="b1",
        crs_additional_env=None,
        build_additional_env=None,
        scope="test:build",
    )
    assert "SSL_CERT_FILE" not in plan.effective_env
