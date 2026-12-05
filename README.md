# freesense-builder

Build plane for FreeSense 1.2 and 2.0: the build driver, FreeBSD pin
handling, layered package repositories, signing and publication scripts, kernel
patches, test suite and the `v2-*` GitHub Actions workflows.

This is not a product repository. Product sources live in `freesense`,
`freesense-system-ports`, `freesense-packages` and the other FreeSense
repositories; this repository only builds, signs and publishes them.

Status: imported from the 2.0 branch of `freesense-os-base` without behaviour
change. Remaining line-specific constants are listed in
`docs/stage2-hardcodes.md`. Release rules: `docs/release-policy.md`.

Run the tests (Linux, from the repository root):

    python -m unittest discover -s tests -p 'test_*.py'

Stable 1.1 is still built from sealed locks in `freesense-os-base`, not here.
