#!/usr/bin/env python3
"""The 2.0 build on the shared self-hosted runner: 1.x always wins, and the host is left as it was found.

usage: runner.py gate                     fail when 1.x work needs the runner, or outside the start window
       runner.py watch -- COMMAND...      run COMMAND; stop it when a 1.x job asks for the runner, or at the deadline
       runner.py prepare --home DIR       remove leftovers, hold the disk quota, require free space
       runner.py clean --home DIR         stop every 2.0 virtual machine and remove its files
       runner.py keep --home DIR --id ID  keep the installer and manifests of this build (newest three)

Only 1.x work that needs the self-hosted runner counts; hosted workflows (pin, retention, mirrors, CI, checks) do
not. The gate refuses when a run has a job for the runner that is not finished, or belongs to a workflow that builds
there and has not yet reached its hosted end. The watcher stops only for a job that is waiting for or on the runner.
Both read the runs and their jobs with the read token (GH_TOKEN, GITHUB_REPOSITORY). IGNORE_WINDOW=true
drops the start window and the deadline, never the 1.x check. When the runs cannot be read, the answer is no.
Only processes and files under --home are ever touched.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "build"))
import line  # noqa: E402

LINE = line.active()
GIB = 1024 ** 3
# A job that carries one of these labels runs on, or waits for, the self-hosted runner.
RUNNER_LABELS = {"build-runner", "self-hosted"}
# The 1.x workflows that call runner-build.yml (freesense-os-base main, 2026-11-28), so a run may ask for the runner
# later. For each: the jobs that only appear once its builds there are over. pin.yml is not listed: its jobs are hosted
# unless a dispatch names a runner, and then the job labels show it.
BUILDS_ON_RUNNER = {
    "development-multiarch.yml": ("verify_pair", "publish_images"),
    "stable.yml": ("queue-development",),
    "release.yml": ("publish-download",),
}
OWN = re.compile(rf"^{re.escape(LINE.data['workflows']['prefix'])}[\w.-]+\.yml$")
BUSY = ("queued", "in_progress", "waiting", "pending", "requested")
WINDOW_START, WINDOW_END, DEADLINE_HOUR = 20, 2, 6  # UTC
POLL_SECONDS, STOP_SECONDS, API_FAILURES = 120, 120, 3
YIELDED, TIMED_OUT = 75, 124
QUOTA_GIB, FREE_GIB, DISK_GIB, KEEP = 80, 80, 40, 3


def in_window(now: datetime) -> bool:
    return now.hour >= WINDOW_START or now.hour < WINDOW_END


def deadline(now: datetime) -> datetime:
    """The next 06:00 UTC: 1.x has the day."""
    end = now.replace(hour=DEADLINE_HOUR, minute=0, second=0, microsecond=0)
    return end if end > now else end + timedelta(days=1)


def workflow_of(run: dict) -> str:
    return str(run.get("path", "")).split("@")[0].rsplit("/", 1)[-1]


def blocking(runs: list[dict], upcoming: bool = True) -> list[str]:
    """The 1.x runs that need the runner. Each run carries its `jobs`. With `upcoming`, also those that will."""
    found = []
    for run in runs:
        name = workflow_of(run)
        if run.get("status") not in BUSY or OWN.match(name):
            continue
        jobs = run.get("jobs", [])
        wanted = [job for job in jobs
                  if job.get("status") != "completed" and RUNNER_LABELS & set(job.get("labels") or ())]
        label = f"{name or run.get('name', '?')} #{run.get('run_number', '?')}"
        if wanted:
            found.append(f"{label}: {wanted[0].get('name', 'a job')} ({wanted[0]['status']})")
        elif upcoming and name in BUILDS_ON_RUNNER and not any(
                str(job.get("name", "")).startswith(BUILDS_ON_RUNNER[name]) for job in jobs):
            found.append(f"{label}: its builds on the runner have not finished or not started")
    return found


def api(path: str, repository: str | None = None) -> dict:
    url = f"{os.environ.get('GITHUB_API_URL', 'https://api.github.com')}/repos/{repository or os.environ['GITHUB_REPOSITORY']}/{path}"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}",
                                                   "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def read_runs(fetch=api) -> list[dict]:
    """The unfinished runs of other lines, each with its jobs."""
    runs = {}
    for status in BUSY:
        for run in fetch(f"actions/runs?status={status}&per_page=100")["workflow_runs"]:
            if not OWN.match(workflow_of(run)):
                runs[run["id"]] = run
    for identifier, run in runs.items():
        run["jobs"] = []
        for page in range(1, 11):
            answer = fetch(f"actions/runs/{identifier}/jobs?filter=latest&per_page=100&page={page}")
            run["jobs"] += answer["jobs"]
            if len(answer["jobs"]) < 100:
                break
    return list(runs.values())


def read_all_runs(fetch=api) -> list[dict]:
    """The unfinished runs of this repository's other workflows and of every repository that has priority for the runner
    (line.json runner.priority_repositories: the 1.x repository, which is not this one)."""
    runs = read_runs(fetch)
    for repository in LINE.data["runner"]["priority_repositories"]:
        if repository != os.environ.get("GITHUB_REPOSITORY"):
            runs += read_runs(lambda path, repository=repository: fetch(path, repository))
    return runs


def window_ignored() -> bool:
    return os.environ.get("IGNORE_WINDOW") == "true"


def gate(now: datetime, reader=read_all_runs) -> list[str]:
    """Why a 2.0 job may not start now; empty when it may."""
    reasons = []
    if not window_ignored() and not in_window(now):
        reasons.append(f"it is {now:%H:%M} UTC; 2.0 jobs start between {WINDOW_START}:00 and {WINDOW_END:02}:00 UTC")
    try:
        reasons += [f"1.x work: {run}" for run in blocking(reader())]
    except (KeyError, ValueError, OSError, urllib.error.URLError) as error:
        reasons.append(f"the workflow runs cannot be read ({type(error).__name__})")
    return reasons


def stop(process: subprocess.Popen, seconds: int = STOP_SECONDS) -> None:
    """The driver and its virtual machine are one process group."""
    for signum in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, signum)
        except (ProcessLookupError, PermissionError):
            break
        try:
            process.wait(timeout=seconds)
            break
        except subprocess.TimeoutExpired:
            continue
    process.wait()


def watch(command: list[str], reader=read_all_runs, poll: float = POLL_SECONDS, now=lambda: datetime.now(timezone.utc)) -> int:
    # The build gets no token.
    environment = {name: value for name, value in os.environ.items() if name not in ("GH_TOKEN", "GITHUB_TOKEN")}
    end = None if window_ignored() else deadline(now())
    process = subprocess.Popen(command, env=environment, start_new_session=True)

    def cancelled(signum, _):
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, cancelled)
    failures, next_look = 0, time.monotonic() + poll
    try:
        while (status := process.poll()) is None:
            time.sleep(min(poll, 5))
            if end and now() >= end:
                print(f"::error::Stopped at the {DEADLINE_HOUR:02}:00 UTC deadline", flush=True)
                stop(process)
                return TIMED_OUT
            if time.monotonic() < next_look:
                continue
            next_look = time.monotonic() + poll
            try:
                # A job that is merely planned does not need the runner yet; it will show here once it asks.
                busy = blocking(reader(), upcoming=False)
                failures = 0
            except (KeyError, ValueError, OSError, urllib.error.URLError) as error:
                failures += 1
                busy = [f"the runs cannot be read ({type(error).__name__})"] if failures >= API_FAILURES else []
            if busy:
                print(f"::error::Stopped for 1.x: {'; '.join(busy)}. Finished stages stay on the runner.", flush=True)
                stop(process)
                return YIELDED
        return status
    except KeyboardInterrupt:
        stop(process, 3)
        return 130
    finally:
        signal.signal(signal.SIGTERM, previous)


def allocated(path: Path) -> int:
    """Bytes really used (sparse images count what was written)."""
    if not path.exists():
        return 0
    total = 0
    for item in [path, *path.rglob("*")] if path.is_dir() else [path]:
        try:
            status = item.lstat()
        except OSError:
            continue
        total += status.st_blocks * 512 if hasattr(status, "st_blocks") else status.st_size
    return total


def virtual_machines(home: Path, proc: Path = Path("/proc")) -> list[int]:
    """QEMU processes whose command line names a file under `home`. 1.x machines never do."""
    found = []
    for entry in proc.glob("[0-9]*"):
        try:
            arguments = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if b"qemu-system" in arguments[0] and any(str(home).encode() + b"/" in argument for argument in arguments[1:]):
            found.append(int(entry.name))
    return found


def clean(home: Path) -> None:
    for signum in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        running = virtual_machines(home)
        if not running:
            break
        for process in running:
            print(f"stopping 2.0 virtual machine {process}", flush=True)
            try:
                os.kill(process, signum)
            except ProcessLookupError:
                pass
        time.sleep(10)
    # The driver's VM files, except the log of the last run; smoke test disks.
    for item in (home / "work/vm").glob("*"):
        if item.name != "live.log":
            shutil.rmtree(item) if item.is_dir() else item.unlink()
    for item in (home / "work/out/logs").glob("freesense-smoke.*"):
        shutil.rmtree(item, ignore_errors=True)
    shutil.rmtree(home / "tmp", ignore_errors=True)


def hold_quota(home: Path, quota: int = QUOTA_GIB * GIB, disk_limit: int = DISK_GIB * GIB, size=allocated) -> list[str]:
    """Drop what is cheapest to make again until the kept data fits. Returns what was removed."""
    removed = []

    def drop(path: Path) -> None:
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
        else:
            return
        removed.append(path.relative_to(home).as_posix())

    for old in sorted((home / "results").glob("*"), key=lambda p: p.stat().st_mtime, reverse=True)[KEEP:]:
        drop(old)
    if size(home / "disk") > disk_limit:
        drop(home / "disk/work.qcow2")
    # Oldest first: unpacked and old builder images, the farm's kept packages, source and distfile caches, the kept work
    # disk, then results.
    images = sorted((home / "work/cache/images").glob("*.qcow2"))
    candidates = [*images, home / "farm-keep", home / "work/cache/freebsd-src.git", home / "work/cache/freebsd-ports.git",
                  home / "work/cache/distfiles", home / "disk/work.qcow2", home / "work/cache",
                  *sorted((home / "results").glob("*"), key=lambda p: p.stat().st_mtime)[:-1]]
    for candidate in candidates:
        if size(home) <= quota:
            break
        drop(candidate)
    return removed


def prepare(home: Path) -> None:
    for name in ("work", "disk", "results"):
        (home / name).mkdir(parents=True, exist_ok=True)
    clean(home)
    (home / "tmp").mkdir()
    for name in hold_quota(home):
        print(f"removed for the disk quota: {name}")
    free = shutil.disk_usage(home).free // GIB
    print(f"kept 2.0 data: {allocated(home) // GIB} GiB; free: {free} GiB")
    if free < FREE_GIB:
        raise ValueError(f"{free} GiB are free under {home}; a 2.0 job starts with at least {FREE_GIB} GiB")


def keep(home: Path, build_id: str) -> None:
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]*", build_id):
        raise ValueError("invalid build ID")
    target = home / "results" / build_id
    target.mkdir(parents=True, exist_ok=True)
    for source in (home / "work/out/iso").glob("*"):
        if source.is_file():
            shutil.copy2(source, target / source.name)
    print(f"kept on the runner: {target}")
    for name in hold_quota(home):
        print(f"removed for the disk quota: {name}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("gate", "watch", "prepare", "clean", "keep"))
    parser.add_argument("--home", type=Path)
    parser.add_argument("--id")
    parser.add_argument("command", nargs="*")
    args = parser.parse_args()
    if args.action == "gate":
        reasons = gate(datetime.now(timezone.utc))
        for reason in reasons:
            print(f"::error::2.0 does not start: {reason}")
        if not reasons:
            print("The runner is free of 1.x work.")
        return 1 if reasons else 0
    if args.action == "watch":
        if not args.command:
            parser.error("watch needs a command after --")
        return watch(args.command)
    if not args.home or not args.home.is_absolute() or args.home.name != "freesense2":
        parser.error("--home is the absolute path of the freesense2 folder")
    if args.action == "keep":
        keep(args.home, args.id or "")
    else:
        {"prepare": prepare, "clean": clean}[args.action](args.home)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        sys.exit(f"FAIL: {error}")
