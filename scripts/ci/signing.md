# Signing the 2.0 package repository

Line-specific names below (environments, secret, key files, broker roles) are the values of `lines/2.0/line.json`; see
`docs/lines.md`.

Contract between `.github/workflows/v2-build.yml` and the build driver.

- The `repo` stage writes an unsigned repository to `<work>/out/repo`. Its stage key must not depend on signature
  files, so that the later `iso` stage keeps the signed repository instead of building it again.
- `build/sign-repo REPOSITORY KEYFILE PUBLICKEY` signs REPOSITORY in place, in a throwaway VM from the pinned image of
  `lines/<line>/lock.json` on a GitHub-hosted `ubuntu-24.04` runner with `/dev/kvm`, QEMU, OVMF, xorriso and zstd. It needs only
  the `build/` folder. It verifies with PUBLICKEY: `pkg update` exits 0 even when a signature is wrong (pkg 2.9.3), so
  the check is that every package is visible with that key and none with another.
- The `sign` job is GitHub-hosted and the other heavy jobs run on the shared self-hosted runner: the private key never
  reaches that host. The job takes the unsigned repository, and the pinned builder image, from the runner as artifacts.
- The `iso` stage runs with `FREESENSE_REQUIRE_SIGNED=1` and refuses an unsigned repository.
- The public key is `keys/freesense-2.0-pkg.pub`, kept byte for byte (`.gitattributes`). The installer and the installed
  system trust that file (`signature_type: "pubkey"`); an unsigned or differently signed repository is refused.
- The private key exists only as the secret `FREESENSE_2_PKG_SIGNING_KEY_B64` of the environment `signing-2.0` in
  the build repository, whose environment accepts the branch `main` only (`branch` of `lines/<line>/line.json`). Only the `sign` job names it;
  `scripts/ci/workflow_lint.py` fails on any other use.
- The key is the 2.0 release key (created 2026-12-03; the earlier test key is retired and the publisher rejects it).
  One key signs both the System and the Optional repository. The SHA-256 of the public key file (exact bytes) is
  the protected `publish-2.0` environment variable `OPTIONAL_RELEASE_KEY_SHA256`. The publisher rejects the original
  test key and a missing or mismatched pin before acquiring credentials. Images built before the switch trust the
  old key and need a reinstall or a trusted key update.
- `optional_only=true` builds and qualifies the Optional artifact without assembling images. During qualification
  only the signed repositories and public key enter a fresh FreeBSD VM. The canary installs and removes
  Status Traffic Totals over loopback HTTP using the freshly installed System and an isolated pkg repository configuration.
- Package repositories are published by every run: `publish_system` and `publish_optional` default to true (pass
  `false` to skip one), including the nightly start. For a manual run the ISO, cloud images and downloads stay opt-in
  (`publish`, `upload_iso`, `cloud_images` default to false); the nightly start (`v2-nightly.yml`) always passes
  `cloud_images=true publish=true`, and `optional_only` refuses the image options. `scripts/ci/workflow_lint.py` enforces
  these defaults and the nightly start's arguments.
- Website download: after `complete.json` of a build, `publish.py` moves the one mutable object
  `v2/releases/devel/latest.json` (schema `freesense.v2-latest/v1`: build ID, files with URL, size and SHA-256, source
  commits) to that build with a conditional PUT on the ETag it read, never to an older build. freesense.org reads it
  through `/releases/2.0-devel.json`, and `scripts/ci/nightly.py` compares its source commits with the branch heads to
  decide whether the nightly start builds at all.
- All or nothing: nothing reaches pkg2 or the download host until the whole run has succeeded. `publish-optional` and
  `publish-system` (the channel file moves last) wait for every other job (check, base, packages, sign, image and cloud
  when they run); a failed or cancelled job anywhere means no upload, a skipped optional job does not block. Order of
  publication: Optional, then System and channel file, then the ISO and cloud downloads (`publish`, opt-in). Packages go
  first so the Optional digest baked into an image is live before the image can be downloaded. The build and smoke
  tests never contact pkg2 (the digest is only written into the image's repository configuration; qualification uses
  a local loopback repository), so images do not wait for the publication. The lint enforces the job graph.
- `publish_system` (default true, needs `publish_optional`) publishes a release (formats: `planning/update-formats.md`).
  The `sign` job signs the Base and System repositories (`repository/repo-base`, `repository/repo-system`; the pkg
  repository key), qualifies Optional, records both layers (`scripts/ci/sign_release.py record-layer`), has
  `build/record_release.py` write the unsigned release manifest and signs, with the same key, the manifest
  (`release.json` + `.sig`) and the channel file `test.json` + `.sig` (`sign_release.py release`: sequence = the live
  one + 1, expires in 30 days, `sources.deps_digest` from `build check`). Everything goes in the artifact
  `release-signed`. The key file lives on that throwaway hosted runner until the last step shreds it.
  `scripts/ci/publish_system.py` (workflow `v2-publish-system.yml`, broker role `v2-system-writer`: `v2/base/`,
  `v2/system/`, `v2/releases/` and the objects `v2/channels/test.json`, `v2/trust/root.json`, each with `.sig`) verifies
  every signature again against the committed trust root, that the manifest names the digests of the tars and of the
  Optional publication, and that the channel names the manifest's SHA-256. Then it uploads, each object verified through
  pkg2: Base and System layers (payloads first, `complete.json` last), the manifest and its `.sig` (immutable), the trust
  root when `trust/root.json` has a higher version than the live one, and last the channel (file, then `.sig`, conditional
  PUT with `If-Match` on the ETag it read; the signed sequence must be the stored one + 1, otherwise run the build again).
  A device that reads between the two PUTs sees a signature that does not match and reads again at its next check. The
  channel file of the earlier format (build 35) is replaced once; one of any other schema never.
