# The pinned FreeBSD base package set (2.0)

FreeSense 2.0 builds its base from the packages FreeBSD publishes as `pkg.freebsd.org/FreeBSD:16:amd64/base_weekly`
(updated on Sundays), plus our own kernel (`FREESENSE`) and the repacked packages named in `lock.json` `freebsd_base.replace`.
FreeBSD removes old snapshots (the 16.0-CURRENT `PKGBASE-REPOS` tree is gone), so the set a build uses is kept in our own R2.

## What the lock pins

`lines/<line>/lock.json` `freebsd_base`:

| Field | Meaning |
|---|---|
| `set` | id of the set: the newest package timestamp, `20261129114322` |
| `version` | `16.snap<set>`; the version our repacked packages and the kernel derive from |
| `catalogue_sha256` | SHA-256 of `packagesite.pkg` of that set |
| `key_sha256` | SHA-256 of the public key file FreeBSD signs the catalogue with |
| `repository` | upstream `base_weekly`, the fallback |
| `mirror` | our R2 copy, `https://pkg2.freesense.org/pin/freebsd-16-amd64` |

`freebsd_source.commit` is the freebsd-src commit the set's kernel package was built from (`a6020486cc0c`,
`__FreeBSD_version` 1600032); `lines/<line>/base-provides.json` is written from the set's catalogue by `build/record_base.py`.

## How a build reads it (`build/pinset.py`, `stages.official_packages`)

