# freesense-builder guidance

- Read `README.md` and `docs/release-policy.md` before any release, version,
  tag, workflow dispatch, signing or publication work.
- Follow the coding standard of `freesense` (types, small pure functions,
  focused tests). Match surrounding code first.
- Commits: `Area: what changed`, author and committer `dev@freesense.org`,
  `Release-Note: skip` in the body for internal work. No personal names or
  addresses anywhere.
- Push fast-forward only. Never force-push, never rewrite shared history,
  never `gh pr merge`.
- Never print, commit or copy secrets or keys. Refer to them by variable or
  file name.
- Do not dispatch workflows or touch R2 or channel data unless the owner asks
  for that exact action (R6, R7).
- Release rules in short: R1 build only from sealed locks, never edit one; R2
  a version is used once; R3 candidate, test, seal; R4 soak between seals;
  R5 tags are immutable; R6 nightlies publish, manual runs need a request;
  R7 publication data changes only through workflows; R8 batch patches;
  R9 notes name superseded releases.
- Run the tests in Linux (`python:3.12-alpine` with bash, jq, git) before
  pushing; run `scripts/ci/workflow_lint.py` and ShellCheck on shell changes.
