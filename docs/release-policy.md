# FreeSense builder release policy

Canonical rule set for versions, branches, tags and publication of releases
built by `freesense-builder`. Workflows, CI checks, `AGENTS.md` and agent
tooling cite these rule numbers. When this file and the code disagree, fix one
of them in the same pull request. The same rules apply to every line
(2.0 and later lines; 1.x stays on `freesense-os-base`); line specifics live in the line configuration.

## Lines

| Line | Release ID | Built from |
|---|---|---|
| Stable | `<line>.N` | a sealed lock of the line, sources on `RELENG_<train>` |
| Development | `<line>.0-dev.YYYYMMDD.G` | `main` heads, nightly |

`YYYYMMDD` is the UTC date of the product source commit and `G` the build
generation; the pair is unique and sorts by build. A Stable number is used
once. A cancelled or broken release is withdrawn, not reused, except for the
verified pre-build cancellation (R2).

## Rules

- **R1 Locked sources.** Stable is built only from a sealed lock whose source
  commits are reachable from `RELENG_<train>`. Merged locks are append-only:
  never edit or delete a sealed lock.
- **R2 No reuse.** A version number is used once. A cancelled or broken
  release is recorded in the line's withdrawn list with a reason and the
  release that supersedes it; the fix ships as the next number. A candidate
  cancelled before any component compilation or image assembly started may be
  dispatched later with the same version, but only if the lock and every build
  input are unchanged and the maintainer recorded the cancelled run and the
  reviewed logs for every architecture. Inconclusive evidence, a changed
  input or an existing withdrawal does not qualify.
- **R3 Candidate, test, seal.** A Stable release is built as a candidate,
  upgrade-tested on a VM from the current Stable release, and only then
  sealed. The seal needs a maintainer's approval in the publisher environment
  and makes the release live on devices; it cannot be undone.
- **R4 Soak time.** Two Stable seals are at least the line's soak hours
  apart. A security or broken-update fix may override this with a recorded
  `soak_override` reason in its lock.
- **R5 Tags.** Every sealed Stable release is tagged `v<release>` in the
  source repositories and in this repository at the commit that added the
  lock. Tags are immutable.
- **R6 Development nightlies.** Development publishes from `main` on its
  schedule. A manual dispatch needs an explicit request.
- **R7 Hands off publication data.** Channel manifests, R2 objects and
  download documents change only through workflows. Manual changes need an
  explicit, exact, authorized target. Pinned FreeBSD sets referenced by a
  lock, release, channel manifest or builder image are never pruned.
- **R8 Batch Stable patches.** A Stable patch is cut for a security fix, a
  regression or broken-update fix, or a reviewed batch, not per package.
- **R9 Release notes.** The notes of a release say which releases it
  supersedes or withdraws, and any action a user must take before updating.

## Stable procedure

1. Fix on `main` (pull request, CI green); cherry-pick with `-x` to
   `RELENG_<train>` through a pull request.
2. Write the lock from the `RELENG_<train>` heads (copy the previous lock,
   change release, version, source SHAs and notes).
3. Dispatch the candidate stage; upgrade-test on a VM.
4. Dispatch the seal stage and approve the publisher deployment. The seal
   checks R1, R2 and R4, signs the channel, tags the release and publishes.

To withdraw a release, record it with a reason and its superseding release,
ship the fix as the next number, and name the withdrawn release in the notes
(R9). Leftover downloads are removed only with an explicit, exact target (R7).

## Enforcement

| Layer | What it stops |
|---|---|
| CI | edited or deleted locks, gaps in numbering, invalid withdrawal lists |
| Workflow gate | building from commits outside `RELENG_<train>`, withdrawn numbers, seals inside the soak time, sealing without a finished candidate |
| GitHub | unapproved seals, moved or deleted tags, unreviewed maintenance commits |
| Agents | dispatching, tagging, pushing or touching publication data without asking |

The checks named here are carried over from `freesense-os-base` in a later
stage; until then they are policy, not code.
