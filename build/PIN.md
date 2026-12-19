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
sets/<set>/packages/index.json       {"farms": [the newest farm ids of the set, newest first]} (unsigned; pruning only)
sets/<set>/packages/<id>/            a farm built on that set: All/*.pkg, packagesite.pkg (pkg-signed), meta.conf ...
sets/<set>/packages/<id>/farm.json   status, sequence, ports commit, osversion, origins, versions, failed, every file
sets/<set>/packages/runs/<UTC>.json  the record of each farm run (same content), complete or partial
sets/<set>/packages/latest-run.json  the newest run of the set, any status: where the next farm run continues
sets/<set>/packages/current.json     the newest complete farm: what builds take (expires after farm.current_valid_days)
(every .json of a farm but index.json has a .sig beside it: base64 Ed25519 by the farm key over exactly its bytes)
staging/<set>/<sha256>/<name>.pkg      each package a farm run built, the moment it was built (unsigned; next runs only)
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

## Renewal every 30 days (`v2-pin.yml`, `v2-pin-renew.yml`, `scripts/ci/pin_mirror.py`)

`check` reads `base_weekly`, verifies the signature and that the key is the recorded one (another key stops the renewal for the
owner to review), and compares with the lock; it also reads the freebsd-ports main commit. Nothing newer: the job succeeds and the
pin stays. A newer set: `mirror` copies it with the broker credential (role `v2-mirror-writer`, environment `publish-2.0`), moves
the pointers and prunes; `seed` assembles and uploads the builder image of the new set; the farm is built, signed and uploaded
(above); `propose` joins the parts (`scripts/ci/pin_mirror.py`: `lock-base.json`, `lock-image.json`, `lock-ports.json`,
`lock-farm.json`, `base-provides.json`) into `lock-proposal.json`, runs `build/build check` with it, uploads the artifact
`pin-proposal` and opens an issue that says whether the check passed. A person commits the proposal to `main` through a pull
request (CI checks it). The workflow pushes nothing and
starts no build (release policy R6); R2 is written only by this workflow (R7).

A pin lasts 30 days (`farm.pin_days` of line.json) from the run that pinned it, or until a run of `v2-pin.yml` started by
hand (`gh workflow run v2-pin.yml --ref main`), which renews it at once. `mirror` writes the time of the pin into the mirror's
`current.json` (`pinned_at`). `v2-pin-renew.yml` runs every day at 18:00 UTC, alone among the 1.x schedules, and only when the
repository variable `V2_PIN_ENABLED` is `true`: `pin_mirror.py due` compares the age of the pin with `pin_days` and, once it is
reached, starts `v2-pin.yml` without inputs. A younger pin stays and nothing else runs. When FreeBSD has nothing newer the
started run ends after `check` and the next day tries again. A security fix in the ports between two pins is
`v2-pin.yml ports_only=true`, which keeps the base set and its age.
The farm a build takes expires after `farm.current_valid_days` (45): longer than the pin, so the old farm still serves
builds while the renewal runs and its lock proposal is merged. `build/line.py` refuses a `pin_days` that leaves less than
a week for that. The farm job waits in `gate-farm` (GitHub-hosted) until the 20:00 UTC start window.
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
- `lock.json` `packages` is `{"farm": "current", "key_sha256": <sha256 of keys/freesense-2.0-farm.pub>}`: a build takes
  the newest complete farm of the pinned base set without a pull request. Its check stage reads `current.json` once,
  verifies its signature, its base set, its key and its expiry, and records the farm (id, sequence, catalogue checksum) in
  the check record; every later stage and the release manifest (`packages_repository`) use that farm. Each package is
  then checked against the sha256 of the catalogue whose checksum the signed record gives, and pkg in the build VM checks
  the catalogue's own pkg signature with the same key.
- Signing (`farm.signed`, `scripts/ci/trust.py`): the farm key is a pkg eddsa key. It signs the catalogue for pkg and the
  records with standard Ed25519 (RFC 8032), which the build host verifies with `openssl`. Only the `sign-farm` job sees
  the key (environment `packages-2.0`, GitHub-hosted, `main` only); the shared runner never does. A record without a
  signature, or one that does not verify, is an error, never "no record". `current.json` carries a sequence that only
  grows (the publish job refuses to move the pointers when another run moved them after the signing) and an expiry: an
  old farm cannot be put back, and a farm that is not renewed stops the builds instead of ageing silently.
- `v2-pin.yml` builds it: after a newer base set (with its builder image, which the farm's jail must match), or with
  `ports_only` for a ports fix between two pins. The farm job runs on the shared runner (gated like the build, 1.x first,
  and in the same concurrency group as the builds). The packages of the newest run of the set (`latest-run.json`, its
  signature verified, complete or partial) are given to poudriere, so only what changed or failed is built again
  (`clean` builds everything). When poudriere fails after building something, the run is still signed and published, as
  status `partial` with the ports that failed: fix the cause, run `v2-pin.yml ports_only=true` again, and it continues
  where the failed run stopped. A partial run never becomes `current.json`. `publish-farm` uploads a run once, then its
  records, then the pointers, and prunes the older farms of the set (`farm.keep` of line.json; never the current one).
  Pruning a whole set deletes its farms and records too.
- Nothing built is lost, also when a run is cancelled, times out or the runner crashes: the farm VM writes each package
  poudriere finishes to a virtio port, and the farm job checks its size and sha256 and puts it to `staging/<set>/` within
  seconds (`build/stage.py`; broker role `v2-farm-stager`, environment `stage-2.0`, add and list below `staging/` only,
  no secret). The next run gives poudriere, per package name, the newest staged package as well (checked against the
  sha256 in its name), and poudriere decides whether it is still current. Staged packages are never installed by a build:
  only a catalogue signed by the farm key is. A complete farm clears the staging of its set; pruning a set clears it too.
- While a new base set has no farm yet (the pin run that seeds its builder image), the builder's own tools come from the
  newest valid farm of an older kept set (`farm.host_repository`); builds of the new set wait for its own farm.
- Adding a dependency to a 2.0 source means: `build/farm-build list --write`, commit farm.json, run `v2-pin.yml
  ports_only=true`. Builds take the new farm as soon as it is complete. Until then `build/build check` names the package
  that is missing.

The first farm run takes hours (rust, go, qemu, php...): start it with `ignore_window=true`. Later runs build only what
changed. Before the first complete farm the lock names FreeBSD's `latest` catalogue (no `farm`), and check fails on the
forced options: nothing is built from it. The proposal of the first complete run switches the lock to follow the farm.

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
