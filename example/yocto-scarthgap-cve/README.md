# Yocto CVE patching example

This directory documents the command-line flow for creating CVE patches in a
Scarthgap Yocto workspace. The implementation is shared with the main project:

```bash
python scripts/yocto_cve_patch.py --help
```

A complete runnable example requires a real, reviewed source diff and a local
Yocto workspace, so no fabricated CVE patch is checked into this repository.
See [the workflow guide](../../docs/yocto-scarthgap-cve-patching.md).
