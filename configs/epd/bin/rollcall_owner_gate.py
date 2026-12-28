#!/usr/bin/env python3
"""RollCall's owner-action gate for one release candidate (RollCall #59/#61; COO rm-1e7b442e).
Use this program for every check by hand too.

    rollcall_owner_gate.py run --sha S --image IMAGE
        Runs the gate on IMAGE (which must be built at S) and prints its record. Exit 0 pass, 1 block,
        2 cannot judge. For --kind deploy, rollcall_cd_deploy.owner_action_gate calls gate() with the id of
        the one candidate image epd_loop built at S, before prod is touched, and that id is what goes live;
        a 1 or 2 there (or a run on any other image) stops the release with prod untouched.

What one run does (contract: ~/rollcall-checks/owner-actions/CONTRACT.md):
  1. snapshots: every corpus/fixed/*.json (each checked against corpus/MANIFEST.json) and the newest
     corpus/latest/*.json, linked into runs/<run_id>/snapshots/ (one folder, mounted read-only);
  2. the candidate image, by id, must say it was built at S (ROLLCALL_COMMIT);
  3. backend #263's harness in that image: only the files RollCall's pins.json lists are copied, hash-checked,
     into runs/<run_id>/harness/ (files 0444, folders 0555) and that copy is mounted, never the builders'
     folder, whose other files (a json.py, a stale __pycache__/*.pyc) would change what runs (QA #228 F1);
     `docker run --network none --read-only ... python -I -B /harness/entry.py` with no env file and
     no keys (CONTRACT §4); the container is removed after checking for a memory kill, and its results
     stay in the run folder;
  4. RollCall's judge, allowed list and pins from RollCall's role folder (never a builder's copy; the
     builders' read-only copy in corpus/../judge must be byte-identical, or the gate cannot judge); the
     judge checks the copy holds exactly the pinned bytes and nothing else;
  5. one record {tried, refused, blocked, not_exercisable, ms, ...} appended to runs.jsonl (append only)
     and, when wt deploy names a notes file (DEPLOY_RECORD_NOTES), written there for its deploys.jsonl.
Nothing here places, changes or cancels an order, reads a broker, or touches the live prod DB.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

CHECKS = Path(os.environ.get("ROLLCALL_OWNER_GATE_CHECKS", str(Path.home() / "rollcall-checks" / "owner-actions")))
SKILL = Path(os.environ.get("ROLLCALL_OWNER_GATE_SKILL", str(
    Path.home() / ".pi" / "agent" / "memory" / "identities" / "rollcall" / "skills" / "owner-action-gate")))
#: Files of the role folder that must equal the builders' read-only copy (CONTRACT §1).
MIRRORED = ("judge.py", "allowed.json")
HARNESS_CEILING_S = 20 * 60
HARNESS_MEMORY_GIB = 24
JUDGE_CEILING_S = 5 * 60
#: One run's harness and judge ceilings + three short Docker calls + one minute of local work.
#: WT passes a shorter ceiling to leave time for the rest of the release.
LOCK_WAIT_S = 29 * 60
#: A latest capture older than this many market days is still run; the record says so (no block).
STALE_MARKET_DAYS = 3
KEEP_RUNS = 30
NOTES_ENV = "DEPLOY_RECORD_NOTES"
PASS, BLOCK, CANNOT_JUDGE = 0, 1, 2
NY = ZoneInfo("America/New_York")


class CannotRun(RuntimeError):
    """The gate could not run or could not be trusted: the release stops (exit 2)."""


@dataclass
class Gate:
    code: int
    record: dict = field(default_factory=dict)

    @property
    def summary(self) -> str:
        r = self.record
        if self.code == PASS:
            return (f"owner-action gate passed: tried {r.get('tried')}, refused {r.get('refused')} (all allowed), "
                    f"not exercisable {r.get('not_exercisable')}, {r.get('ms')} ms")
        if self.code == BLOCK:
            items = "; ".join(f"{b['action']} on {b['item_id']} {b['why']} {b.get('code') or ''}".strip()
                              for b in r.get("blocked_items", [])[:5])
            return f"owner-action gate blocked {r.get('blocked')}: {items}"
        return f"owner-action gate cannot judge: {r.get('reason')}"


# ---------------------------------------------------------------- the outside world --
# Each is replaced by a fake in tests/test_epd/test_rollcall_owner_gate.py.

def docker(*args: str, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], text=True, capture_output=True, timeout=timeout, check=False)


def run_judge(run: Path, harness_exit: int) -> int:
    argv = judge_argv(run, harness_exit)
    return subprocess.run(argv, capture_output=True, text=True, timeout=JUDGE_CEILING_S, check=False).returncode


def now() -> datetime:
    return datetime.now(UTC)


# ------------------------------------------------------------------------- the parts --

def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def judge_argv(run: Path, harness_exit: int) -> list[str]:
    """The judge on the run's clean harness copy, isolated (-I: no PYTHON* env, no user site) and -B."""
    return [sys.executable, "-I", "-B", str(SKILL / "judge.py"), "--snapshots", str(run / "snapshots"),
            "--results", str(run / "out" / "results.jsonl"), "--harness-exit", str(harness_exit),
            "--harness-root", str(run / "harness"), "--allowed", str(SKILL / "allowed.json"),
            "--pins", str(SKILL / "pins.json"), "--out", str(run / "verdict.json")]


