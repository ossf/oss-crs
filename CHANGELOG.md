# Changelog

All notable changes to this project are documented in this file.
This format is based on [Common Changelog](https://common-changelog.org/) (a
stricter subset of Keep a Changelog).

## [Unreleased]

### Changed

- Auditing CRS type: does not require a target harness and produces bug-candidates
- `oss-crs export` and `oss-crs import` commands — imports/exports docker images/CRS source code to transfer to another host.
- Run-phase modules now default to `target_dependent: true`, so their images are built once per target during `build-target`. Set `target_dependent: false` for modules that can be built once during `prepare`.
- `--offline` flag for all subcommands: disables git fetch
- `oss-crs build-target` now validates `--bug-candidate`/`--bug-candidate-dir` the same way `oss-crs run` does: a missing path, or a directory passed to `--bug-candidate` (or a file passed to `--bug-candidate-dir`), fails before any container starts instead of being silently ignored.
- `libCRS` `apply_patch_build`: builder-side errors returned before a `rebuild_id` is assigned are now written to `<response_dir>/stderr.log` instead of being dropped. The public signature (`apply_patch_build(patch_path, response_dir, ...)`) and the positional shell form (`apply-patch-build <patch> <response_dir>`) are unchanged; `apply_patch_test` and `run-pov` are likewise unchanged.
- Added per-CRS token tracking (`prompt_tokens`/`completion_tokens`) alongside dollar spend.
- Added support for MCP servers via the LiteLLM gateway which are accessible via libCRS mcp.
- Command output shown in error, timeout and interrupt panels is now cut to its last 100 lines so a noisy CRS no longer floods the terminal. For `oss-crs run`, the notice about omitted lines also prints the run's logs directory where the full output is saved.

