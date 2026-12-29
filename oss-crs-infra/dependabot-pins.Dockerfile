# This file exists solely for Dependabot to track pinned image digests.
# Do NOT build this file. The actual references live in oss_crs/src/constants.py.
# When Dependabot opens a PR updating these, sync the SHAs back to constants.py.
# TODO: Explore Renovate for native regex-based tracking of image pins in Python files.
# Mapping to constants.py: litellm-database -> LITELLM_IMAGE, postgres ->
# POSTGRES_IMAGE, alpine -> ALPINE_IMAGE, nixos/nix -> NIX_BUILDER_IMAGE (also
# the default ARG in libCRS/deps.Dockerfile).
FROM ghcr.io/berriai/litellm-database@sha256:d8cd8c5b8bde7e3959b22f5adbd5492d5a12be143173ebb1c7a4f30d07028005  # v1.108.35
FROM postgres@sha256:a3b48114862b375a73475637947e96ac529f8833eb805f85e9b3c7257e5f03e8  # 18.7
FROM alpine@sha256:deacde40308b959536d03736c06b3d40e090189155a25fe244ec5c606cf9dc2e  # 3.25.1
FROM nixos/nix@sha256:c6d705b3a31501522d4492c4c136d785618a593ea0f30a6be1cbf3e5d8e0fc90  # 2.36.1