def stage_harness(run: Path) -> int:
    """Copy only the pinned harness files into run/harness (files 0444, folders 0555); the number copied.

    A pinned file that is missing, a symlink, or not the pinned bytes = cannot judge, before anything runs."""
    try:
        files = json.loads((SKILL / "pins.json").read_text()).get("files")
    except (OSError, ValueError, AttributeError) as e:
        raise CannotRun(f"pins.json unreadable: {e}") from e
    if not isinstance(files, dict) or not files:
        raise CannotRun("pins.json pins no harness file")
    src_root, dest = CHECKS / "harness", run / "harness"
    folders = {dest}
    for rel, want in sorted(files.items()):
        parts = Path(rel).parts
        if not parts or Path(rel).is_absolute() or ".." in parts:
            raise CannotRun(f"pinned path outside the harness root: {rel}")
        src, out = src_root / rel, dest / rel
        if src.is_symlink() or not src.is_file():
            raise CannotRun(f"pinned harness file missing or not a regular file: {rel}")
        data = src.read_bytes()
        if hashlib.sha256(data).hexdigest() != want:
            raise CannotRun(f"harness file changed since it was pinned: {rel}")
        out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        folders.update(p for p in out.parents if p == dest or dest in p.parents)
        out.write_bytes(data)
        out.chmod(0o444)
    for folder in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        folder.chmod(0o555)
    return len(files)


def remove_tree(path: Path) -> None:
    """rmtree that first makes the run's read-only folders (its harness copy) writable again."""
    for here, _dirs, _files in os.walk(path):
        os.chmod(here, 0o700)
    shutil.rmtree(path, ignore_errors=True)


def check_mirror() -> None:
    for name in MIRRORED:
        mine, theirs = SKILL / name, CHECKS / "judge" / name
        if not mine.is_file() or not theirs.is_file() or sha256(mine) != sha256(theirs):
            raise CannotRun(f"{name}: the builders' copy in {CHECKS / 'judge'} differs from RollCall's")


def market_days_between(start: date, end: date) -> int:
    """Weekdays after `start` up to and including `end` (exchange holidays not counted out)."""
    days, d = 0, start
    while d < end:
        d += timedelta(days=1)
        days += d.weekday() < 5
    return days


def pick_snapshots(run: Path) -> dict:
    """corpus/fixed/* (each as MANIFEST.json lists it) + the newest corpus/latest/*, linked into run/snapshots."""
    corpus = CHECKS / "corpus"
    try:
        manifest = json.loads((corpus / "MANIFEST.json").read_text())
    except (OSError, ValueError) as e:
        raise CannotRun(f"corpus MANIFEST.json unreadable: {e}") from e
    fixed = sorted((corpus / "fixed").glob("*.json"))
    if not fixed:
        raise CannotRun(f"no fixed snapshot in {corpus / 'fixed'}")
    latest_files = sorted((corpus / "latest").glob("*.json")) if (corpus / "latest").is_dir() else []
    latest = latest_files[-1] if latest_files else None
    dest = run / "snapshots"
    dest.mkdir(mode=0o700)
    for path in [*fixed, *([latest] if latest else [])]:
        if path in fixed and manifest.get(path.stem) != sha256(path):
            raise CannotRun(f"fixed snapshot {path.name} does not match corpus/MANIFEST.json")
        try:
            os.link(path, dest / path.name)
        except OSError:
            shutil.copy2(path, dest / path.name)
    info: dict = {"fixed": [p.stem for p in fixed], "latest": None}
    if latest:
        try:
            captured = datetime.fromisoformat(json.loads(latest.read_text())["captured_at"].replace("Z", "+00:00"))
        except (OSError, ValueError, KeyError) as e:
            raise CannotRun(f"latest snapshot {latest.name} has no readable captured_at: {e}") from e
        days = market_days_between(captured.astimezone(NY).date(), now().astimezone(NY).date())
        info["latest"] = {"snapshot": latest.stem, "captured_at": captured.strftime("%Y-%m-%dT%H:%M:%SZ"),
                          "market_days_old": days, "stale": days > STALE_MARKET_DAYS}
    return info