### Added
- Run timing in `meta.json`: a `run` block with `started_at`, `finished_at`, `duration_seconds` and `outcome` (`success`, `early_exit`, `timeout`, `interrupted` or `error`), plus `first_artifact_seconds` per CRS and in `totals`, giving the seconds from the start of the run to the first PoV, seed, patch, bug candidate and report. Only the window in which the CRS containers run is timed, so build, setup and teardown are excluded: the window ends when the containers exit or when the timeout, early exit or Ctrl-C asks them to stop, so the graceful shutdown is not counted. `started_at` and `finished_at` carry milliseconds. First-artifact times use the time each file landed in `SUBMIT_DIR` (ctime), not its mtime, so seeds copied from an older corpus are not counted as found at second zero; for seeds this can trail the moment the fuzzer produced them by the exchange delay. They are measured against a marker file created in the run directory when the window opens, so they stay right when files are stamped by another clock (an NFS server or a Docker Desktop VM). A malformed `run` block in `meta.json` is ignored rather than failing `oss-crs artifacts`. The end-of-run summary shows the outcome and duration and, for example, `POVs: 3 (first after 4m12s)`. `oss-crs artifacts` reports the new fields, and `meta.json` files from older runs still load.
- `oss-crs list-harnesses --fuzz-proj-path <PATH_TO_PROJ>` — builds an OSS-Fuzz project through its default Docker compile path and lists its runnable fuzz harnesses, reusing cached build artifacts until the project inputs or repository HEAD change.
- `--extra-ca-certs` flag, `extra_ca_certs` compose key, and `OSS_CRS_EXTRA_CA_CERTS` env var — trust additional CA certificates for LLM endpoints whose certificate chains to an internal CA. The PEM is merged with the public root store and mounted read-only at `/etc/oss-crs/ca` in the internal LiteLLM proxy and every CRS run container, with `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE` and `NODE_EXTRA_CA_CERTS` pointed at it; the host-side external-LiteLLM `/models` check uses it too and now names this setting when a TLS verification error is what failed. Precedence is flag, then compose key, then env var. Does not affect `docker pull`/`docker build`, which use the Docker daemon's trust store. No option to skip verification is added.
- Run-phase exchange artifact inputs and forwarding: generated `oss-crs run` flags for `--pov/--pov-dir`, `--seed-dir`, `--bug-candidate/--bug-candidate-dir`, `--report/--report-dir`, and `--patch/--patch-dir`; `libCRS fetch patch` support via `FETCH_DIR/patches`; and `--forward-artifacts [<run-id>[,<run-id>...]]` to forward prior run artifacts into the new run's `FETCH_DIR`. Forwarding searches sibling compose-hash workdirs, prompts when a run ID maps to multiple source target/harness/sanitizer combinations, prefers processed POVs/seeds when available, and records provenance in `FORWARDED_ARTIFACTS.json`. Passing bare `--forward-artifacts` in an interactive terminal prompts with prior artifact-producing runs for the same target project across any CRS compose hash. Omitting the flag does not forward artifacts. `--diff` remains the special delta-mode reference diff input.
- `oss-crs web-ui {start,stop,status}` command — manages a standalone WebUI dashboard for monitoring CRS run status (served on port 9090; `start` accepts `--port`).
- `--web-ui` flag for `oss-crs run` — launches the WebUI dashboard to monitor the run live and publishes authoritative final artifact and cost totals to it after teardown.
- `--coverage` flag for `oss-crs build-target` — builds an additional coverage-instrumented binary (best-effort; never fails the build) used by the WebUI coverage panel at run time.
- `libCRS build-project --response-dir <dir> [--fuzz-proj-dir <dir>] [--target-source-dir <dir>]` — rebuild the project image from a modified fuzz-proj and/or target-source **directory** (Python: `build_project(response_dir, fuzz_proj_dir=None, target_source_dir=None, builder=None, builder_name=None, rebuild_id=None)`). libCRS diffs each directory against its base mount (`/OSS_CRS_FUZZ_PROJ`, `/OSS_CRS_TARGET_SOURCE`) and applies the resulting patch via the builder sidecar's `/build` endpoint; at least one directory is required. Used by harness-gen CRSs to validate generated harnesses without hand-writing diffs.
- `libCRS submit-harness --fuzz-proj-dir <dir> [--target-source-dir <dir>] [--name <name>]` — submit a generated harness project as directories (Python: `submit_harness(fuzz_proj_dir, target_source_dir=None, name=None)`). Syncs them to `OSS_CRS_SUBMIT_DIR/harnesses/<name>/{fuzz-proj,target-source}/`. `target-source` is omitted when the harness needs no source-level changes.
- `base_runner_image` build arg provided to CRS run-phase module Dockerfiles: the OSS-Fuzz `base-runner` image whose OS matches the target's `base_os_version` from `project.yaml`
- `required_envs` in CRS configuration — declares environment variables a CRS needs and fails fast before `oss-crs run` when they are missing from the host environment and compose `additional_env`.
- `additional_env` preflight warnings for optional env placeholders that reference unset host environment variables.
- `oss-crs archive` command — packages submitted artifacts (POVs, seeds, patches, bug-candidates) from a run into a `.tar.gz`. When a triage CRS is present, POVs are sourced from its submit dir instead of individual CRS submit dirs. Use `--all` to also include exchange dir, logs, and shared dirs. Supports `--run-id`, `--latest`, and `--sanitizer` for run selection.
- `--latest` flag for `oss-crs artifacts` and `oss-crs archive` — automatically selects the most recent run instead of prompting interactively.
- `oss-crs gen-compose --litellm-proxy KEY_ENV PROVIDERS [BASE_URL_ENV]` — override litellm config env vars to route selected providers through a proxy. Only rewrites entries that use known default provider keys; custom keys (e.g. `VLLM_KEY`) are never touched.
- `oss-crs setup` now includes an interactive LLM proxy configuration phase — asks which providers to route through a proxy, the key/base-URL env var names, and applies the override to all example litellm configs that use default provider keys.
- `LITELLM_PROVIDERS` constant in `llm.py` — canonical registry mapping provider names to model prefixes and default API key env vars (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `XAI_API_KEY`).
- `oss-crs clean` command — removes Docker images and workdir artifacts from previous prepare, build-target, and run phases. Supports phase-specific subcommands (`clean prepare`, `clean build-target`, `clean run`) or cleaning everything at once. Use `--artifacts` to also delete workdir directories, and `-y` to skip the confirmation prompt.
- Website under `site/`
- `bug-finding-triage` and `seed-filter` CRS types — post-processor CRS that read from the main exchange dir and write triaged/filtered results to a separate processed exchange dir, which non-processor CRS mount as `FETCH_DIR`
- `oss-crs-processed-exchange` sidecar — automatically injected when the compose includes a triage or seed-filter CRS; collects post-processor submit dirs into `PROCESSED_EXCHANGE_DIR`
- crs-atlantis-triage, crs-clusterfuzz-triage, and crs-roboduck-triage to registry/ and example/ (bug-finding-triage)
- crs-atlantis-ensemble to registry/ and example/ (seed-filter)
- `--incremental-build` flag for `oss-crs build-target` and `oss-crs run` — creates Docker snapshots of compiled builder images for faster rebuilds across runs
- Framework-injected builder and runner sidecars during run phase — CRS developers no longer declare them in `crs.yaml`
- `libCRS apply-patch-test` command — applies a patch and runs the project's `test.sh` in a fresh ephemeral container
- `--early-exit` flag to `oss-crs run` to stop on the first discovered artifact (POV or patch)
- GitHub Actions CI pipeline with lint (ruff check), format check (ruff format), type check (pyright), unit tests, and parallel C/Java smoke tests
- atlantis-java-main to registry/ and example/
- atlantis-c-deepgen to registry/ and example/
- roboduck to registry/ and example/
- fuzzing-brain to registry/ and example/ (bug-finding, C/C++, multi-provider LLM)
- buttercup-seed-gen to registry/ and example/
- 42-directed and 42-seedgen to registry/ and example/
- scrutineer to registry/ and example/ (auditing, source-only)
- `libCRS download-source fuzz-proj <dest>`: copies clean fuzz project
- `libCRS download-source target-source <dest>`: copies clean target source

