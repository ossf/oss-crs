# CRS Compose Configuration

This document describes the `crs-compose.yaml` configuration file format, used by the `oss-crs` CLI to define and orchestrate multiple CRS entries.

## Configuration File Format

The configuration file is written in YAML format and consists of the following sections:

1. `run_env` - The runtime environment
2. `docker_registry` - Docker registry URL
3. `oss_crs_infra` - Infrastructure resource configuration
4. `llm_config` - LLM configuration (optional; if omitted/null, OSS-CRS does not manage LiteLLM)
5. `extra_ca_certs` - Additional trusted CA certificates (optional)
6. CRS entries - One or more named CRS configurations

## Schema Overview

```yaml
run_env: <local|azure>
docker_registry: <registry-url>
oss_crs_infra:
  cpuset: <cpu-set>
  memory: <memory-limit>
  llm_budget: <optional-integer>
llm_config:                    # optional
  litellm:
    mode: <internal|external>
    model_check: <true|false>  # optional, default: true
    internal:
      config_path: <path-to-litellm-config>   # optional; default config used if omitted
    external:
      url: <external-litellm-url>             # oneof(url, url_env)
      url_env: <host-env-var-name>
      key: <external-litellm-api-key>         # oneof(key, key_env)
      key_env: <host-env-var-name>
extra_ca_certs: <path-to-pem-bundle>   # optional
<crs-name>:
  cpuset: <cpu-set>
  memory: <memory-limit>
  llm_budget: <optional-integer>
  mcp_servers:                 # optional; requires internal LLM mode
    - <mcp-server-name>        # registry/mcp/ server name
  additional_env:              # optional extra env vars
    <KEY>: <value>
  source:                      # optional — resolved from registry if omitted
    url: <git-url>           # Either url+ref OR local_path required
    ref: <git-ref>
    local_path: <path>       # Cannot be combined with url/ref
```

## Configuration Fields

### `llm_config` (optional)

Controls LiteLLM integration mode.

- `null` / omitted:
  - No OSS-CRS-managed LiteLLM validation or sidecars.
- `litellm.mode=internal`:
  - Internal LiteLLM mode (OSS-CRS starts LiteLLM/postgres/key-gen services).
  - `internal.config_path` is optional; if omitted, OSS-CRS uses the default bundled LiteLLM config.
  - In this mode, OSS-CRS always generates per-CRS LiteLLM keys. `required_llms` only controls model-availability validation.
- `litellm.mode=external`:
  - External LiteLLM mode (OSS-CRS injects external URL/key into CRS containers, no internal LiteLLM sidecars).
  - Must set exactly one of `url` or `url_env`.
  - Must set exactly one of `key` or `key_env`.
- `model_check`:
  - When `true` (default), validates `/models` reachability and `required_llms` availability.
  - When `false`, skips `/models` model availability check.

**Examples:**

```yaml
# disabled
llm_config: null
```

```yaml
# internal (default config path)
llm_config:
  litellm:
    mode: internal
```

```yaml
# internal (explicit config path)
llm_config:
  litellm:
    mode: internal
    internal:
      config_path: /home/crs-compose/litellm-config.yaml
```

```yaml
# external (env-based endpoint/key)
llm_config:
  litellm:
    mode: external
    external:
      url_env: LITELLM_URL
      key_env: LITELLM_API_KEY
```

---

### Per-CRS `mcp_servers` (optional)

Select MCP server definitions from `registry/mcp/` under each CRS entry:

```yaml
llm_config:
  litellm:
    mode: internal
crs-bug-finding-claude-code:
  cpuset: "2-7"
  memory: 16G
  mcp_servers:
    - ast_grep
```

A non-empty list requires internal LLM mode. Missing/null `llm_config` and
external mode fail configuration validation.

Each CRS gets its own server containers and namespaced gateway aliases.
Server names allow only ASCII letters, digits, and underscores. See
[MCP servers](mcp.md) for registry fields, transports, fixed source mounts,
build-artifact mounts, image preparation, and gateway access.

### `extra_ca_certs` (optional)

Host path to a PEM file of additional trusted CA certificates, for LLM endpoints whose
certificate chains to an internal CA. Supports `~` and `${VAR}` expansion.

Equivalent to the `--extra-ca-certs` flag and the `OSS_CRS_EXTRA_CA_CERTS` environment
variable; the flag takes precedence over this field, which takes precedence over the
environment variable. Not part of the compose hash, so changing it does not relocate the
work directory.

```yaml
extra_ca_certs: /etc/pki/corp-root.pem
# or defer to the host environment:
extra_ca_certs: ${CORP_CA}
```

