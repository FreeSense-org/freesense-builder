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
owner to review), and compares with the lock. Nothing newer: the job succeeds and the pin stays. A newer set: `mirror` copies it
with the broker credential (role `v2-mirror-writer`, environment `publish-2.0`), moves the pointers and prunes; `propose` uploads
`lock-proposal.json` and `base-provides.json` as the artifact `pin-proposal` and opens an issue. A person commits the proposal to
`2.0` (CI checks it; `build/build check` shows whether the patch series applies to the new commit). The workflow pushes nothing and
starts no build (release policy R6); R2 is written only by this workflow (R7).

`v2-pin.yml` is started by hand (`gh workflow run v2-pin.yml --ref 2.0`) or weekly by the stub
`scripts/ci/stubs/v2-pin-main.yml` copied to `main` (a `schedule` runs only on the default branch): Sunday 18:00 UTC, about six hours
after FreeBSD's weekly set, alone among the 1.x schedules; it runs only when the repository variable `V2_PIN_ENABLED` is `true`.
The first run has to seed the mirror with the current pin (the set in the lock must still be what `base_weekly` publishes, or be
supplied by a person); the builder image under `builder-image/` is seeded separately because FreeBSD no longer publishes it.

## The builder image

`build/assemble_builder.py` makes the builder image from the pinned set (the same catalogue the base layer is made from):
every appliance package, `FreeBSD-kernel-generic` and `pkg` (from the locked `latest` repository) are unpacked into a tree,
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