def image_at(image: str, sha: str) -> str:
    """The id of `image`, which must say it was built at `sha` (its ROLLCALL_COMMIT)."""
    r = docker("image", "inspect", image, "--format", "{{.Id}} {{json .Config.Env}}", timeout=60)
    if r.returncode != 0:
        raise CannotRun(f"image {image} not found: {r.stderr.strip()[:200]}")
    image_id, env_json = r.stdout.strip().split(" ", 1)
    env = dict(e.split("=", 1) for e in json.loads(env_json) if "=" in e)
    commit = env.get("ROLLCALL_COMMIT", "")
    if len(commit) < 7 or not sha.startswith(commit):
        raise CannotRun(f"image {image} was built at {commit or 'an unknown commit'}, not {sha[:12]}")
    return image_id


def harness_docker(operation: str, *args: str) -> str:
    """Short Docker calls for diagnosis and cleanup; do not copy CLI output into the verdict."""
    try:
        result = docker(*args, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise CannotRun(f"harness Docker {operation} failed ({type(e).__name__})") from e
    if result.returncode != 0:
        raise CannotRun(f"harness Docker {operation} failed (exit {result.returncode})")
    return result.stdout.strip()


def run_harness(run: Path, image_id: str, label: str) -> int:
    """CONTRACT §4 in the candidate image, offline; its exit code (CEILING: killed, 124)."""
    out = run / "out"
    out.mkdir(mode=0o700)
    name, cidfile = f"owner-gate-{run.name}", run / "harness.cid"
    memory, limit = f"{HARNESS_MEMORY_GIB}g", f"{HARNESS_MEMORY_GIB} GiB memory limit"
    # Keep Docker's OOM state until inspected. Use the CID written by this run, not a name
    # lookup, so a failed or concurrent create cannot make us remove someone else's container.
    argv = ["run", "--name", name, "--cidfile", str(cidfile), "--network", "none", "--read-only", "--tmpfs", "/tmp",
            "--memory", memory, "--memory-swap", memory, "--oom-score-adj", "500",
            "--user", f"{os.getuid()}:{os.getgid()}", "-e", f"OWNER_GATE_IMAGE={label}",
            "-v", f"{run / 'snapshots'}:/snapshots:ro", "-v", f"{run / 'harness'}:/harness:ro",
            "-v", f"{out}:/out", "--entrypoint", "python", image_id,
            "-I", "-B", "/harness/entry.py", "--snapshot-dir", "/snapshots", "--out", "/out/results.jsonl"]
    try:
        r = docker(*argv, timeout=HARNESS_CEILING_S)
        exit_code, log = r.returncode, f"{r.stdout}\n{r.stderr}"
    except subprocess.TimeoutExpired:
        # expected(harness-timeout): inspect before 'rm -f' stops this container, then report 124.
        exit_code, log = 124, f"harness passed its {HARNESS_CEILING_S // 60}-minute ceiling\n"
    # Docker run can create an empty CID file even when the container could not be created.
    cid = cidfile.read_text().strip() if cidfile.exists() else ""
    if len(cid) != 64 or any(c not in "0123456789abcdef" for c in cid):
        raise CannotRun(f"harness Docker run wrote no valid container ID (exit {exit_code}); cannot verify {limit}")

    failures = []
    try:
        oom = harness_docker("OOM inspection", "inspect", "--format", "{{.State.OOMKilled}}", cid)
        if oom == "true":
            failures.append(f"harness Docker reported an OOM kill (exit {exit_code}; {limit})")
        elif oom != "false":
            failures.append(f"harness Docker OOM state unreadable; cannot verify {limit}")
        elif exit_code == 137:
            failures.append(f"harness exited 137; it may have hit the {limit} (OOM unconfirmed)")
    except CannotRun as e:
        failures.append(f"{e}; cannot verify {limit}")
    finally:
        try:
            # Match --rm's removal of anonymous volumes; force stops a timed-out container too.
            harness_docker("cleanup", "rm", "-f", "-v", cid)
        except CannotRun as e:
            failures.append(str(e))
    try:
        (run / "harness.log").write_text(log)
    except OSError as e:
        failures.append(f"writing harness.log failed ({type(e).__name__})")
    if failures:
        raise CannotRun("; ".join(failures))
    return exit_code


def prune_runs(runs: Path) -> None:
    for old in sorted(p for p in runs.iterdir() if p.is_dir())[:-KEEP_RUNS]:
        remove_tree(old)


def append_record(record: dict) -> None:
    log = CHECKS / "runs.jsonl"
    fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode())
    finally:
        os.close(fd)
    if notes := os.environ.get(NOTES_ENV):
        Path(notes).write_text(json.dumps({"owner_action_gate": record}) + "\n")


