# This file exists solely for Dependabot to track pinned image digests.
# Do NOT build this file. The actual references live in oss_crs/src/constants.py.
# When Dependabot opens a PR updating these, sync the SHAs back to constants.py.
# TODO: Explore Renovate for native regex-based tracking of image pins in Python files.
# Mapping to constants.py: litellm-database -> LITELLM_IMAGE, postgres ->
# POSTGRES_IMAGE, alpine -> ALPINE_IMAGE, nixos/nix -> NIX_BUILDER_IMAGE (also
# the default ARG in libCRS/deps.Dockerfile).
FROM ghcr.io/berriai/litellm-database@sha256:d8cd8c5b8bde7e3959b22f5adbd5492d5a12be143173ebb1c7a4f30d07028005  # v1.109.1
FROM postgres@sha256:4ea94de574c17f0372722806c949757050fbb1cd7648410fe45d6bba275cc00e  # 18.7
FROM alpine@sha256:69447917796609cfd4bc55d0e4989e311549510ca3c5ee4eb768e25dce5f78bc  # 3.24.4
FROM nixos/nix@sha256:746280551ddc1c72177d1a597c05eacac86dfaa18d5d649bf86411278bcd5470  # 2.35.6
