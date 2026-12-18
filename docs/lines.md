# Release lines

A line is one product version the builder builds and publishes: today `2.0`; later lines such as 2.1 or 3.0 are added
the same way. 1.x lines are not built here: Stable 1.1 and Development 1.2 stay on `freesense-os-base`. Everything that
differs between lines lives in `lines/<line>/`, not in the code or the workflows.

    lines/2.0/line.json            names, buckets, hosts, keys, layers, channels (this file is the schema reference)
    lines/2.0/lock.json            the pins: FreeBSD source and base set, builder image, ports, the package farm
    lines/2.0/base-provides.json   what the pinned base packages provide (written by build/record_base.py)
    lines/2.0/farm.json            the ports the package farm builds, with forced options (build/farm.py)

`build/line.py` loads and validates these files. A tool picks its line with `--line NAME` (taken out of `sys.argv` by the
first call of `line.active()`), else the environment `FREESENSE_LINE`, else `2.0`. `active()` writes the choice back to
`FREESENSE_LINE`, so child processes and the build VM (`vm.PASSED_ON`) use the same line. `python3 build/line.py get KEY`
prints one value of `line.json` (dotted key) for shell steps; `list` prints the lines.

## line.json

| Key | Meaning | 2.0 |
|---|---|---|
| `schema`, `line` | `freesense.line/v1`; the folder name | `2.0` |
| `branch` | the one ref of this repository the workflows build and publish from | `main` |
| `source_branch` | branch of the product repositories (`freesense`, ports, packages) the line builds | `2.0` |
| `train` | platform ABI of System and Optional packages, `X.Y` of the release id | `2.0` |
| `build_id.prefix`, `.pattern`, `.minimum_updater` | `X.Y.Z-dev` prefix of build ids, the regular expression every id must match, default `minimum_updater` | `2.0.0-dev` |
| `archs[]` | `name`, `enabled`, `abi`; exactly one entry is enabled; must equal `target`/`targets` of `lock.json` | amd64 on, arm64 off |
| `channels` | `all` channel names, `build` (the one a build moves), `promote` (moved only by the promote workflow) | test, devel |
| `r2` | `endpoint`, `bucket_pkg`, `bucket_downloads`, `host_pkg`, `host_downloads`, `prefix` (first key segment of everything the line publishes), `pin_prefix` (the pin store, below `bucket_pkg`) | `v2`, `pin/freebsd-16-amd64` |
| `broker` | credential broker `url`, `audience` and the role names `download`, `optional`, `system`, `promote`, `mirror` | `v2-*-writer` |
| `signing` | `environment`, `key_secret` (environment secret, base64 pkg key), `pub_key_path`, `root_pub_path`, `promote_pub_path`, `root_json_path` (the `.sig` sits beside it) | `signing-2.0` |
| `publish.environment` | environment of the publish and promote jobs | `publish-2.0` |
| `schemas` | `release`, `complete`, `trust`, `channel`, `old_channel` schema names | `freesense.v2-*` |
| `layers[]` | package repository layers in build order: `name`, `repository`, `schema`; objects live at `<prefix>/<name>/<digest>/<arch>/` | base, system |
| `optional` | the Optional repository: `repository`, `schema`, `root` below the prefix | `FreeSense-optional` |
| `workflows.prefix` | file name prefix of the shared workflows (`v2-build.yml`, ...) | `v2-` |
| `runner.priority_repositories` | repositories whose runs have priority on the shared self-hosted runner; the gate (`scripts/ci/runner.py`) reads their runs too | `freesense-os-base` (1.x) |
| `workspace` | `org`, `build_checkout`, `sources` (`product`, `packages`, `system_ports`, `native`) and `tree` (see below) | |

Object keys the code derives (nothing else is spelled out): `<prefix>/<layer>/...`, `<prefix>/optional/...`,
`<prefix>/releases/<id>.json`, `<prefix>/trust/root.json`, `<prefix>/channels/<channel>.json` (each with `.sig`),
`<pin_prefix>/...`, downloads at `<prefix>/releases/devel/<id>/`. Public URLs are `<host_pkg>/<prefix>/...`. The
`freesense.v2-*` schema names stay as they are for 2.0: devices of that line read them.

## Workspace layout

