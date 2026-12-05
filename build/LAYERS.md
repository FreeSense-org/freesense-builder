# Repository layers in the build

Contract: `planning/update-formats.md` ("Repository layers", "Release manifest"). This file says how `build/build` makes them.

## What the repo stage produces

| Output | Content |
|---|---|
| `out/repo-base/` + `out/repo-base.json` | **Base**: world, kernel, modules (stage `base`), the prebuilt and custom-built dependencies (stage `deps`), `FreeSense-base-abi`, and the generated `FreeSense-base-set`. Catalogued, unsigned. |
| `out/repo-system/` + `out/repo-system.json` | **System**: FreeSense packages (stage `freesense`): `FreeSense-system`, `FreeSense-system-set`, `FreeSense-native`, `FreeSense-platform-abi`, `FreeSense-cloud-init`, `ssh_tunnel_shell`. Catalogued, unsigned. |
| `out/repo/` + `out/repo.json` | The **installer medium**: the closure of the installer's package list over both layers (what `iso` puts on the medium). The installer still reads one repository (`file:///media/repo`). `repo.json` carries `layers.<name>.{key,record_sha256}`. |

Optional stays as built by `build/optional` (`out/optional/`, `out/optional.json`).

`sign()` (`--sign-key`) signs all three directories; the System layer has no `pkg` package, so it is signed with the Base layer's
(`sign-repo --pkg`). The cloud stage builds its image roots from three repositories named `FreeSense-base` (priority 30),
`FreeSense-system` (20) and `FreeSense-optional` (10), the way a device is configured.

## Layer record (`out/repo-<layer>.json`)

`schema` `freesense.repo-layer/v1`, `layer`, `repository` (`FreeSense-<layer>`), `key` (sha256 of what the layer is made of),
`base_abi`, `packages` (`[{file, sha256, size}]`, the existing record convention), `inventory` (`[{name, version, stage, file}]`),
`sources` (`freebsd_commit`, `freebsd_version`, `ports_commit`). Base adds `abi_package`, `set_package` and `os_sha256`
(hash of the FreeBSD packages, the reboot decision); System adds `abi_requires` (package -> the `FreeSense-base-abi` version it
was built against) and `platform_abi`.

## Assignment: `layers.json`

A package matches a rule by its name (glob) or by the stage that made it. Exactly one layer may match: none is an error
(a new port needs a rule), two is an error, and one name made twice is an error. `check` fails when a port of
`freesense-system-ports` has no layer. `tests/test_layers.py` covers the table and the stage.

## Base ABI

`base_abi` in `lock.json` (integer, starts at 1). The port `sysutils/FreeSense-base-abi` has it as its version; it lives in the Base
layer. `FreeSense-system`, `FreeSense-native` and `FreeSense-system-set` require `FreeSense-base-abi=<n>` (ports
`FREESENSE_BASE_ABI`, passed by `build-packages.sh -a`). `pkg` records the version it found at build time; the hard guard is the
build: the repo stage fails when the Base layer does not provide `base_abi` or a System package (the list `base_abi_required`)
was built against another value. Bump the counter when a base change affects compiled FreeSense code (osversion, a library soname,
a kernel interface `FreeSense-native` uses); the freesense stage then runs again because the counter is part of its key.

## Stage caching

- The `freesense` stage key holds the sources, the **names** of the dependencies, `base_abi` and the ports pin, not the versions
  or checksums of the dependencies: a deps-only change does not rebuild the System packages.
- The repo stage is one stage, but each layer is reused when its own key is unchanged (`layers.layer_key`): a System-only change
  rebuilds `repo-system` only (the ABI marker, built again by every freesense stage, counts by name and version, not bytes); a deps
  or base change rebuilds `repo-base` (a new `FreeSense-base-set` version) and keeps `repo-system`. Moving `base_abi` rebuilds both.
- The medium and the closure checks (`guest/layers.sh`, `guest/repo.sh`) run on every repo stage run.

## Release manifest

`build/record_release.py --help`. Input: the three layer records, the three repository digests the publisher computed, the build id
and the FreeSense commit. `base.os_sha256` is the one field beyond the contract's example (additive): the reboot decision.