### Changed
- Post-run results are now printed outside the Rich UI box so long artifact directory paths are never truncated by panel border wrapping. Directories are only shown when the artifact count is non-zero.
- `oss-crs artifacts` and `oss-crs archive` now ignore unrecognized CLI arguments, allowing run command args to be forwarded directly.
- Example litellm configs now use standard provider API keys (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`) by default instead of `EXTERNAL_LITELLM_API_KEY`/`EXTERNAL_LITELLM_API_BASE`. Use `oss-crs setup` or `gen-compose --litellm-proxy` to configure proxy routing.
- `oss-crs setup` is now a general setup command (LLM configuration + cgroup setup) instead of cgroup-only.
- Builder sidecar redesigned: framework-injected ephemeral containers replace CRS-declared long-running builders. Rebuilds launch a fresh container per patch from the preserved builder image.
- `libCRS apply-patch-build`: `--builder` no longer required (framework injects `BUILDER_MODULE`), `--builder-name` auto-detected. Response fields renamed: `retcode`, `rebuild_id`, `stdout.log`/`stderr.log`.
- `libCRS run-pov`: `--build-id` renamed to `--rebuild-id`, `--builder` no longer required.
- `libCRS apply-patch-test` replaces `run-test`: takes a patch file, applies it, and runs `test.sh` in a fresh container.
- Clarified that target env `repo_path` is the effective in-container source
  path (Dockerfile final `WORKDIR`) used for `OSS_CRS_REPO_PATH`, not a host
  path override.
- When `--target-source-path` is provided, source override now uses
  `rsync -a --delete` into the effective `WORKDIR` (strict replacement of that
  tree).
- `OSS_CRS_REPO_PATH` resolution is documented as: final `WORKDIR` -> `$SRC` ->
  `/src` fallback chain.
- Target build-option resolution now uses precedence:
  CLI `--sanitizer` flag -> `additional_env` override (SANITIZER at CRS-entry scope)
  -> `project.yaml` fallback (uses address if provided, else first)
  -> framework defaults.
- `artifacts --sanitizer` is now optional; when omitted, sanitizer is resolved
  using the same contract (compose/project/default) used by build/run flows.
- **Breaking:** `libCRS download-source` API replaced — `target`/`repo`
  subcommands removed, use `fuzz-proj`/`target-source` instead. Python API
  `download_source()` now returns `None` instead of `Path`.

### Deprecated
- Deprecated CLI aliases:
  - `--target-path` in favor of `--fuzz-proj-path`
  - `--target-proj-path` in favor of `--fuzz-proj-path`
- Deprecated aliases now emit runtime warnings and are planned for removal in a
  future minor release.

### Removed
- `builder` CRS type — replaced by framework-injected builder sidecars
- `crs.yaml`: `snapshot` field from `target_build_phase`, `run_snapshot` field from `crs_run_phase` — snapshot behavior is now operator-controlled via `--incremental-build`
- `libCRS run-test` — replaced by `libCRS apply-patch-test`
- `OSS_CRS_SNAPSHOT_IMAGE` environment variable
- Removed legacy CLI alias `--target-repo-path`; use `--target-source-path`.
- Removed `libCRS download-source target` and `download-source repo` commands.
- Removed `SourceType.TARGET` and `SourceType.REPO` enum values from libCRS.
- Removed ~140 lines of fallback resolution logic from libCRS
  (`_resolve_repo_source_path`, `_normalize_repo_source_path`,
  `_translate_repo_hint_to_build_output`, `_resolve_downloaded_repo_path`,
  `_relative_repo_hint`).

### Fixed
- Auto-generated run and build ids now carry 6 random characters after the timestamp instead of 2 (e.g. `1739819274ab3kq9`), so runs started in the same second no longer have a 1-in-1296 chance of sharing a run directory and Docker Compose project name. Ids passed via `--run-id`/`--build-id` and existing run directories are unaffected.
- Runner/builder OS mismatch for targets pinned to a newer base image. Fixes glibc symbol mismatch errors
- Builder and runner sidecar APIs now reject path-like CRS, harness, and
  rebuild identifiers before using them to resolve artifact paths.
- The local run path now passes a `Path` compose-file object consistently into
  `docker_compose_up()`, so helper-sidecar teardown classification applies on
  the main local run path.
- The builder sidecar now records `apply-patch-build` and `apply-patch-test`
  metrics again, so run `meta.json` reports non-zero `patch_builds` and
  `patch_tests` counts.

### Security
- CRS entry names are now validated at config load time before being used in
  paths, Docker tags, service aliases, and artifact directories.