The build driver, the build VM and the CI scripts address repositories as siblings below one workspace folder:

    <workspace>/freesense-os-base/        this repository (workspace.build_checkout; the old repository's name, kept for 2.0)
    <workspace>/freesense/                workspace.sources.product
    <workspace>/freesense-native/         workspace.sources.native
    <workspace>/freesense-system-ports/   workspace.sources.system_ports
    <workspace>/freesense-packages/       workspace.sources.packages

`workspace.tree` is the list of folders copied into the build VM. CI creates the workspace with
`scripts/assemble-workspace.py --repos repos --dest ws` from checkouts in `repos/<name>/` (the build repository in
`repos/<build_checkout>/`, the others by repository name). Tests expect the same sibling layout: the builder mounted as
`freesense-os-base` next to the product checkouts. `workflow_lint.py` rejects workflows that use another name for the build
checkout than `workspace.build_checkout`.

## Workflows

Every workflow with a `workflow_dispatch` or `workflow_call` trigger has an input `line` (a `choice` of the lines in
`lines/` for dispatches, default `2.0`) and the top-level `env: FREESENSE_LINE: ${{ inputs.line }}`; callers pass
`line: ${{ inputs.line }}`. Push-triggered workflows set `FREESENSE_LINE: '2.0'`. The environments are
`signing-${{ inputs.line }}` and `publish-${{ inputs.line }}`; the allowed ref is `refs/heads/<branch>`.

GitHub cannot read `line.json` inside an `if:`, so the workflows spell the branch, the signing secret name and the product
branch defaults out. `scripts/ci/workflow_lint.py` is the guard: it compares them with every `line.json` and fails when
they differ, when a line's `signing.environment`/`publish.environment` is not `signing-<line>`/`publish-<line>`, when two lines
disagree on `branch`, `signing.key_secret`, `workflows.prefix` or `workspace.build_checkout` (the shared workflows name each
once), or when a workflow lacks the `line` input. Its other rules are unchanged: only the `sign` job names the key secret,
only `v2-promote.yml` moves the promote channel, publish defaults, job graph, the self-hosted runner jobs.

## Add a line

1. Copy `lines/2.0` to `lines/<new>` (`lock.json`, `base-provides.json`, `line.json`) and change `line`, `source_branch`,
   `train`, `build_id`, `archs` (and the same architectures in `lock.json`), `r2.prefix`, `r2.pin_prefix`, the signing paths,
   the environment names (`signing-<new>`, `publish-<new>`), the broker role names and the schema names if the line needs
   new ones. `python3 build/line.py --line <new> get line` must work; `python3 -m unittest tests.test_line` checks the shape.
2. Add the line to the `options` of every `line` input (`.github/workflows/v2-*.yml`); `workflow_lint.py` fails until all agree.
3. Put new key files under `keys/` and `trust/` (a different key per line) and set the environment secret
   `signing.key_secret` in the new environment `signing-<new>`.
4. Create the environments, variables, runner access and broker roles listed in `docs/bootstrap-checklist.md`. Each is an
   approval item of its own.
5. Run `python3 scripts/ci/workflow_lint.py .`, the tests and the golden comparison of the 2.0 line again: adding a line must not
   change a byte of what 2.0 produces.

## Still fixed in code (not line configuration)

- The repo stage and the signing job build exactly the Base and System layers (`layers.json` rules, the `repo-base` and
  `repo-system` artifacts, the outputs of the `sign` job). `line.json` may list more layers; the publishers, trust checks and
  release signing loop over the list, the build stages and `v2-build.yml` do not yet.
- The release manifest has the fixed members `base`, `system`, `optional` (device format).
- Website repositories (`freesense.org`, docs, security) in `assemble-workspace.py`, `v2-check.yml` and `workflow_lint`.
- Installer media tooling (`scripts/installer/`) pins FreeBSD 15.1 amd64 boot code; arm64 is a parameter there.
- Lab scripts (`scripts/lab/`) and the guest agents' repository names (`FreeSense-base` and `FreeSense-system` in
  `build/guest/*.sh`) are 2.0 amd64 specific.
- `TEST_KEY_SHA256` in `publish_optional.py` (the retired test key), `$HOME/freesense2` on the runner, the artifact names.