- Channels: every build run moves `test` only (`publish_system.py` has no other choice). `devel` is moved only by
  `v2-promote.yml` (workflow_dispatch on `main`, environment `publish-2.0`, broker role `v2-promote-writer`: the objects
  `v2/channels/devel.json` and `.sig`). The lint rejects any other workflow that names `--promote`, `--channel`,
  `v2-promote-writer` or `channels/devel`.

## Keys and trust

| Key | Format | Where | Signs |
|---|---|---|---|
| root | OpenSSL Ed25519 | `private/freesense-2.0-trust-2026-12-03/root.key`, to be moved offline (two copies) | `trust/root.json` only |
| signing | pkg(8) eddsa file | secret `FREESENSE_2_PKG_SIGNING_KEY_B64` of `signing-2.0` | repositories, release manifests, channel `test` |
| promote | OpenSSL Ed25519 | `promote.key`, held by the owner, never in GitHub | channel `devel` (later `stable`) |
| farm | pkg(8) eddsa file | secret `FREESENSE_2_FARM_SIGNING_KEY_B64` of `packages-2.0` | the package farm: its catalogue (pkg) and its records (Ed25519 `.sig`: farm.json, runs/, latest-run.json, current.json); build inputs only, `build/PIN.md`. The packages a run stages while it builds (`staging/`, `build/stage.py`) are unsigned and only ever given to the next farm run; nothing installs them |

Public keys in the repository: `keys/freesense-2.0-root.pub` and `keys/freesense-2.0-promote.pub` (PEM),
`keys/freesense-2.0-pkg.pub` (pkg format, the signing key), `keys/freesense-2.0-farm.pub` (pkg format, the farm key; a
build VM verifies the farm's catalogue with it, and `lock.json` `packages.key_sha256` pins it). `trust/root.json` + `.sig` is the key set (key ids, roles,
revoked list, expiry, version, channel roles); images carry the root public key. `scripts/ci/trust.py` holds the
verifiers (openssl for Ed25519; the CI key file keeps only the expanded secret, so it signs with a short RFC 8032
implementation that `openssl` verifies in the tests).

Root changes (new version, rotation, revocation): on the machine with the root key run
`python3 scripts/trust_sign.py create --root-key <root.key> --version N --expires YYYY-MM-DD [--revoke KEYID]`, commit
`trust/root.json` and `.sig` through a pull request; the next build publishes it. A leaked signing key: new signing key,
`--retire-signing`/`--revoke`, a new root version. `verify` checks the committed file.

## Promote (two steps, the promote key never leaves the owner)

1. Locally, with the promote key: `python3 scripts/promote_sign.py propose --key <promote.key> [--release test|<id>]`. It
   reads the public pkg2 (trust root, test channel, manifest), writes `promotion/devel.json` (sequence = live devel + 1,
   `updated` now, `expires` +30 days) and `devel.json.sig`, and prints the digest of the exact bytes and the two values
   `promote_document` (base64 of the file) and `promote_signature`. The proposal is valid for 24 hours.
2. `gh workflow run v2-promote.yml --ref main -f line=2.0 -f promote_document=... -f promote_signature=... -f rollback=false
   -f soak_days=3 -f soak_note="..."`, approved in `publish-2.0`. The job checks the soak inputs, then
   `publish_system.py --promote`: signature against the trust root (role promote for devel, key not revoked), canonical
   form, `updated` within 24 hours, sequence = stored + 1, the release equals the test channel's (unless `rollback=true`,
   which needs another release), the manifest on pkg2 has the SHA-256 the proposal names and a valid signing signature,
   every layer's `complete.json` is live; then it writes `devel.json` and `.sig`.
3. Rollback: the same flow with `--release <older id>` and `rollback=true`: a new sequence pointing at the older release.
   Renewing the expiry of the same release is a normal promotion of the test release again.

## Weekly job

`v2-weekly.yml` (dispatch only on `main`) runs `build/build check`, compares the digest of the resolved upstream packages
with `sources.deps_digest` of the release the test channel names (`scripts/ci/weekly.py`), stops when equal, otherwise
starts `v2-build.yml` with `security=true`, waits for it and opens an issue when the check or the build fails. It
publishes nothing itself and only the test channel moves. First runs are manual. The schedule needs the stub
`scripts/ci/stubs/v2-weekly-main.yml` on `main` as `.github/workflows/v2-weekly.yml` (Sunday 22:00 UTC; the job runs only when
the repository variable `V2_WEEKLY_ENABLED` is `true`).

- `publish_optional` (default true) requests a separate snapshot publication. The snapshot URL uses the SHA-256 of the
  signed repository tar. The publisher verifies every object through pkg2 before reporting success. An image made
  with this option carries the verified snapshot URL. An existing image needs a new trusted key and matching
  repository configuration delivered by a trusted update or reinstall.