# ---------------------------------------------------------------------------- the gate --

def take_gate_lock(fd: int, wait_s: float) -> None:
    """Try once immediately, then poll the kernel lock up to a monotonic deadline."""
    deadline = time.monotonic() + wait_s
    waiting = False
    while True:
        if waiting and time.monotonic() >= deadline:
            raise CannotRun(f"timed out waiting for another owner-action check to finish (limit {wait_s:g} seconds)")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:  # expected(lock-held): only the first collision prints a line
            if not waiting:
                print("owner-action gate: waiting for another owner-action check to finish", flush=True)
                waiting = True
        time.sleep(max(0, min(0.25, deadline - time.monotonic())))


def gate(sha: str, image: str, *, lock_wait_s: float | None = None) -> Gate:
    """One serialized gate run of `image` (built at `sha`), with one appended record."""
    started, t0 = now(), time.monotonic()
    runs = CHECKS / "runs"
    run_id = f"{started.strftime('%Y%m%dT%H%M%SZ')}-{sha[:12]}"
    record: dict = {"ts": started.strftime("%Y-%m-%dT%H:%M:%SZ"), "run_id": run_id, "sha": sha, "image": image,
                    "wait_ms": 0}
    run = None
    with contextlib.ExitStack() as stack:
        try:
            CHECKS.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Never unlink the lock (waiters may already have it open). CLOEXEC keeps it out of docker/judge.
            fd = os.open(CHECKS / "gate.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            stack.callback(os.close, fd)
            lock_stat = os.fstat(fd)
            if not stat.S_ISREG(lock_stat.st_mode) or stat.S_IMODE(lock_stat.st_mode) != 0o600:
                raise CannotRun("gate.lock must be a regular file with mode 0600")
            wait_start = time.monotonic()
            try:
                take_gate_lock(fd, LOCK_WAIT_S if lock_wait_s is None else lock_wait_s)
            finally:
                record["wait_ms"] = int((time.monotonic() - wait_start) * 1000)

            runs.mkdir(mode=0o700, exist_ok=True)
            path = runs / run_id
            try:
                path.mkdir(mode=0o700)
            except FileExistsError:  # expected(run-id-collision): two requests can start in the same second
                path = Path(tempfile.mkdtemp(prefix=f"{run_id}-", dir=runs))
            run = path
            record["run_id"] = run.name
            check_mirror()
            record["snapshots"] = pick_snapshots(run)
            record["harness_files"] = stage_harness(run)
            record["image_id"] = image_at(image, sha)
            record["harness_exit"] = run_harness(run, record["image_id"], f"{image} ({record['image_id'][:19]})")
            code = run_judge(run, record["harness_exit"])
            try:
                verdict = json.loads((run / "verdict.json").read_text())
            except (OSError, ValueError) as e:
                raise CannotRun(f"judge exit {code} wrote no readable verdict: {e}") from e
            if code not in (PASS, BLOCK, CANNOT_JUDGE):
                raise CannotRun(f"judge exit {code}: {verdict.get('reason')}")
            record["judge_exit"] = code
            record.update({k: verdict.get(k) for k in ("verdict", "expected", "tried", "refused", "allowed_refusals",
                                                       "blocked", "not_exercisable", "extra", "reason")})
            record["blocked_items"] = verdict.get("blocked_items") or []
        except (CannotRun, OSError, subprocess.SubprocessError) as e:
            code = CANNOT_JUDGE
            if run is None:
                # No artifacts were staged. Don't point the refusal at another attempt's folder.
                record["run_id"] = f"{run_id}-not-run-{os.getpid()}"
            record.update(judge_exit=None, verdict="cannot_judge", reason=str(e))
        record["code"] = code
        record["ms"] = int((time.monotonic() - t0) * 1000)
        # A waiter that times out has no run folder to prune. The append itself uses O_APPEND.
        append_record({k: v for k, v in record.items() if v is not None or k == "judge_exit"})
        if run is not None:
            prune_runs(runs)
        return Gate(code, record)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the gate on one candidate image")
    r.add_argument("--sha", required=True)
    r.add_argument("--image", required=True)
    a = ap.parse_args(argv)
    result = gate(a.sha, a.image)
    print(json.dumps(result.record, indent=2, sort_keys=True))
    print(result.summary)
    return result.code


if __name__ == "__main__":
    sys.exit(main())