See [LLM Providers](../llm-providers.md#endpoints-behind-an-internal-ca) for what this
covers and what it does not.

---

### `run_env` (required)

Specifies the runtime environment for the CRS Compose setup.

| Value   | Description                          |
|---------|--------------------------------------|
| `local` | Run CRS locally on your machine      |
| `azure` | Run CRS on Azure cloud infrastructure |

**Example:**
```yaml
run_env: local
```

---

### `docker_registry` (required)

Specifies the Docker registry URL to pull/push CRS images.

| Type   | Description                                      |
|--------|--------------------------------------------------|
| string | URL of the Docker registry (e.g., container registry endpoint) |

**Example:**
```yaml
docker_registry: ghcr.io/my-org
```

---

### `oss_crs_infra` (required)

Defines the resource configuration for the OSS-CRS infrastructure components.

| Field       | Type    | Required | Description                                      |
|-------------|---------|----------|--------------------------------------------------|
| `cpuset`    | string  | Yes      | CPU cores to allocate (see [CPU Set Format](#cpu-set-format)) |
| `memory`    | string  | Yes      | Memory limit (see [Memory Format](#memory-format)) |
| `llm_budget`| integer | No       | LLM API budget limit (must be > 0 if specified)  |

**Example:**
```yaml
oss_crs_infra:
  cpuset: "0-3"
  memory: "8G"
```

---

### CRS Entries

Each CRS entry is defined as a top-level key (other than `run_env` and `oss_crs_infra`). The key becomes the name of the CRS entry.

#### CRS Entry Fields

| Field       | Type    | Required | Description                                      |
|-------------|---------|----------|--------------------------------------------------|
| `cpuset`    | string  | Yes      | CPU cores to allocate (see [CPU Set Format](#cpu-set-format)) |
| `memory`    | string  | Yes      | Memory limit (see [Memory Format](#memory-format)) |
| `llm_budget`| integer | No       | LLM API budget limit (must be > 0 if specified)  |
| `additional_env` | dict[string, string] | No | Additional environment variables applied across this CRS entry (prepare/build/run). CRS-level build-step/module `additional_env` acts as fallback defaults; this entry overrides them for user keys. Keys must match `[A-Za-z_][A-Za-z0-9_]*`. |
| `source`    | object  | No       | Source configuration (see [Source Configuration](#source-configuration)). If omitted, resolved from the [CRS registry](../registry.md). |

`additional_env` notes:
- Build-option keys (`SANITIZER`, `FUZZING_ENGINE`, `ARCHITECTURE`, `FUZZING_LANGUAGE`) can be overridden here.
- `OSS_CRS_*` keys are reserved for framework-managed values. If provided, `oss-crs` emits warnings (`ENV001`/`ENV002`).
- For framework-owned `OSS_CRS_*` keys in a given phase, framework values take precedence. Unknown `OSS_CRS_*` keys are warned and may pass through.

#### Source Configuration

The `source` field specifies where to find the CRS configuration. If omitted entirely, the source is resolved from the [CRS registry](../registry.md) using the entry name (e.g., `crs-libfuzzer` looks up `registry/crs-libfuzzer.yaml`).

When provided, you must specify either `url` + `ref` OR `local_path`, but not both.

| Field        | Type   | Required | Description                                           |
|--------------|--------|----------|-------------------------------------------------------|
| `url`        | string | No*      | Git repository URL (HTTP URL format)                  |
| `ref`        | string | No*      | Git reference (branch, tag, or commit SHA). Required when `url` is provided |
| `local_path` | string | No*      | Local filesystem path to the CRS. Cannot be combined with `url` or `ref` |

\* Either `url` + `ref` OR `local_path` must be provided when `source` is specified.

**Example with registered CRS (no source needed):**
```yaml
crs-libfuzzer:
  cpuset: "2-7"
  memory: "16G"
```

**Example with Git URL:**
```yaml
my-crs:
  cpuset: "4-7"
  memory: "16G"
  llm_budget: 1000
  source:
    url: https://github.com/example/my-crs.git
    ref: main
    # This will load a CRS defined at @my-crs/oss-crs/crs.yaml
```

**Example with Local Path:**
```yaml
my-local-crs:
  cpuset: "0,2,4,6"
  memory: "8GB"
  source:
    local_path: /home/user/my-crs
    # This will load a CRS defined at /home/user/my-crs/oss-crs/crs.yaml
```

---

## Format Specifications

### CPU Set Format

The `cpuset` field accepts the following formats:

| Format          | Example       | Description                        |
|-----------------|---------------|------------------------------------|
| Range           | `"0-3"`       | CPUs 0, 1, 2, and 3                |
| List            | `"0,1,2,3"`   | CPUs 0, 1, 2, and 3                |
| Mixed           | `"0-3,5,7-9"` | CPUs 0-3, 5, and 7-9               |

### Memory Format

The `memory` field accepts memory values with the following units:

| Unit | Aliases | Example   |
|------|---------|-----------|
| Bytes | `B`    | `"1024B"` |
| Kilobytes | `K`, `KB` | `"1024K"`, `"1024KB"` |
| Megabytes | `M`, `MB` | `"1024M"`, `"1024MB"` |
| Gigabytes | `G`, `GB` | `"8G"`, `"8GB"` |
| Terabytes | `T`, `TB` | `"1T"`, `"1TB"` |

Decimal values are also supported (e.g., `"1.5G"`).

---

## Complete Example

```yaml
run_env: local
docker_registry: ghcr.io/my-org

oss_crs_infra:
  cpuset: "0-1"
  memory: "4G"

llm_config:
  litellm:
    mode: internal
    internal:
      config_path: /home/crs-compose/litellm-config.yaml

# Registered CRS — source resolved from registry/crs-libfuzzer.yaml
crs-libfuzzer:
  cpuset: "2-3"
  memory: "8G"

# CRS with explicit git source
atlantis-crs:
  cpuset: "4-5"
  memory: "16G"
  llm_budget: 5000
  source:
    url: https://github.com/example/crs.git
    ref: v1.2.0

# CRS with local path (for development)
local-path-crs:
  cpuset: "6-7"
  memory: "8GB"
  additional_env:
    DEBUG: "1"
  source:
    local_path: /home/user/my-crs
```

---

## Override Files

`--compose-file` can be given more than once. The first file is the base; each
later file is an **override** that is deep-merged over the result so far, in
command-line order. This keeps a shared compose file in version control while
machine- or developer-specific changes live in a small file next to it:

```bash
oss-crs run \
  --compose-file compose.yaml \
  --compose-file compose.local.yaml \
  --fuzz-proj-path ... --target-harness ...
```

Every command that takes `--compose-file` accepts overrides (`prepare`,
`build-target`, `run`, `artifacts`, `archive`, `export`, `clean`). Pass the
same list to each phase so they agree on the configuration.

### Merge rules

| In the override file | Effect |
|---|---|
| a mapping, where the base also has a mapping | merged key by key, recursively |
| a scalar or a list | replaces the earlier value |
| a CRS entry's `source` | replaces the whole `source` block (its fields are mutually exclusive) |
| `key: !reset` | removes `key`, e.g. a whole CRS entry or `llm_config` |
| `key: !override <value>` | replaces a mapping instead of merging into it |
| a key that is not in the base | added |

Only the merged result is validated, so an override file may be partial. Relative
paths keep their single-file meaning: they resolve against the current working
directory, not the override file's directory.

### Example

```yaml
# compose.yaml (shared)
run_env: local
docker_registry: local
oss_crs_infra:
  cpuset: "0-3"
  memory: "16G"
llm_config:
  litellm:
    mode: internal
crs-libfuzzer:
  cpuset: "4-7"
  memory: "16G"
my-crs:
  cpuset: "8-15"
  memory: "32G"
  source:
    url: https://github.com/example/my-crs.git
    ref: main
```

```yaml
# compose.local.yaml (personal, not committed)
oss_crs_infra:
  cpuset: "0-1"          # smaller laptop; memory stays 16G
crs-libfuzzer: !reset    # drop this CRS
my-crs:
  cpuset: "2-3"
  memory: "8G"
  source:                # replaces url+ref
    local_path: ../my-crs
  additional_env:
    MY_CRS_DEBUG: "1"    # added to any env the base sets
llm_config:
  litellm: !override     # switch modes without leftover internal settings
    mode: external
    external:
      url_env: LITELLM_URL
      key_env: LITELLM_KEY
```

### Inspecting the result

`oss-crs config` merges and validates the files without cloning, building or
starting anything, and prints the result:

```bash
oss-crs config --compose-file compose.yaml --compose-file compose.local.yaml
oss-crs config ... --resolved      # validated form, registry sources filled in
oss-crs config ... --format json
oss-crs config ... --hash          # the work-directory key
```

The work directory is `<work-dir>/crs_compose/<hash>`. The hash ignores
`cpuset`, `memory`, `llm_budget`, `additional_env`, `llm_config` and
`extra_ca_certs`, so an override that only changes those reuses the base
file's prepared images and builds. Changing a CRS's `source`, or adding or
removing a CRS, gives a new hash, and therefore a new work directory.

---

## Validation Rules

The configuration is validated using Pydantic with the following rules:

1. **Source Validation:**
   - If `source` is omitted, the CRS must exist in the registry (`registry/<crs-name>.yaml`)
   - When `source` is provided, either `url` or `local_path` must be specified (but not both)
   - When `url` is provided, `ref` is required
   - `local_path` cannot be combined with `url` or `ref`

2. **CPU Set Validation:**
   - Must match the pattern for valid CPU set specifications
   - Invalid examples: `"abc"`, `"0--3"`, `"-1"`

3. **Memory Validation:**
   - Must include a valid unit suffix (B, K, KB, M, MB, G, GB, T, TB)
   - Invalid examples: `"8"`, `"8 Gigabytes"`, `"8g b"`

4. **LLM Budget Validation:**
   - If specified, must be a positive integer (> 0)
   - If omitted, OSS-CRS forwards `max_budget: null` to LiteLLM during key generation (no explicit OSS-CRS budget cap).

5. **CRS Entry Name Validation:**
   - CRS entry names (keys) must start with a letter or digit and contain only letters, digits, hyphens, and underscores
   - CRS entry names may be up to 128 characters long
   - Invalid examples: `"../evil"`, `"."`, `"my/crs"`, `"my crs"`
   - Valid examples: `"my-crs"`, `"ATLANTIS"`, `"myLocalCRS"`

---
