#!/usr/bin/env python3
"""The rules every FreeSense builder workflow follows: build only, nothing published, GitHub-hosted runners.

Names, branch, environments and the signing secret come from lines/<line>/line.json (build/line.py); the text below says
"2.0" where the shipped line is meant. Every workflow with a dispatch or call trigger has a `line` input that names a line
of this repository, and a top-level env FREESENSE_LINE.

The devel channel is moved only by v2-promote.yml (a manual dispatch with the owner's detached signature and soak evidence;
broker role v2-promote-writer); v2-weekly.yml (dispatch only; the schedule is a stub on main) may write `actions` and
`issues`, starts only v2-build.yml with security=true and publishes nothing itself;
every other workflow publishes to the test channel and may not name devel, --promote or --channel.
The image and Optional publishers are callable workflows. Each has one GitHub-hosted publish job using the
publish-2.0 environment and a short-lived OIDC identity. The build calls the image publisher after smoke tests
for publish=true, and the Optional and System repository publishers after signing and qualification for
publish_optional=true and publish_system=true. All require an explicit 2.0 branch dispatch. Nightly runs publish too: the
nightly start (v2-nightly.yml, scheduled, may write `actions` and `issues`) starts v2-build.yml with cloud_images and publish,
and only when a source commit changed. The pin renewal (v2-pin-renew.yml, scheduled, may write `actions`) starts only
v2-pin.yml, and only when the pin is farm.pin_days old. The inputs keep their defaults for manual runs: publish_optional and publish_system
true, publish, upload_iso and cloud_images false.

usage: workflow_lint.py [--dispatcher FILE ...] PATH...

The exceptions to "no secrets, no environment" are the `sign` job of v2-build.yml (environment signing-2.0 and the secret
of the 2.0 repository key) and the `sign-farm` job of v2-pin.yml (environment packages-2.0 and the farm key), on main only;
the publishers, and in v2-pin.yml the jobs mirror, seed and publish-farm, name publish-2.0 and the OIDC token. The farm job
of v2-pin.yml names stage-2.0 and the OIDC token and no secret: on the self-hosted runner it may only stage packages
(broker role v2-farm-stager, build/stage.py).

The self-hosted runner also builds 1.x. Only the jobs base, packages, image and cloud of v2-build.yml and farm of
v2-pin.yml may use it, and only when the workflow can be started by workflow_dispatch alone, each job is limited to a
dispatch of the main branch,
waits for its own hosted gate job (scripts/ci/runner.py gate), has a time limit and uses no sudo and no /tmp.

PATH is a workflow file or a directory that is searched for .github/workflows/*.yml. --dispatcher names a file that
may hold `actions: write` (the stub on main that only starts the 2.0 build). Text rules, no YAML library needed.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "build"))
import line as release_line  # noqa: E402

# Every line of this repository. The workflows are shared, so what they name must be the same for all of them.
LINES = [release_line.load(name, ROOT) for name in release_line.names(ROOT)]
FIRST = LINES[0].data
BRANCH = FIRST["branch"]
PREFIX = FIRST["workflows"]["prefix"]
KEY_SECRET = FIRST["signing"]["key_secret"]
FARM_SECRET = FIRST["farm"]["key_secret"]
REF = f"github.ref == 'refs/heads/{BRANCH}'"

FORBIDDEN = (
    (r"\bsecrets\s*[.:\[]", "no secrets"),
    (r"\bid-token\b", "no OIDC token"),
    (r"^\s*environment\s*:", "no deployment environment"),
    (r"self-hosted|build-runner", "the self-hosted runner is only for the gated build jobs"),
    (r"\bpull_request_target\b", "pull_request_target runs fork code with write access"),
    (r"\bworkflow_run\b", "workflow_run chains privileged runs"),
    (r"\b(rclone|wrangler|fsbuild)\b", "publication tool"),
    (r"\baws\s+s3|\bR2_[A-Z_]+|r2\.cloudflarestorage|cloudflare/", "publication storage"),
    (r"\bpages\s+deploy\b|\bnpm\s+publish\b|\bdocker\s+push\b", "publication command"),
    (r"\bgh\s+release\b|\bgh\s+pr\s+(create|merge)\b|\bgit\s+(push|tag)\b", "no release, tag or push from a workflow"),
)
# Writes a 2.0 workflow may ask for. security-events uploads scan results to this repository.
WRITABLE = {"security-events"}
# The one exception: the job that signs the 2.0 test package repository (scripts/ci/signing.md).
SIGNING_WORKFLOW = f"{PREFIX}build.yml"
SIGNING_JOB = "sign"
SIGNING_ENVIRONMENT = re.compile(r"^    environment: signing-\$\{\{ inputs\.line \}\}\s*$")
SIGNING_SECRET = re.compile(rf"^          [A-Z0-9_]+: \$\{{\{{ secrets\.{KEY_SECRET} \}}\}}\s*$")
SIGNING_CONDITION = f"    if: {REF} && github.event_name == 'workflow_dispatch'"
SIGNING_ACTIONS = ("actions/checkout@", "actions/download-artifact@", "actions/upload-artifact@")
# The other one: the job of v2-pin.yml that signs the package farm with the farm key.
FARM_SIGNING_JOB = "sign-farm"
# A failed farm run that built something is signed too (status partial), so that the next run continues from it.
FARM_SIGNING_CONDITION = (SIGNING_CONDITION + " && !cancelled() && (needs.farm.outputs.status == 'complete' || "
                          "needs.farm.outputs.status == 'partial')")
FARM_SIGNING_ENVIRONMENT = re.compile(r"^    environment: packages-\$\{\{ inputs\.line \}\}\s*$")
FARM_SIGNING_SECRET = re.compile(rf"^          [A-Z0-9_]+: \$\{{\{{ secrets\.{FARM_SECRET} \}}\}}\s*$")
# The only jobs that may use the self-hosted runner: the build's and the farm's of v2-pin.yml.
RUNNER_JOBS = ("base", "packages", "image", "cloud", "farm")
RUNNER_LABELS = "    runs-on: [self-hosted, build-runner]"
RUNNER_CONDITION = f"    if: github.event_name == 'workflow_dispatch' && {REF}"
RUNNER_ONLY_TRIGGER = ["workflow_dispatch"]
# An image by its name, or a whole folder of the build that holds images.
IMAGES = re.compile(r"\.(iso|img|raw|qcow2|vmdk|pkg)\b|work/out/(cloud|iso)(/\*+)?\s*$", re.IGNORECASE | re.MULTILINE)
# The publication exception.
PUBLISH_WORKFLOW = f"{PREFIX}publish.yml"
OPTIONAL_PUBLISH_WORKFLOW = f"{PREFIX}publish-optional.yml"
SYSTEM_PUBLISH_WORKFLOW = f"{PREFIX}publish-system.yml"
PROMOTE_WORKFLOW = f"{PREFIX}promote.yml"
WEEKLY_WORKFLOW = f"{PREFIX}weekly.yml"
NIGHTLY_WORKFLOW = f"{PREFIX}nightly.yml"
PIN_WORKFLOW = f"{PREFIX}pin.yml"
PIN_RENEW_WORKFLOW = f"{PREFIX}pin-renew.yml"
BUILD_WORKFLOW = SIGNING_WORKFLOW
PUBLISH_WORKFLOWS = (PUBLISH_WORKFLOW, OPTIONAL_PUBLISH_WORKFLOW, SYSTEM_PUBLISH_WORKFLOW)
# Only v2-promote.yml may move the devel channel: no other workflow names it, the promote mode or its broker role.
DEVEL_ONLY = re.compile("|".join([r"--promote\b", r"--channel\b", *(re.escape(role) for role in sorted({l.role("promote") for l in LINES})),
                                  *(f"channels/{re.escape(channel)}" for channel in sorted({l.promote_channel for l in LINES})),
                                  re.escape(PROMOTE_WORKFLOW)]), re.IGNORECASE)
PUBLISH_JOB = "publish"
PUBLISH_ENVIRONMENT = "    environment: publish-${{ inputs.line }}"
PUBLISH_TOKEN = "      id-token: write"
PUBLISH_ACTIONS = ("actions/checkout@", "actions/download-artifact@")
PUBLISH_CONDITION = f"    if: github.event_name == 'workflow_dispatch' && {REF}"
def passed(job: str) -> str:
    return f"(needs.{job}.result == 'success' || needs.{job}.result == 'skipped')"


# Packages first, then downloads: the image publisher runs after both package publishers.
CALL_CONDITION = (PUBLISH_CONDITION + " && inputs.publish && !cancelled()"
                  + " && needs.check.result == 'success' && needs.image.result == 'success' && needs.cloud.result == 'success'"
                  + f" && {passed('publish-optional')} && {passed('publish-system')}")
# Nothing is uploaded unless every job of the run succeeded or was skipped.
EVERY_JOB = ("gate-base", "base", "gate-packages", "packages", "gate-image", "image", "gate-cloud", "cloud")
ALL_PASSED = (PUBLISH_CONDITION + " && !cancelled() && needs.check.result == 'success' && needs.sign.result == 'success' && "
              + " && ".join(passed(job) for job in EVERY_JOB))
OWN = re.compile(r"^(\./|FreeSense-org/freesense-(os-base|builder)/\.github/workflows/[\w.-]+@(2\.0|main)$)")
UNTRUSTED = re.compile(r"\$\{\{[^}]*\b(inputs\.|github\.event\.|github\.head_ref|github\.ref_name)")


def code_lines(text: str) -> list[str]:
    """The lines without comments."""
    return [re.sub(r"(^|\s)#.*$", "", line) for line in text.splitlines()]


def blocks(lines: list[str], key: str):
    """(line number, indent, header, body) of every `key:` mapping or block scalar."""
    pattern = re.compile(rf"^(\s*(?:- )?){key}\s*:(.*)$")
    for number, line in enumerate(lines):
        match = pattern.match(line)
        if not match:
            continue
        indent = len(match[1])
        body = []
        for following in lines[number + 1:]:
            if following.strip() and len(following) - len(following.lstrip()) <= indent:
                break
            body.append(following)
        yield number, indent, match[2].strip(), body


def job_range(lines: list[str], name: str) -> range:
    """The line indexes of one job of `jobs:`."""
    for number, line in enumerate(lines):
        if line.rstrip() == f"  {name}:" and "jobs:" in (other.rstrip() for other in lines[:number]):
            end = next((after for after in range(number + 1, len(lines)) if re.match(r"^ {0,2}\S", lines[after])), len(lines))
            return range(number, end)
    return range(0)


def signing_exception(lines: list[str], name: str = SIGNING_JOB, environment_line: re.Pattern = SIGNING_ENVIRONMENT,
                      secret_line: re.Pattern = SIGNING_SECRET, condition: str = SIGNING_CONDITION) -> tuple[set[int], list[str]]:
    """The lines of the signing job that may name the environment and the secret, and what is wrong with that job."""
    job = job_range(lines, name)
    environment = [number for number in job if environment_line.match(lines[number])]
    secret = [number for number in job if secret_line.match(lines[number])]
    if not environment and not secret:
        return set(), []
    problems = []
    if len(environment) != 1 or len(secret) != 1:
        problems.append("the signing job names its environment once and its secret once")
    if condition not in [lines[number].rstrip() for number in job]:
        problems.append(f"the signing job runs only for a dispatch of the {BRANCH} branch")
    if any(re.match(r"^\s+[a-z-]+\s*:\s*writeb", lines[number]) for number in job):
        problems.append("the signing job has no write permission")
    if "      contents: read" not in [lines[number].rstrip() for number in job]:
        problems.append("the signing job sets its own permissions")
    for number in job:
        action = re.match(r"^\s*(?:- )?uses\s*:\s*(\S+)", lines[number])
        if action and not action[1].startswith(SIGNING_ACTIONS):
            problems.append(f"the signing job uses only checkout and the artifact actions, not {action[1]}")
    if any(re.match(r"^\s*pull_request", line) for line in lines):
        problems.append("a workflow with the signing job has no pull request trigger")
    return set(environment[:1] + secret[:1]), [f"{job.start + 1}: {problem}" for problem in problems]


def publish_exception(lines: list[str]) -> tuple[set[int], list[str]]:
    """The lines of v2-publish.yml that may name the environment and the OIDC token, and what is wrong with it."""
    job = job_range(lines, PUBLISH_JOB)
    body = [lines[number].rstrip() for number in job]
    environment = [number for number in job if lines[number].rstrip() == PUBLISH_ENVIRONMENT]
    token = [number for number in job if lines[number].rstrip() == PUBLISH_TOKEN]
    problems = []
    if triggers(lines) != ["workflow_call"]:
        problems.append("the publisher is only called by another workflow")
    jobs = lines[next((n for n, line in enumerate(lines) if line.rstrip() == "jobs:"), len(lines)) + 1:]
    if [line.rstrip() for line in jobs if re.match(r"^  \S", line)] != [f"  {PUBLISH_JOB}:"]:
        problems.append("the publisher has the one job publish")
    for wanted in (PUBLISH_CONDITION, "    runs-on: ubuntu-24.04", "      contents: read"):
        if wanted not in body:
            problems.append(f"the publish job needs the line: {wanted.strip()}")
    if len(environment) != 1 or len(token) != 1:
        problems.append("the publish job names its environment once and its token once")
    for number in job:
        action = re.match(r"^\s*(?:- )?uses\s*:\s*(\S+)", lines[number])
        if action and not action[1].startswith(PUBLISH_ACTIONS):
            problems.append(f"the publish job uses only checkout and download-artifact, not {action[1]}")
        if re.match(r"^\s+[a-z-]+\s*:\s*write", lines[number]) and lines[number].rstrip() != PUBLISH_TOKEN:
            problems.append("the publish job has no other write permission")
    if problems:
        return set(), [f"{job.start + 1}: {problem}" for problem in problems]
    return {environment[0], token[0]}, []


SYSTEM_CALL_CONDITION = ALL_PASSED + " && inputs.publish_system && " + passed("publish-optional")


def call_exception(lines: list[str], optional: bool = False, system: bool = False) -> tuple[set[int], list[str]]:
    """The OIDC token line of the job of v2-build.yml that calls the publisher, and what is wrong with that job."""
    job = job_range(lines, "publish-system" if system else "publish-optional" if optional else PUBLISH_JOB)
    call = f"    uses: ./.github/workflows/{SYSTEM_PUBLISH_WORKFLOW if system else OPTIONAL_PUBLISH_WORKFLOW if optional else PUBLISH_WORKFLOW}"
    condition = (SYSTEM_CALL_CONDITION if system else ALL_PASSED + " && inputs.publish_optional" if optional
                 else CALL_CONDITION)
    every = {"check", "sign", *EVERY_JOB}
    required = ({*every, "publish-optional"} if system else every if optional
                else {"check", "image", "cloud", "publish-optional", "publish-system"})
    body = [lines[number].rstrip() for number in job]
    token = [number for number in job if lines[number].rstrip() == PUBLISH_TOKEN]
    if not token and call not in body:
        return set(), []
    problems = []
    if call not in body or len(token) != 1:
        problems.append("only the call of the designated publisher gets the OIDC token, once")
    if [line for line in body if line.startswith("    if:")] != [condition]:
        problems.append(f"publication runs only for an authorized {BRANCH} dispatch")
    needs = next((line for line in body if line.startswith("    needs:")), "")
    if not required <= set(re.findall(r"[\w-]+", needs)):
        problems.append("publication waits for the required qualification jobs")
    if triggers(lines) != ["workflow_dispatch"]:
        problems.append("a publishing workflow is started by workflow_dispatch only")
    if problems:
        return set(), [f"{job.start + 1}: {problem}" for problem in problems]
    return {token[0]}, []


def triggers(lines: list[str]) -> list[str]:
    """The event names under the top-level `on:`."""
    for number, line in enumerate(lines):
        header = re.match(r"^on\s*:(.*)$", line)
        if not header:
            continue
        if header[1].strip():
            return re.findall(r"[a-z_]+", header[1])
        names = []
        for following in lines[number + 1:]:
            if following.strip() and not following.startswith(" "):
                break
            if found := re.match(r"^  ([a-z_]+)\s*:", following):
                names.append(found[1])
        return names
    return []


def runner_exception(lines: list[str]) -> tuple[set[int], list[str]]:
    """The `runs-on` lines that may name the self-hosted runner, and what is wrong with their jobs."""
    allowed, problems = set(), []
    for name in RUNNER_JOBS:
        job = job_range(lines, name)
        body = [lines[number].rstrip() for number in job]
        labels = [number for number in job if lines[number].rstrip() == RUNNER_LABELS]
        if not labels:
            continue
        wrong = []
        if triggers(lines) != RUNNER_ONLY_TRIGGER:
            wrong.append("a workflow with a self-hosted job is started by workflow_dispatch only")
        if not any(line == RUNNER_CONDITION or line.startswith(RUNNER_CONDITION + " && ") for line in body):
            wrong.append(f"it runs only for a dispatch of the {BRANCH} branch")
        if any("||" in line or "always()" in line for line in body if line.startswith("    if:")):
            wrong.append("its condition may not be widened")
        needs = next((line for line in body if line.startswith("    needs:")), "")
        if f"gate-{name}" not in re.findall(r"[\w-]+", needs):
            wrong.append(f"it waits for the job gate-{name}")
        gate = [lines[number] for number in job_range(lines, f"gate-{name}")]
        if (not any(re.match(r"^    runs-on: ubuntu-[\w.]+\s*$", line) for line in gate)
                or not any(re.search(r"scripts/ci/runner\.py gate\s*$", line) for line in gate)
                or any("continue-on-error" in line for line in gate)):
            wrong.append(f"gate-{name} is a GitHub-hosted job that runs scripts/ci/runner.py gate and may fail")
        if not any(re.match(r"^    timeout-minutes: \d+\s*$", line) for line in body):
            wrong.append("it has a time limit")
        if any(re.search(r"\bsudo\b", line) for line in body):
            wrong.append("it uses no sudo")
        if any(re.search(r"(?<![\w}.])/tmp\b", line) for line in body):
            wrong.append("it keeps nothing in /tmp, which is memory on that host")
        if not any("scripts/ci/runner.py clean" in line for line in body):
            wrong.append("it cleans up its virtual machine")
        problems += [f"{job.start + 1}: job {name}: {problem}" for problem in wrong]
        if not wrong:
            allowed.update(labels)
    return allowed, problems


# Package repositories are published by every run; images and downloads only on request.
INPUT_DEFAULTS = {"publish_optional": "true", "publish_system": "true",
                  "publish": "false", "upload_iso": "false", "cloud_images": "false", "security": "false"}


def input_defaults(lines: list[str]) -> list[str]:
    """What is wrong with the defaults of the publication inputs of v2-build.yml."""
    found, name = {}, ""
    for line in lines:
        if line and not line.startswith(" "):
            name = ""
        if match := re.match(r"^      ([a-z_]+):\s*$", line):
            name = match[1]
        elif name and (match := re.match(r"^        default:\s*['\"]?([\w.-]*)['\"]?\s*$", line)):
            found[name] = match[1]
    return [f"input {key} defaults to {found.get(key, 'nothing')}, it must be {want}"
            for key, want in INPUT_DEFAULTS.items() if found.get(key) != want]


def promote_exception(lines: list[str]) -> tuple[set[int], list[str]]:
    """The lines of v2-promote.yml that may name the environment and the OIDC token, and what is wrong with it."""
    job = job_range(lines, "promote")
    body = [lines[number].rstrip() for number in job]
    environment = [number for number in job if lines[number].rstrip() == PUBLISH_ENVIRONMENT]
    token = [number for number in job if lines[number].rstrip() == PUBLISH_TOKEN]
    problems = []
    if triggers(lines) != ["workflow_dispatch"]:
        problems.append("the promotion is started by workflow_dispatch only")
    jobs = lines[next((n for n, line in enumerate(lines) if line.rstrip() == "jobs:"), len(lines)) + 1:]
    if [line.rstrip() for line in jobs if re.match(r"^  \S", line)] != ["  promote:"]:
        problems.append("the promotion has the one job promote")
    for wanted in (PUBLISH_CONDITION, "    runs-on: ubuntu-24.04", "      contents: read"):
        if wanted not in body:
            problems.append(f"the promote job needs the line: {wanted.strip()}")
    if len(environment) != 1 or len(token) != 1:
        problems.append("the promote job names its environment once and its token once")
    text = "\n".join(body)
    if not re.search(r"SOAK_DAYS\}\"? =~ .*\(\( 10#\$\{SOAK_DAYS\} < 3 \)\)", text, re.DOTALL) or "exit 1" not in text:
        problems.append("the promote job refuses unless the soak is at least 3 days")
    if "(( ${#SOAK_NOTE} < 20 ))" not in text:
        problems.append("the promote job refuses an empty soak note")
    if text.count("publish_system.py --promote") != 1 or "--build-id" in text or "--artifact" in text:
        problems.append("the promote job only runs publish_system.py --promote")
    for name in ("PROMOTE_DOCUMENT_B64", "PROMOTE_SIGNATURE_B64", "PROMOTE_ROLLBACK"):
        if not re.search(rf"^\s+{name}: \$\{{\{{ inputs\.[a-z_]+ \}}\}}\s*$", text, re.MULTILINE):
            problems.append(f"the promote job takes {name} from a workflow input: the owner's signature is checked in the job")
    for number in job:
        action = re.match(r"^\s*(?:- )?uses\s*:\s*(\S+)", lines[number])
        if action and not action[1].startswith("actions/checkout@"):
            problems.append(f"the promote job uses only checkout, not {action[1]}")
        if re.match(r"^\s+[a-z-]+\s*:\s*write", lines[number]) and lines[number].rstrip() != PUBLISH_TOKEN:
            problems.append("the promote job has no other write permission")
    if problems:
        return set(), [f"{job.start + 1}: {problem}" for problem in problems]
    return {environment[0], token[0]}, []


PIN_JOBS = ["check", "mirror", "seed", "gate-farm", "farm", "sign-farm", "publish-farm", "propose", "image_test"]
# The jobs of v2-pin.yml that hold the mirror credential, and the actions each may use.
PIN_PUBLISHERS = {"mirror": ("actions/checkout@",), "seed": PUBLISH_ACTIONS, "publish-farm": PUBLISH_ACTIONS}
STAGE_ENVIRONMENT = "    environment: stage-${{ inputs.line }}"


def pin_exception(lines: list[str]) -> tuple[set[int], list[str]]:
    """The lines of v2-pin.yml that may name the environment and the OIDC token (the jobs mirror, seed and publish-farm),
    and what is wrong with it. The workflow mirrors FreeBSD's base packages, the builder image and the package farm into
    our R2, opens an issue and pushes, tags and builds nothing else."""
    allowed, problems = set(), []
    if triggers(lines) != ["workflow_dispatch"]:
        problems.append("the pin renewal is started by workflow_dispatch only (the schedule lives in the stub on main)")
    jobs = lines[next((n for n, line in enumerate(lines) if line.rstrip() == "jobs:"), len(lines)) + 1:]
    if [line.rstrip() for line in jobs if re.match(r"^  \S", line)] != [f"  {name}:" for name in PIN_JOBS]:
        problems.append(f"the pin renewal has the jobs {', '.join(PIN_JOBS)}")
    for name in PIN_JOBS:
        if not any(lines[number].startswith("    if:") and REF in lines[number] for number in job_range(lines, name)):
            problems.append(f"the pin job {name} runs only for the {BRANCH} branch")
    for name, actions in PIN_PUBLISHERS.items():
        job = job_range(lines, name)
        body = [lines[number].rstrip() for number in job]
        environment = [number for number in job if lines[number].rstrip() == PUBLISH_ENVIRONMENT]
        token = [number for number in job if lines[number].rstrip() == PUBLISH_TOKEN]
        for wanted in ("    runs-on: ubuntu-24.04", "      contents: read"):
            if wanted not in body:
                problems.append(f"the {name} job needs the line: {wanted.strip()}")
        if len(environment) != 1 or len(token) != 1:
            problems.append(f"the {name} job names its environment once and its token once")
        else:
            allowed |= {environment[0], token[0]}
        for number in job:
            action = re.match(r"^\s*(?:- )?uses\s*:\s*(\S+)", lines[number])
            if action and not action[1].startswith(actions):
                problems.append(f"the {name} job uses only {' and '.join(a.rstrip('@') for a in actions)}, not {action[1]}")
            if re.match(r"^\s+[a-z-]+\s*:\s*write", lines[number]) and lines[number].rstrip() != PUBLISH_TOKEN:
                problems.append(f"the {name} job has no other write permission")
    # The farm job stages packages on the self-hosted runner: its own environment (main only, no secret) and the token.
    job = job_range(lines, "farm")
    body = [lines[number].rstrip() for number in job]
    environment = [number for number in job if lines[number].rstrip() == STAGE_ENVIRONMENT]
    token = [number for number in job if lines[number].rstrip() == PUBLISH_TOKEN]
    if environment or token:
        if len(environment) != 1 or len(token) != 1 or "      contents: read" not in body:
            problems.append("the farm job names its stage environment once, its token once and contents: read")
        elif any(re.match(r"^\s+[a-z-]+\s*:\s*write", line) and line != PUBLISH_TOKEN for line in body):
            problems.append("the farm job has no other write permission")
        elif any("secrets." in line for line in body):
            problems.append("the farm job uses no secret")
        else:
            allowed |= {environment[0], token[0]}
    text = chr(10).join(lines)
    if (text.count("pin_mirror.py mirror") != 1 or text.count("pin_mirror.py farm") != 1
            or re.search(r"\bgh\s+(workflow|release|pr|api)\b|\bgit\s+(push|tag)\b|" + re.escape(BUILD_WORKFLOW[:-4]), text)):
        problems.append("the pin renewal only runs pin_mirror.py and build/farm-build, opens an issue and starts no build")
    if problems:
        return set(), [f"1: {problem}" for problem in problems]
    return allowed, []


def weekly_problems(lines: list[str]) -> list[str]:
    """What is wrong with v2-weekly.yml: dispatch only, the 2.0 branch, starts only v2-build.yml with security=true."""
    found = []
    if triggers(lines) != ["workflow_dispatch"]:
        found.append("the weekly workflow is started by workflow_dispatch only (the schedule lives in the stub on main)")
    text = "\n".join(lines)
    for name in ("check", "release"):
        job = job_range(lines, name)
        if not any(lines[number].startswith("    if:") and REF in lines[number] for number in job):
            found.append(f"the weekly job {name} runs only for the {BRANCH} branch")
    for number, line in enumerate(lines, 1):
        if re.search(r"\bgh\s+workflow\s+run\b", line) and not re.search(r"\bgh workflow run " + re.escape(BUILD_WORKFLOW) + r"\b.*-f security=true", line):
            found.append(f"{number}: the weekly workflow only starts v2-build.yml with security=true")
        if re.search(r"\bgh\s+(release|pr|api)\b|\bgit\s+(push|tag)\b|--field|publish_system=false", line):
            found.append(f"{number}: the weekly workflow only starts the build and opens an issue")
    if "weekly.py compare" not in text or f"gh workflow run {BUILD_WORKFLOW}" not in text:
        found.append(f"the weekly workflow compares the package set and starts {BUILD_WORKFLOW}")
    return found


def nightly_problems(lines: list[str]) -> list[str]:
    """What is wrong with v2-nightly.yml: scheduled only, behind V2_NIGHTLY_ENABLED, compares the sources and starts only
    v2-build.yml with nightly, cloud_images and publish."""
    found = []
    if triggers(lines) != ["schedule"]:
        found.append("the nightly workflow is started by its schedule only")
    text = "\n".join(lines)
    check = [lines[number] for number in job_range(lines, "check")]
    if not any(line.startswith("    if:") and REF in line and "vars.V2_NIGHTLY_ENABLED == 'true'" in line for line in check):
        found.append(f"the nightly check runs only for the {BRANCH} branch and when V2_NIGHTLY_ENABLED is 'true'")
    if not any(lines[number].startswith("    if:") and REF in lines[number] and "needs.check.outputs.changed == 'true'" in lines[number]
               for number in job_range(lines, "release")):
        found.append(f"the nightly build starts only for the {BRANCH} branch and after a source change")
    wanted = re.compile(r"\bgh workflow run " + re.escape(BUILD_WORKFLOW) + r" .*-f nightly=true -f cloud_images=true -f publish=true\b")
    for number, line in enumerate(lines, 1):
        if re.search(r"\bgh\s+workflow\s+run\b", line) and not wanted.search(line):
            found.append(f"{number}: the nightly workflow only starts v2-build.yml with nightly, cloud_images and publish")
        if re.search(r"\bgh\s+(release|pr|api)\b|\bgit\s+(push|tag)\b|--field|publish_system=false|security=true", line):
            found.append(f"{number}: the nightly workflow only starts the build and opens an issue")
    if "nightly.py compare" not in text or not wanted.search(text):
        found.append(f"the nightly workflow compares the sources and starts {BUILD_WORKFLOW}")
    return found


def pin_renew_problems(lines: list[str]) -> list[str]:
    """What is wrong with v2-pin-renew.yml: scheduled only, behind V2_PIN_ENABLED, starts only v2-pin.yml (without inputs)
    and only when pin_mirror.py due says the pin is old enough."""
    found = []
    if triggers(lines) != ["schedule"]:
        found.append("the pin renewal is started by its schedule only")
    if not any(lines[number].startswith("    if:") and REF in lines[number] and "vars.V2_PIN_ENABLED == 'true'" in lines[number]
               for number in job_range(lines, "renew")):
        found.append(f"the pin renewal runs only for the {BRANCH} branch and when V2_PIN_ENABLED is 'true'")
    wanted = re.compile(r'\bgh workflow run ' + re.escape(PIN_WORKFLOW) + r' --repo "\$\{GITHUB_REPOSITORY\}" --ref ' + re.escape(BRANCH) + r'\s*$')
    starts = 0
    for number, line in enumerate(lines, 1):
        if re.search(r"\bgh\s+workflow\s+run\b", line):
            starts += 1
            if not wanted.search(line):
                found.append(f"{number}: the pin renewal only starts {PIN_WORKFLOW} on {BRANCH}, without inputs")
        if re.search(r"\bgh\s+(release|pr|api|issue)\b|\bgit\s+(push|tag)\b|--field|\s-f\s", line):
            found.append(f"{number}: the pin renewal only starts {PIN_WORKFLOW}")
    text = "\n".join(lines)
    if starts != 1 or "pin_mirror.py due" not in text or "if: steps.due.outputs.due == 'true'" not in text:
        found.append(f"the pin renewal asks pin_mirror.py due and starts {PIN_WORKFLOW} once, only when the pin is due")
    return found


def lint(text: str, dispatcher: bool = False, build: bool = False, publish: bool = False, promote: bool = False,
         weekly: bool = False, pin: bool = False, nightly: bool = False, pin_renew: bool = False) -> list[str]:
    lines = code_lines(text)
    allowed_lines, found = (signing_exception(lines) if build
                            else signing_exception(lines, FARM_SIGNING_JOB, FARM_SIGNING_ENVIRONMENT, FARM_SIGNING_SECRET,
                                                   FARM_SIGNING_CONDITION) if pin
                            else (set(), []))
    runner_lines, problems = runner_exception(lines) if build or pin else (set(), [])
    allowed_lines, found = allowed_lines | runner_lines, found + problems
    publishing, problems = (call_exception(lines) if build else publish_exception(lines) if publish
                            else promote_exception(lines) if promote
                            else pin_exception(lines) if pin else (set(), []))
    if build:
        problems += input_defaults(lines)
        for variant in ({"optional": True}, {"system": True}):
            opc, errors = call_exception(lines, **variant)
            publishing |= opc
            problems += errors
    allowed_lines, found = allowed_lines | publishing, found + problems
    for number, line in enumerate(lines, 1):
        if not promote and DEVEL_ONLY.search(line):
            found.append(f"{number}: only {PROMOTE_WORKFLOW} may move the devel channel")
        for pattern, why in FORBIDDEN if number - 1 not in allowed_lines else ():
            if re.search(pattern, line, re.IGNORECASE):
                found.append(f"{number}: {why}")
        action = re.match(r"^\s*(?:- )?uses\s*:\s*[\"']?([^\"'\s]+)", line)
        if action and not OWN.match(action[1]) and not re.search(r"@[0-9a-f]{40}$", action[1]):
            found.append(f"{number}: action is not pinned to a commit: {action[1]}")
        runner = re.match(r"^\s*runs-on\s*:\s*(.*)$", line)
        if runner and number - 1 not in runner_lines and not re.fullmatch(r"ubuntu-[0-9a-z.]+", runner[1].strip()):
            found.append(f"{number}: runs-on must name a GitHub-hosted ubuntu label")
    if not any(re.match(r"^permissions\s*:", line) for line in lines):
        found.append("1: set the workflow's permissions")
    allowed = WRITABLE | ({"actions"} if dispatcher or weekly or nightly or pin_renew else set()) | ({"issues"} if weekly or pin or nightly else set())
    for number, _, header, body in blocks(lines, "permissions"):
        if "write-all" in header or "read-all" in header:
            found.append(f"{number + 1}: name each permission")
        for offset, entry in enumerate([header, *body]):
            for scope in re.findall(r"([a-z-]+)\s*:\s*write\b", entry):
                if scope not in allowed and not (scope == "id-token" and number + offset in publishing):
                    found.append(f"{number + 1}: write permission {scope} is not allowed")
    for number, _, header, body in blocks(lines, "run"):
        for entry in [header, *body]:
            if UNTRUSTED.search(entry):
                found.append(f"{number + 1}: pass inputs and event values to scripts through env, not text substitution")
                break
    found.extend(image_uploads(lines))
    if weekly:
        found.extend(weekly_problems(lines))
    if nightly:
        found.extend(nightly_problems(lines))
    if pin_renew:
        found.extend(pin_renew_problems(lines))
    return found


def image_uploads(lines: list[str]) -> list[str]:
    """An installable image is an artifact only when a step asks for it with `upload_iso`: others can download it."""
    found = []
    starts = [number for number, line in enumerate(lines) if re.match(r"^\s*- ", line)]
    for position, start in enumerate(starts):
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        step = "\n".join(lines[start:end])
        if "actions/upload-artifact@" not in step and "actions/cache" not in step:
            continue
        paths = "\n".join(line for _, _, header, body in blocks(lines[start:end], "path") for line in [header, *body])
        if IMAGES.search(paths) and not re.search(r"^\s*(?:- )?if\s*:.*upload_iso", step, re.IGNORECASE | re.MULTILINE):
            found.append(f"{start + 1}: an image in an artifact or cache needs the upload_iso condition")
    return found


def input_block(lines: list[str], name: str) -> list[str] | None:
    """The body of the workflow input `name` (six spaces deep), or None."""
    for _, indent, _, body in blocks(lines, name):
        if indent == 6:
            return body
    return None


def line_problems(text: str, name: str = "") -> list[str]:
    """What is wrong with the way a workflow chooses its line (lines/<line>/line.json of this repository)."""
    lines = code_lines(text)
    known = sorted(found.name for found in LINES)
    default_line = release_line.load(release_line.DEFAULT, ROOT)
    found = []
    environment = re.search(r"^env:\n  FREESENSE_LINE: (.*)$", "\n".join(lines), re.MULTILINE)
    callable_ = bool({"workflow_dispatch", "workflow_call"} & set(triggers(lines)))
    allowed = ["${{ inputs.line }}"] if callable_ else [f"'{value}'" for value in known]
    if not environment or environment[1].strip() not in allowed:
        found.append(f"1: the top-level env sets FREESENSE_LINE to {' or '.join(allowed)}")
    if callable_:
        block = input_block(lines, "line")
        if block is None:
            found.append("1: the workflow has no `line` input")
        else:
            body = "\n".join(block)
            default = re.search(r"^\s+default:\s*'?([\w.]+)'?\s*$", body, re.MULTILINE)
            if not default or default[1] not in known:
                found.append(f"1: the default of the line input is a line of this repository ({', '.join(known)})")
            if re.search(r"^\s+type:\s*choice\s*$", body, re.MULTILINE):
                options = re.findall(r"'([^']+)'", next((row for row in block if row.strip().startswith("options:")), ""))
                if sorted(options) != known:
                    found.append(f"1: the options of the line input are the lines of this repository ({', '.join(known)})")
    for reference in ("freesense_ref", "ports_ref", "packages_ref"):
        block = input_block(lines, reference)
        default = re.search(r"^\s+default:\s*'?([\w.-]+)'?\s*$", "\n".join(block or []), re.MULTILINE)
        if block is not None and (not default or default[1] != default_line.source_branch):
            found.append(f"1: the default of {reference} is the source branch of line {default_line.name} ({default_line.source_branch})")
    for checkout in sorted(set(re.findall(r"\b(?:repos|ws)/([\w.-]+)/(?:scripts|build|lines)/", text))):
        if checkout != default_line.workspace.build_checkout:
            found.append(f"1: the build repository is checked out as {default_line.workspace.build_checkout}, not {checkout}")
    return found


def lines_problems() -> list[str]:
    """What is wrong with the line files as a set: the workflows are shared, so these values must agree."""
    found = []
    if release_line.DEFAULT not in release_line.names(ROOT):
        found.append(f"the default line {release_line.DEFAULT} has no lines/ folder")
    for entry in LINES:
        for label, value, wanted in (("branch", entry.data["branch"], BRANCH), ("workflows.prefix", entry.data["workflows"]["prefix"], PREFIX),
                                     ("signing.key_secret", entry.data["signing"]["key_secret"], KEY_SECRET),
                                     ("workspace.build_checkout", entry.workspace.build_checkout, FIRST["workspace"]["build_checkout"]),
                                     ("signing.environment", entry.data["signing"]["environment"], f"signing-{entry.name}"),
                                     ("publish.environment", entry.data["publish"]["environment"], f"publish-{entry.name}"),
                                     ("farm.stage_environment", entry.data["farm"]["stage_environment"], f"stage-{entry.name}")):
            if value != wanted:
                found.append(f"line {entry.name}: {label} is {value!r}, the shared workflows need {wanted!r}")
    return found


def workflows(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    return sorted(p for pattern in ("*.yml", "*.yaml") for p in path.rglob(pattern)
                  if p.parent.name == "workflows" and p.parent.parent.name == ".github")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dispatcher", action="append", default=[], type=Path)
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args()
    files = [file for path in args.paths for file in workflows(path)]
    if not files:
        print("no workflow found", file=sys.stderr)
        return 1
    dispatchers = {path.resolve() for path in args.dispatcher}
    failures = 0
    for problem in lines_problems():
        print(f"lines:{problem}")
        failures += 1
    for file in files:
        for problem in lint(file.read_text(encoding="utf-8"), file.resolve() in dispatchers, file.name == SIGNING_WORKFLOW,
                            file.name in PUBLISH_WORKFLOWS, file.name == PROMOTE_WORKFLOW, file.name == WEEKLY_WORKFLOW, file.name == PIN_WORKFLOW,
                            file.name == NIGHTLY_WORKFLOW, file.name == PIN_RENEW_WORKFLOW):
            print(f"{file.as_posix()}:{problem}")
            failures += 1
        # Workflows of a checkout without lines/ (a product repository that calls these) have no line of their own.
        for problem in line_problems(file.read_text(encoding="utf-8"), file.name) if (file.resolve().parents[2] / "lines").is_dir() else ():
            print(f"{file.as_posix()}:{problem}")
            failures += 1
    print(f"{len(files)} workflows, {failures} problem(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
