#!/usr/bin/env python3
"""The rules every FreeSense 2.0 workflow follows: build only, nothing published, GitHub-hosted runners.

The devel channel is moved only by v2-promote.yml (a manual dispatch with the owner's detached signature and soak evidence;
broker role v2-promote-writer); v2-weekly.yml (dispatch only; the schedule is a stub on main) may write `actions` and
`issues`, starts only v2-build.yml with security=true and publishes nothing itself;
every other workflow publishes to the test channel and may not name devel, --promote or --channel.
The image and Optional publishers are callable workflows. Each has one GitHub-hosted publish job using the
publish-2.0 environment and a short-lived OIDC identity. The build calls the image publisher after smoke tests
for publish=true, and the Optional and System repository publishers after signing and qualification for
publish_optional=true and publish_system=true. All require an explicit 2.0 branch dispatch. The image publisher excludes nightlies; the repository publishers
do not (packages are published by every run), and the inputs keep their defaults: publish_optional and publish_system true,
publish, upload_iso and cloud_images false.

usage: workflow_lint.py [--dispatcher FILE ...] PATH...

The one exception to "no secrets, no environment" is the `sign` job of v2-build.yml: environment signing-2.0 and the
secret of the 2.0 test repository key, on the 2.0 branch only.

The self-hosted runner also builds 1.x. Only the jobs base, packages, image and cloud of v2-build.yml may use it, and only
when the workflow can be started by workflow_dispatch alone, each job is limited to a dispatch of the 2.0 branch,
waits for its own hosted gate job (scripts/ci/runner.py gate), has a time limit and uses no sudo and no /tmp.

PATH is a workflow file or a directory that is searched for .github/workflows/*.yml. --dispatcher names a file that
may hold `actions: write` (the stub on main that only starts the 2.0 build). Text rules, no YAML library needed.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
from pathlib import Path
import re
import sys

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
SIGNING_WORKFLOW = "v2-build.yml"
SIGNING_JOB = "sign"
SIGNING_ENVIRONMENT = re.compile(r"^    environment: signing-2\.0\s*$")
SIGNING_SECRET = re.compile(r"^          [A-Z0-9_]+: \$\{\{ secrets\.FREESENSE_2_PKG_SIGNING_KEY_B64 \}\}\s*$")
SIGNING_CONDITION = "    if: github.ref == 'refs/heads/2.0' && github.event_name == 'workflow_dispatch'"
SIGNING_ACTIONS = ("actions/checkout@", "actions/download-artifact@", "actions/upload-artifact@")
# The only jobs that may use the self-hosted runner.
RUNNER_JOBS = ("base", "packages", "image", "cloud")
RUNNER_LABELS = "    runs-on: [self-hosted, build-runner]"
RUNNER_CONDITION = "    if: github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/2.0'"
RUNNER_ONLY_TRIGGER = ["workflow_dispatch"]
# An image by its name, or a whole folder of the build that holds images.
IMAGES = re.compile(r"\.(iso|img|raw|qcow2|vmdk|pkg)\b|work/out/(cloud|iso)(/\*+)?\s*$", re.IGNORECASE | re.MULTILINE)
# The publication exception.
PUBLISH_WORKFLOW = "v2-publish.yml"
OPTIONAL_PUBLISH_WORKFLOW = "v2-publish-optional.yml"
SYSTEM_PUBLISH_WORKFLOW = "v2-publish-system.yml"
PROMOTE_WORKFLOW = "v2-promote.yml"
WEEKLY_WORKFLOW = "v2-weekly.yml"
PIN_WORKFLOW = "v2-pin.yml"
PUBLISH_WORKFLOWS = (PUBLISH_WORKFLOW, OPTIONAL_PUBLISH_WORKFLOW, SYSTEM_PUBLISH_WORKFLOW)
# Only v2-promote.yml may move the devel channel: no other workflow names it, the promote mode or its broker role.
DEVEL_ONLY = re.compile(r"--promote\b|--channel\b|v2-promote-writer|channels/devel|v2-promote\.yml", re.IGNORECASE)
PUBLISH_JOB = "publish"
PUBLISH_ENVIRONMENT = "    environment: publish-2.0"
PUBLISH_TOKEN = "      id-token: write"
PUBLISH_ACTIONS = ("actions/checkout@", "actions/download-artifact@")
PUBLISH_CONDITION = "    if: github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/2.0'"
def passed(job: str) -> str:
    return f"(needs.{job}.result == 'success' || needs.{job}.result == 'skipped')"


# Packages first, then downloads: the image publisher runs after both package publishers.
CALL_CONDITION = (PUBLISH_CONDITION + " && inputs.publish && !inputs.nightly && !cancelled()"
                  + " && needs.check.result == 'success' && needs.image.result == 'success' && needs.cloud.result == 'success'"
                  + f" && {passed('publish-optional')} && {passed('publish-system')}")
# Nothing is uploaded unless every job of the run succeeded or was skipped.
EVERY_JOB = ("gate-base", "base", "gate-packages", "packages", "gate-image", "image", "gate-cloud", "cloud")
ALL_PASSED = (PUBLISH_CONDITION + " && !cancelled() && needs.check.result == 'success' && needs.sign.result == 'success' && "
              + " && ".join(passed(job) for job in EVERY_JOB))
OWN = re.compile(r"^(\./|FreeSense-org/freesense-os-base/\.github/workflows/[\w.-]+@2\.0$)")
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


def signing_exception(lines: list[str]) -> tuple[set[int], list[str]]:
    """The lines of the signing job that may name the environment and the secret, and what is wrong with that job."""
    job = job_range(lines, SIGNING_JOB)
    environment = [number for number in job if SIGNING_ENVIRONMENT.match(lines[number])]
    secret = [number for number in job if SIGNING_SECRET.match(lines[number])]
    if not environment and not secret:
        return set(), []
    problems = []
    if len(environment) != 1 or len(secret) != 1:
        problems.append("the signing job names its environment once and its secret once")
    if SIGNING_CONDITION not in [lines[number].rstrip() for number in job]:
        problems.append("the signing job runs only for a dispatch of the 2.0 branch")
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
        problems.append("publication runs only for an authorized 2.0 dispatch")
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
            wrong.append("it runs only for a dispatch of the 2.0 branch")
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


def pin_exception(lines: list[str]) -> tuple[set[int], list[str]]:
    """The lines of v2-pin.yml that may name the environment and the OIDC token (the job `mirror` only), and what is wrong with it.
    The workflow mirrors FreeBSD's base packages into our R2, opens an issue and pushes, tags and builds nothing."""
    job = job_range(lines, "mirror")
    body = [lines[number].rstrip() for number in job]
    environment = [number for number in job if lines[number].rstrip() == PUBLISH_ENVIRONMENT]
    token = [number for number in job if lines[number].rstrip() == PUBLISH_TOKEN]
    problems = []
    if triggers(lines) != ["workflow_dispatch"]:
        problems.append("the pin renewal is started by workflow_dispatch only (the schedule lives in the stub on main)")
    jobs = lines[next((n for n, line in enumerate(lines) if line.rstrip() == "jobs:"), len(lines)) + 1:]
    if [line.rstrip() for line in jobs if re.match(r"^  \S", line)] != ["  check:", "  mirror:", "  propose:", "  image_test:"]:
        problems.append("the pin renewal has the jobs check, mirror, propose and image_test")
    for name in ("check", "mirror", "propose", "image_test"):
        if not any(lines[number].startswith("    if:") and "github.ref == 'refs/heads/2.0'" in lines[number] for number in job_range(lines, name)):
            problems.append(f"the pin job {name} runs only for the 2.0 branch")
    for wanted in ("    runs-on: ubuntu-24.04", "      contents: read"):
        if wanted not in body:
            problems.append(f"the mirror job needs the line: {wanted.strip()}")
    if len(environment) != 1 or len(token) != 1:
        problems.append("the mirror job names its environment once and its token once")
    text = chr(10).join(lines)
    if text.count("pin_mirror.py mirror") != 1 or re.search(r"\bgh\s+(workflow|release|pr|api)\b|\bgit\s+(push|tag)\b|v2-build", text):
        problems.append("the pin renewal only runs pin_mirror.py, opens an issue and starts no build")
    for number in job:
        action = re.match(r"^\s*(?:- )?uses\s*:\s*(\S+)", lines[number])
        if action and not action[1].startswith("actions/checkout@"):
            problems.append(f"the mirror job uses only checkout, not {action[1]}")
        if re.match(r"^\s+[a-z-]+\s*:\s*write", lines[number]) and lines[number].rstrip() != PUBLISH_TOKEN:
            problems.append("the mirror job has no other write permission")
    if problems:
        return set(), [f"{job.start + 1}: {problem}" for problem in problems]
    return {environment[0], token[0]}, []


