# freesense-builder

Build plane for FreeSense 2.0 and later lines: the build driver, FreeBSD pin
handling, layered package repositories, signing and publication scripts, kernel
patches, test suite and the `v2-*` GitHub Actions workflows.

This is not a product repository. Product sources live in `freesense`,
`freesense-system-ports`, `freesense-packages` and the other FreeSense
repositories; this repository only builds, signs and publishes them.

Status: imported from the 2.0 branch of `freesense-os-base`; line-specific values now
live in `lines/<line>/` (`docs/lines.md`), what the new repository needs before a first
build is in `docs/bootstrap-checklist.md`. `docs/stage2-hardcodes.md` is the original
list of hardcodes. Release rules: `docs/release-policy.md`.

Run the tests (Linux, from the repository root):

    python -m unittest discover -s tests -p 'test_*.py'

Stable 1.1 is still built from sealed locks in `freesense-os-base`, not here.
