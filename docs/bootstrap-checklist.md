# Bootstrap checklist

What `FreeSense-org/freesense-builder` needs on GitHub and Cloudflare before its first build. Nothing here has been done; the
checklist only lists it. Every numbered item is a separate approval item: it changes shared settings, secrets or the
credential broker, and none follows from a request to push or merge code (R6, R7). Names only: no value, key or
credential is written in this file.

Order: 1 to 4 can be done in any order, 5 needs the keys of line 2.0 (prepared separately, not in this repository's
history), 6 and 7 gate the first publication, 8 to 11 wait for the cut-over of the 2.0 line from `freesense-os-base`.

## GitHub: repository settings

1. **Default branch and protection.** Default branch `main` (workflows run, and publish, only from `refs/heads/main`; the
   line files name it as `branch`). Ruleset on `main`: pull request or fast-forward push only, no force push, no deletion,
   required checks `2.0 checks` (`v2-ci.yml`) and `2.0 commit messages` (`v2-commits.yml`), linear history; merge by rebase
   or fast-forward, never squash (author address). Tags are never moved.
2. **Actions settings.** Actions allowed with pinned-by-SHA actions only (the lint enforces the pin), default workflow
   permission `read`, no pull request approval by Actions, fork pull requests need approval, artifact retention as the
   workflows set it (1 to 30 days).

## GitHub: environments, secrets, variables