def weekly_problems(lines: list[str]) -> list[str]:
    """What is wrong with v2-weekly.yml: dispatch only, the 2.0 branch, starts only v2-build.yml with security=true."""
    found = []
    if triggers(lines) != ["workflow_dispatch"]:
        found.append("the weekly workflow is started by workflow_dispatch only (the schedule lives in the stub on main)")
    text = "\n".join(lines)
    for name in ("check", "release"):
        job = job_range(lines, name)
        if not any(lines[number].startswith("    if:") and "github.ref == 'refs/heads/2.0'" in lines[number] for number in job):
            found.append(f"the weekly job {name} runs only for the 2.0 branch")
    for number, line in enumerate(lines, 1):
        if re.search(r"\bgh\s+workflow\s+run\b", line) and not re.search(r"\bgh workflow run v2-build\.yml\b.*-f security=true", line):
            found.append(f"{number}: the weekly workflow only starts v2-build.yml with security=true")
        if re.search(r"\bgh\s+(release|pr|api)\b|\bgit\s+(push|tag)\b|--field|publish_system=false", line):
            found.append(f"{number}: the weekly workflow only starts the build and opens an issue")
    if "weekly.py compare" not in text or "gh workflow run v2-build.yml" not in text:
        found.append("the weekly workflow compares the package set and starts v2-build.yml")
    return found


def lint(text: str, dispatcher: bool = False, build: bool = False, publish: bool = False, promote: bool = False,
         weekly: bool = False, pin: bool = False) -> list[str]:
    lines = code_lines(text)
    allowed_lines, found = signing_exception(lines) if build else (set(), [])
    runner_lines, problems = runner_exception(lines) if build else (set(), [])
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
    allowed = WRITABLE | ({"actions"} if dispatcher or weekly else set()) | ({"issues"} if weekly or pin else set())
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
    for file in files:
        for problem in lint(file.read_text(encoding="utf-8"), file.resolve() in dispatchers, file.name == SIGNING_WORKFLOW,
                            file.name in PUBLISH_WORKFLOWS, file.name == PROMOTE_WORKFLOW, file.name == WEEKLY_WORKFLOW, file.name == PIN_WORKFLOW):
            print(f"{file.as_posix()}:{problem}")
            failures += 1
    print(f"{len(files)} workflows, {failures} problem(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