1. The catalogue comes from `<mirror>/sets/<set>/packagesite.pkg`, then from upstream; it must have `catalogue_sha256`, a valid
   signature (pkg's scheme: RSA over the hex SHA-256 of `packagesite.yaml`) and the key `key_sha256`.
2. Each package file comes from `<mirror>/sets/<set>/<repopath>`, then upstream, and must match the checksum in the catalogue.
   A copy with another checksum is a failed place and the next is tried; a local `--mirror` directory is tried first.
3. The builder image (`builder_image`) is fetched the same way: `FREESENSE_BUILDER_IMAGE`, our mirror, then FreeBSD, each by sha256.

## R2 layout (prefix `pin/freebsd-16-amd64/`, bucket `freesense-pkg2`)

```
current.json                         {"set": newest}
index.json                           {"sets": [the newest three, newest first]}
sets/<set>/pin.json                  id, catalogue sha256, key fingerprint, every file with sha256 and size (written last)
sets/<set>/packagesite.pkg
sets/<set>/Hashed/<package>.pkg      the appliance packages (no -dbg, -lib32, -tests, src)
sets/<set>/packages/index.json       {"farms": [the newest farm ids of the set, newest first]}
sets/<set>/packages/<id>/            a farm built on that set: All/*.pkg, packagesite.pkg, meta.conf ...
sets/<set>/packages/<id>/farm.json   built_at, ports commit, osversion, origins, versions, every file (written last)
builder-image/<sha256>/<file>.qcow2.xz
```

A set is written once under its own id and never changed (conditional PUT). This replaces the earlier idea of moving files
between `current/` and `archive/<id>/`: a move is a copy and a delete of hundreds of megabytes, and builds read an exact,
immutable path either way. `current.json` and `index.json` are the only objects that are replaced.

## Retention

`pinset.PIN_KEEP = 3`: the newest set and the two before it. The renewal deletes older sets (the files their `pin.json` lists)
below `pin/freebsd-16-amd64/sets/` only, and never the set the lock pins; if the lock pins a set older than the newest three
the renewal keeps it, warns in the job summary, and the pin must be committed. `pinset.pin_is_kept` is the check.

## A failed renewal keeps the current pin

The order is: the set's files, `pin.json` last, then `index.json`, then `current.json`, then deletion of old sets. A failure at any
step (upstream unreachable, a bad signature or a different key, a checksum mismatch, an upload error) stops there: `current.json`,
`index.json`, the old sets and `lock.json` are as they were, the job fails and says so in its summary. `lock.json` is never changed by
the workflow, so builds keep using the pinned set whatever happens.

## Weekly renewal (`v2-pin.yml`, `scripts/ci/pin_mirror.py`)

`check` reads `base_weekly`, verifies the signature and that the key is the recorded one (another key stops the renewal for the
owner to review), and compares with the lock; it also reads the freebsd-ports main commit. Nothing newer: the job succeeds and the
pin stays. A newer set: `mirror` copies it with the broker credential (role `v2-mirror-writer`, environment `publish-2.0`), moves
the pointers and prunes; `seed` assembles and uploads the builder image of the new set; the farm is built, signed and uploaded
(above); `propose` joins the parts (`scripts/ci/pin_mirror.py`: `lock-base.json`, `lock-image.json`, `lock-ports.json`,
`lock-farm.json`, `base-provides.json`) into `lock-proposal.json`, runs `build/build check` with it, uploads the artifact
`pin-proposal` and opens an issue that says whether the check passed. A person commits the proposal to `main` through a pull
request (CI checks it). The workflow pushes nothing and
starts no build (release policy R6); R2 is written only by this workflow (R7).

`v2-pin.yml` is started by hand (`gh workflow run v2-pin.yml --ref main`) or weekly by the stub
`scripts/ci/stubs/v2-pin-main.yml` copied to `main` (a `schedule` runs only on the default branch): Sunday 18:00 UTC, about six hours
after FreeBSD's weekly set, alone among the 1.x schedules; it runs only when the repository variable `V2_PIN_ENABLED` is `true`.
The farm job waits in `gate-farm` (GitHub-hosted) until the 20:00 UTC start window.
The first run has to seed the mirror with the current pin (the set in the lock must still be what `base_weekly` publishes, or be
supplied by a person); the builder image under `builder-image/` is seeded separately because FreeBSD no longer publishes it.

## The package farm (`build/farm.py`, `build/farm-build`)

Every third-party package a 2.0 build takes (PHP and its extensions, kea, strongSwan, the cloud and build host tools...)
comes from our own farm, not from FreeBSD's `latest` catalogue. FreeBSD builds `latest` on its newest CURRENT, which
moves ahead of our pin (95 packages built on `__FreeBSD_version` 1600033 stopped the first 2.0 website build on a 1600032
pin), and its package builders lag the ports tree (PHP 8.6.1, a security release, sat in the ports tree for days before
it was a package). The farm is built with poudriere on exactly the pinned base, from a pinned freebsd-ports commit.

- `lines/<line>/farm.json` names the ports: every origin a build asks for (System, Optional Packages, build host,
  `poudriere` itself), with the options we force (`set`, `unset`, `why`; openvpn, strongSwan, miniupnpd and scponly). The
  origins are written by `build/farm-build list --write`; `build/build check` refuses a farm.json that no longer matches what
  the sources ask for, and a farm catalogue whose packages lack a forced option or were built for a newer FreeBSD.
- `lock.json` `packages` names the farm: `repository` (`<mirror>/sets/<set>/packages/<id>`), `catalogue_sha256` (checked by
  the driver before anything is read) and `key_sha256` (of `keys/freesense-2.0-farm.pub`; pkg in the build VM verifies the
  catalogue's signature with that key). `ports_source` is the commit the farm was built from.
- `v2-pin.yml` builds it: after a newer base set (with its builder image, which the farm's jail must match), or with
  `ports_only` for a ports fix between two pins. The farm job runs on the shared runner (gated like the build, 1.x first,
  and in the same concurrency group as the builds); the packages of the locked farm are given to poudriere, so only what
  changed is built again (`clean` builds everything). `sign-farm` signs it with the farm key (environment `packages-2.0`,
  GitHub-hosted), `publish-farm` uploads it once and prunes the older farms of the set (`farm.keep` of line.json; never
  the one the lock names). Pruning a whole set deletes its farms too.
- Adding a dependency to a 2.0 source means: `build/farm-build list --write`, commit farm.json, run `v2-pin.yml
  ports_only=true`, commit the proposal. Until then `build/build check` names the package that is missing.

The first farm run takes hours (rust, go, qemu, php...): start it with `ignore_window=true`. Later runs build only what
changed. The packages a run built are also kept on the runner (`$HOME/freesense2/farm-keep/<set>/`), even when the
run failed: the next run on the same base set gives them to poudriere and continues where the last one stopped (poudriere
still rebuilds a package whose version, options or dependencies changed). `clean=true` drops them; the disk quota may too. Before the first farm the lock names FreeBSD's `latest` catalogue (no `key_sha256`), and check fails on the
forced options: nothing is built from it.

## The builder image

`build/assemble_builder.py` makes the builder image from the pinned set (the same catalogue the base layer is made from):
every appliance package, `FreeBSD-kernel-generic` and `pkg` (from the locked package repository, the farm) are unpacked into a tree,
`/etc/rc` is wrapped so the first boot does what the packages' install scripts would (password and capability databases,
`/firstboot`), and `loader.conf`, `rc.conf` and `fstab` are written.

The file system is made by FreeBSD, not by Ubuntu's `makefs`. Ubuntu's `makefs` is the NetBSD tool: its UFS2 superblock sits
where FreeBSD's loader does not look, and its UFS1 output made init and fsck reject the root (ownership, "unexpected
inconsistency"). So the official FreeBSD release image pinned in `lines/<line>/bootstrap.json` (URL and sha256 from the
release's `CHECKSUM.SHA256`; fetched with `source.fetch_file`, which verifies the sha256) is booted once as a tool under QEMU.
It gets the tree as a tar on one virtio disk and an empty disk; its user-data script runs `gpart` (GPT: FAT32 ESP with the
pinned set's `loader.efi` as `EFI/BOOT/BOOTX64.EFI`, `freebsd-ufs` labelled `rootfs`), `newfs -U -L rootfs`, `tar -xpf` with
owners, and powers off. The target disk becomes the qcow2 (`qemu-img convert -c`). The bootstrap release only has to run
gpart, newfs and tar, so its version does not have to match the pinned set. Bump `bootstrap.json` when the release is
withdrawn from download.freebsd.org.

`v2-pin.yml image_test=true` runs this on a hosted runner without secrets or R2 access and boots the result (the smoke test).
Filling the lock's `builder_image` entry (file `<name>.qcow2.xz`, sha256, size, mirror URL below `builder-image/<sha>/`) is
done by the pin run after the image is uploaded; it is never edited by hand and image_test does not upload.

The run writes `<output>.xz` (xz of the qcow2) and prints its file name, size and sha256: these are the values of the lock's
`builder_image` entry (`file`, `size`, `sha256`). The smoke test also installs `cloud_packages` (qemu-tools) and runs
`qemu-img`, since the image is the build host of the cloud stage too.