3. **Environment `signing-2.0`.** Deployment branches: selected branches, `main` only. Required reviewers: the owner (decide;
   the 1.x signing environments use a reviewer). Secret: `FREESENSE_2_PKG_SIGNING_KEY_B64` (base64 of the 2.0 pkg signing
   key; set only after the owner's explicit OK, only here, never as a repository or organisation secret). Only the `sign`
   job of `v2-build.yml` names it; `workflow_lint.py` fails on any other use. No variable.
4. **Environment `publish-2.0`.** Deployment branches: `main` only. Required reviewers: the owner (this environment also approves
   `v2-promote.yml`, which moves the `devel` channel). Variable: `OPTIONAL_RELEASE_KEY_SHA256` (SHA-256 of the exact bytes of
   `keys/freesense-2.0-pkg.pub`; the publisher refuses a missing, mismatched or retired-test-key value before it asks for a
   credential). No secret: the jobs use the OIDC token (`id-token: write`) and the broker.
5. **Environment `packages-2.0`.** Deployment branches: `main` only. Secret: `FREESENSE_2_FARM_SIGNING_KEY_B64` (base64 of the
   farm's pkg signing key, `pkg key --create -t eddsa`; made by the owner, public half committed as
   `keys/freesense-2.0-farm.pub`). Only the `sign-farm` job of `v2-pin.yml` names it; `workflow_lint.py` fails on any other
   use. The farm key only protects build inputs: what devices install is signed with the pkg key of `signing-2.0`.
   **Environment `stage-2.0`.** Deployment branches: `main` only, no secret, no reviewer (the farm job waits hours for
   the runner). The `farm` job of `v2-pin.yml` uses it with the OIDC token to stage each package it builds (broker role
   `v2-farm-stager`: add and list below `pin/freebsd-16-amd64/staging/`, self-hosted runner only; `build/PIN.md`).
6. **Repository variables (optional, defaults off).** `V2_WEEKLY_ENABLED` (only read by the scheduled
   stub in `scripts/ci/stubs/`, which is not a workflow here), `V2_PIN_ENABLED` (turns on `v2-pin-renew.yml`: the pin is
   renewed once it is 30 days old), `FREESENSE2_UPLOAD_ISO` (keeps the nightly ISO as an
   artifact). Setting `V2_WEEKLY_ENABLED` is not enough to start its schedule: the stub must first be installed as a
   workflow, which is its own approval (R6). A later line (2.1, 3.0) adds `signing-<line>` and `publish-<line>` with the
   same secret and variable names in their own environments (`docs/lines.md`); 1.x lines are not built here.

## Runner

7. **Self-hosted runner access.** The build and image jobs and the farm job of `v2-pin.yml` use `runs-on: [self-hosted, build-runner]` (labels `self-hosted`,
   `build-runner`; `.github/actionlint.yaml` declares the label). The runner today serves `freesense-os-base`: either an
   organisation runner group that includes the new repository, or a second registration of the same host, with the same
   labels, the same user and `$HOME/freesense2` (stage results and the quota held by `scripts/ci/runner.py`), KVM and the
   package set `build/vm.py` needs. Decide which, and whether the new repository may use the group at all while 1.x builds
   run (the host's CPU and memory slice is shared).
   **1.x priority gate:** `scripts/ci/runner.py gate` and `watch` read the unfinished runs of this repository and of every
   repository in `runner.priority_repositories` of `line.json` (today `FreeSense-org/freesense-os-base`) with the job's
   `GITHUB_TOKEN`/`GH_TOKEN`; a run there that needs the runner stops or holds the build here. Required: Actions read access
   to that repository for the token (public repository: nothing to do; if it is private, a read token must be
   provided). The `1.x` workflows of the old repository do not look at builder runs; they keep priority only through this gate.
   The `v2-*` workflows of the old repository count as "own" for the gate (they match `workflows.prefix`) and are not
   protected against a parallel run: disable them before the first build here (item 11).

## Cloudflare: credential broker

8. **Worker role entries.** The broker is the Worker `freesense-r2-credential-broker` (`r2-credentials.freesense.org`).
   Its roles are in `broker/src/index.js` of `FreeSense-org/freesense-os-base` on `main`
   (also `broker/protocol-contract.json`, `broker/test/broker.test.js`, `docs/credential-broker.md`; the bucket names are
   `vars` in `broker/wrangler.jsonc`; `R2_PARENT_ACCESS_KEY_ID` and `R2_PARENT_SECRET_ACCESS_KEY` are the Worker's secrets and
   stay as they are). Changing it is a push to the old repository's `main` followed by a Worker deploy: two approvals
   (R7; a hook asks on pushes to `main`).
   The code binds exactly one repository (`GITHUB_REPOSITORY`, its repository id and the owner id in the OIDC `sub`
   `repo:FreeSense-org@<owner id>/<repository>@<repository id>`). The builder needs each role below added for
   `FreeSense-org/freesense-builder` (its own repository id) next to the existing entry, which stays until the old 2.0 workflows
   are retired. This needs a per-role repository field in the broker code, tests and contract. Each role is bound to `ref`
   `refs/heads/main`, the event `workflow_dispatch`, a GitHub-hosted runner, environment `publish-2.0`, and the reusable
   workflow named in the table (the job workflow ref `FreeSense-org/freesense-builder/.github/workflows/<file>@refs/heads/main`,
   started by `v2-build.yml` where the table says so):

   | Role | Bucket | Writes | Workflow (environment) |
   |---|---|---|---|
   | `v2-download-writer` | `freesense-downloads` | `v2/releases/devel/` | `v2-publish.yml`, called by `v2-build.yml` (`publish-2.0`) |
   | `v2-optional-writer` | `freesense-pkg2` | `v2/optional/` | `v2-publish-optional.yml`, called by `v2-build.yml` (`publish-2.0`) |
   | `v2-system-writer` | `freesense-pkg2` | `v2/base/`, `v2/system/`, `v2/releases/`, the objects `v2/trust/root.json` and `v2/channels/test.json`, each with `.sig` | `v2-publish-system.yml`, called by `v2-build.yml` (`publish-2.0`) |
   | `v2-promote-writer` | `freesense-pkg2` | the objects `v2/channels/devel.json` and `.sig` only | `v2-promote.yml`, dispatched directly (`publish-2.0`) |
   | `v2-mirror-writer` | `freesense-pkg2` | `pin/freebsd-16-amd64/` (the request prefix is `pin`) | `v2-pin.yml`, job `mirror`, dispatched directly (`publish-2.0`) |

   The copy of `broker/src/index.js` on the old repository's `main` lists only `v2-package-writer`, `v2-optional-writer`,
   `v2-system-writer` and `v2-download-writer`, with older paths (`v2/repositories/`, the `devel` channel written by the
   system role). The paths and the two roles `v2-promote-writer` and `v2-mirror-writer` that this code asks for are
   therefore either deployed from elsewhere or not yet in the Worker: compare with the deployed Worker before changing
   anything. Also decide whether a second line gets its own prefix and roles (a later 2.x or 3.x line, prefix from `r2.prefix`), which is the
   same kind of entry again.

## Cut-over of line 2.0 from `freesense-os-base`

9. **Product repositories' check workflows.** `freesense`, `freesense-packages`, `freesense-system-ports` and the website
   repositories call the shared checks as `FreeSense-org/freesense-os-base/.github/workflows/v2-check.yml@2.0` and
   `v2-commit-rules.yml@2.0`. Repointing them to `FreeSense-org/freesense-builder/...@main` is a change in each of those
   repositories (the lint accepts both spellings meanwhile).
10. **Scheduled starts.** The nightly build is the workflow `v2-nightly.yml` (20:00 UTC, only when the repository variable
   `V2_NIGHTLY_ENABLED` is `true`; it builds only after a source change and publishes the images as the website download).
   The pin renewal is the workflow `v2-pin-renew.yml` (18:00 UTC daily, only when `V2_PIN_ENABLED` is `true`; it starts
   `v2-pin.yml` once the pin is 30 days old). The weekly release check is a stub (`scripts/ci/stubs/`) that would be added
   as a workflow on `main` together with its variable from item 6. Enabling each is a separate decision (R6).
11. **Old workflows.** Disable the `v2-*` workflows of `freesense-os-base` (branch `2.0`) once the first build here is
    published, so both repositories never publish the same line; keep its environments and secret until the retirement of
    the old broker entries. Nothing in R2, the channels or `trust/` is edited by hand (R7).
12. **Keys and trust root.** The 2.0 pkg key pair, `keys/freesense-2.0-*.pub` and `trust/root.json` (+ `.sig`, signed with the
    owner's offline root key) are prepared in a separate task and are not touched here. Before the first build the committed
    public key, the environment secret of item 3 and the variable of item 4 must belong to the same key, and
    `trust/root.json` must list it as `signing`; the publisher uploads `root.json` only when its version is higher than the
    live one.
