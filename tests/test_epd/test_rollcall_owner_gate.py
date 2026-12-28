"""RollCall's owner-action gate for one release candidate (configs/epd/bin/rollcall_owner_gate.py).

docker and the judge are fakes here; the folders are temporary copies of the layout the gate reads
(corpus, harness, the role folder and the builders' mirror). Synthetic data only.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import select
import socket
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[2] / "configs" / "epd" / "bin"
SHA = "c" * 40
IMAGE = "rollcall:rollcall-staging"
CID = "a" * 64


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


PINNED = ("entry.py", "owner_gate/__init__.py", "owner_gate/pairs.py")
#: The builders' harness folder: the pinned files plus what QA #228 F1 slipped past the pins.
HARNESS = {
    "entry.py": "print('entry')\n",
    "owner_gate/__init__.py": "",
    "owner_gate/pairs.py": "PAIRS = ()\n",
    "json.py": "# shadows the stdlib json: turns refused rows into ok\n",
    "owner_gate/__pycache__/pairs.cpython-312.pyc": "stale bytecode\n",
    "sitecustomize.py": "# runs at start-up\n",
    "DESIGN.md": "# design\n",
    "tests/test_pairs.py": "def test(): pass\n",
}


def snapshot(folder: Path, sid: str, captured_at: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sid}.json"
    path.write_text(json.dumps({"schema": "rollcall-owner-actions-snapshot/1", "snapshot_id": sid,
                                "captured_at": captured_at}))
    return path


@pytest.fixture
def og(tmp_path, monkeypatch):
    checks, skill = tmp_path / "checks", tmp_path / "skill"
    monkeypatch.setenv("ROLLCALL_OWNER_GATE_CHECKS", str(checks))
    monkeypatch.setenv("ROLLCALL_OWNER_GATE_SKILL", str(skill))
    monkeypatch.delenv("DEPLOY_RECORD_NOTES", raising=False)
    monkeypatch.syspath_prepend(str(BIN))
    sys.modules.pop("rollcall_owner_gate", None)
    og = importlib.import_module("rollcall_owner_gate")
    fixed = snapshot(checks / "corpus" / "fixed", "2026-01-02T150000Z", "2026-01-02T15:00:00Z")
    (checks / "corpus" / "MANIFEST.json").write_text(json.dumps({fixed.stem: digest(fixed)}))
    harness = checks / "harness"
    for rel, text in HARNESS.items():
        (harness / rel).parent.mkdir(parents=True, exist_ok=True)
        (harness / rel).write_text(text)
    for folder in (skill, checks / "judge"):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "judge.py").write_text("# judge\n")
        (folder / "allowed.json").write_text('{"codes": []}\n')
    (skill / "pins.json").write_text(json.dumps({"files": {rel: digest(harness / rel) for rel in PINNED}}))
    monkeypatch.setattr(og, "now", lambda: datetime(2026, 1, 7, 18, 0, tzinfo=UTC))  # a Wednesday
    og.calls, og.built_at, og.judge_code, og.harness_code = [], SHA[:8], og.PASS, 0
    og.oom_state, og.inspect_code, og.cleanup_code = "false", 0, 0
    og.write_cid = True
    verdicts = {og.PASS: {"verdict": "pass", "expected": 3, "tried": 3, "refused": 1, "allowed_refusals": 1,
                          "blocked": 0, "not_exercisable": 0, "extra": 0, "blocked_items": []},
                og.BLOCK: {"verdict": "block", "expected": 3, "tried": 3, "refused": 1, "allowed_refusals": 0,
                           "blocked": 1, "not_exercisable": 0, "extra": 0, "blocked_items": [
                               {"snapshot_id": fixed.stem, "item_id": "rc-x", "action": "follow_mid",
                                "broker": "alpaca-live", "why": "refused_not_allowed", "code": "rule_floor_unknown"}]},
                og.CANNOT_JUDGE: {"verdict": "cannot_judge", "reason": "pins.json pins no harness file"}}

    def docker(*args, timeout):
        og.calls.append(args)
        if args[:2] == ("image", "inspect"):
            env = ["PATH=/usr/bin", f"ROLLCALL_COMMIT={og.built_at}"]
            return subprocess.CompletedProcess(args, 0, f"sha256:{'d' * 64} {json.dumps(env)}\n", "")
        if args[0] == "run":
            if og.write_cid:
                Path(args[args.index("--cidfile") + 1]).write_text(CID)
            if og.harness_code == "timeout":
                raise subprocess.TimeoutExpired(args, timeout)
            out = Path(next(a for a in args if a.endswith(":/out")).rsplit(":", 1)[0])
            (out / "results.jsonl").write_text('{"type": "run"}\n')
            return subprocess.CompletedProcess(args, og.harness_code, "ran\n", "")
        if args == ("inspect", "--format", "{{.State.OOMKilled}}", CID):
            return subprocess.CompletedProcess(args, og.inspect_code, f"{og.oom_state}\n", "")
        if args == ("rm", "-f", "-v", CID):
            return subprocess.CompletedProcess(args, og.cleanup_code, "", "")
        pytest.fail("unexpected Docker call")

    def run_judge(run, harness_exit):
        og.judged = (run, harness_exit)
        (run / "verdict.json").write_text(json.dumps(verdicts[og.judge_code]))
        return og.judge_code

    monkeypatch.setattr(og, "docker", docker)
    monkeypatch.setattr(og, "run_judge", run_judge)
    og.checks, og.skill, og.fixed = checks, skill, fixed
    return og


def records(og) -> list[dict]:
    return [json.loads(line) for line in (og.checks / "runs.jsonl").read_text().splitlines()]


def harness_argv(og) -> tuple[str, ...]:
    return next(c for c in og.calls if c[0] == "run")


def test_a_pass_runs_the_harness_offline_on_the_image_by_id_and_records_the_numbers(og):
    result = og.gate(SHA, IMAGE)
    assert result.code == og.PASS and "passed: tried 3, refused 1" in result.summary
    argv = harness_argv(og)
    assert argv[argv.index("--network") + 1] == "none" and "--read-only" in argv
    assert argv[argv.index("--tmpfs") + 1] == "/tmp"
    assert argv[argv.index("--memory") + 1] == "24g"
    assert argv[argv.index("--memory-swap") + 1] == "24g"
    assert argv[argv.index("--oom-score-adj") + 1] == "500"
    assert "--rm" not in argv  # inspect OOM state before removing the container
    assert og.calls[-2:] == [("inspect", "--format", "{{.State.OOMKilled}}", CID), ("rm", "-f", "-v", CID)]
    run = og.checks / "runs" / records(og)[0]["run_id"]
    assert f"{run / 'harness'}:/harness:ro" in argv and any(a.endswith("/snapshots:/snapshots:ro") for a in argv)
    assert not any(str(og.checks / "harness") + ":" in a for a in argv)  # never the builders' folder
    assert argv[argv.index("--entrypoint") + 1:argv.index("--entrypoint") + 6] == (
        "python", f"sha256:{'d' * 64}", "-I", "-B", "/harness/entry.py")
    assert f"sha256:{'d' * 64}" in argv and IMAGE not in argv  # by id, so a re-tag mid-run changes nothing
    assert not any(a.startswith("--env-file") for a in argv)
    [rec] = records(og)
    assert rec["sha"] == SHA and rec["verdict"] == "pass" and rec["code"] == 0
    assert (rec["tried"], rec["refused"], rec["blocked"], rec["not_exercisable"]) == (3, 1, 0, 0)
    assert isinstance(rec["ms"], int) and rec["snapshots"] == {"fixed": [og.fixed.stem], "latest": None}
    run = og.checks / "runs" / rec["run_id"]
    assert (run / "snapshots" / og.fixed.name).read_text() == og.fixed.read_text()
    assert og.judged == (run, 0)


def test_a_block_is_exit_1_and_names_the_blocked_pair(og):
    og.judge_code = og.BLOCK
    result = og.gate(SHA, IMAGE)
    assert result.code == og.BLOCK
    assert result.summary == "owner-action gate blocked 1: follow_mid on rc-x refused_not_allowed rule_floor_unknown"
    assert records(og)[0]["blocked_items"][0]["code"] == "rule_floor_unknown"


def test_judge_cannot_judge_is_exit_2_with_its_reason(og):
    og.judge_code = og.CANNOT_JUDGE
    result = og.gate(SHA, IMAGE)
    assert result.code == og.CANNOT_JUDGE and result.summary.endswith("cannot judge: pins.json pins no harness file")


def test_an_image_built_at_another_commit_cannot_be_judged_and_runs_nothing(og):
    og.built_at = "e" * 40
    result = og.gate(SHA, IMAGE)
    assert result.code == og.CANNOT_JUDGE and "not cccccccccccc" in result.record["reason"]
    assert not [c for c in og.calls if c[0] == "run"] and records(og)[0]["verdict"] == "cannot_judge"


def test_a_builders_copy_that_differs_from_rollcalls_cannot_be_judged(og):
    (og.checks / "judge" / "allowed.json").write_text('{"codes": [{"code": "anything"}]}\n')
    result = og.gate(SHA, IMAGE)
    assert result.code == og.CANNOT_JUDGE and "allowed.json" in result.record["reason"]
    assert og.calls == []


def test_a_fixed_snapshot_that_does_not_match_the_manifest_cannot_be_judged(og):
    og.fixed.write_text(og.fixed.read_text() + " ")
    result = og.gate(SHA, IMAGE)
    assert result.code == og.CANNOT_JUDGE and "MANIFEST" in result.record["reason"]


def test_the_newest_latest_capture_is_added_and_its_age_recorded(og):
    latest = og.checks / "corpus" / "latest"
    snapshot(latest, "latest-2026-01-05T160000Z", "2026-01-05T16:00:00Z")
    snapshot(latest, "latest-2026-01-06T160000Z", "2026-01-06T16:00:00Z")
    og.gate(SHA, IMAGE)
    rec = records(og)[0]
    assert rec["snapshots"]["latest"] == {"snapshot": "latest-2026-01-06T160000Z",
                                          "captured_at": "2026-01-06T16:00:00Z", "market_days_old": 1, "stale": False}
    assert sorted(p.name for p in (og.checks / "runs" / rec["run_id"] / "snapshots").iterdir()) == [
        f"{og.fixed.stem}.json", "latest-2026-01-06T160000Z.json"]


def test_a_latest_capture_older_than_3_market_days_still_runs_and_is_marked_stale(og):
    snapshot(og.checks / "corpus" / "latest", "latest-2025-12-31T160000Z", "2025-12-31T16:00:00Z")
    result = og.gate(SHA, IMAGE)
    assert result.code == og.PASS
    assert records(og)[0]["snapshots"]["latest"]["market_days_old"] == 5
    assert records(og)[0]["snapshots"]["latest"]["stale"] is True


def test_market_days_count_weekdays_only():
    sys.path.insert(0, str(BIN))
    og = importlib.import_module("rollcall_owner_gate")
    assert og.market_days_between(date(2026, 1, 2), date(2026, 1, 5)) == 1  # Fri -> Mon
    assert og.market_days_between(date(2026, 1, 5), date(2026, 1, 5)) == 0


def test_a_harness_past_its_ceiling_is_killed_and_the_judge_is_told(og):
    og.harness_code = "timeout"
    og.gate(SHA, IMAGE)
    assert og.calls[-1] == ("rm", "-f", "-v", CID) and og.judged[1] == 124


@pytest.mark.parametrize("exit_code,oom_state,inspect_code,reason", [
    (137, "true", 0, "reported an OOM kill"),
    (0, "true", 0, "reported an OOM kill"),  # a killed worker need not be the main process
    (137, "false", 0, "OOM unconfirmed"),
    (0, "", 0, "OOM state unreadable"),
    (0, "", 1, "OOM inspection failed (exit 1)"),
])
def test_a_memory_kill_or_unknown_oom_state_cannot_pass(og, exit_code, oom_state, inspect_code, reason):
    og.harness_code, og.oom_state, og.inspect_code = exit_code, oom_state, inspect_code
    result = og.gate(SHA, IMAGE)
    assert result.code == og.CANNOT_JUDGE
    assert reason in result.summary and "24 GiB memory limit" in result.summary
    assert not hasattr(og, "judged")  # the passing fake judge never sees the result file
    [rec] = records(og)
    assert rec["verdict"] == "cannot_judge" and rec["judge_exit"] is None
    assert rec["reason"] == result.record["reason"]
    assert og.calls[-1] == ("rm", "-f", "-v", CID)


@pytest.mark.parametrize("oom_state", ["false", "true"])
def test_cleanup_failure_cannot_pass_or_hide_a_memory_kill(og, oom_state):
    og.oom_state, og.cleanup_code = oom_state, 1
    result = og.gate(SHA, IMAGE)
    assert result.code == og.CANNOT_JUDGE and "cleanup failed (exit 1)" in result.summary
    assert ("24 GiB memory limit" in result.summary) == (oom_state == "true")
    assert not hasattr(og, "judged")


def test_no_container_id_never_removes_a_container_by_name(og):
    og.write_cid, og.harness_code = False, 125
    result = og.gate(SHA, IMAGE)
    assert result.code == og.CANNOT_JUDGE and "no valid container ID (exit 125)" in result.summary
    assert og.calls[-1][0] == "run" and not hasattr(og, "judged")


def test_every_run_appends_one_record_and_never_rewrites_an_earlier_one(og, monkeypatch):
    og.gate(SHA, IMAGE)
    first = (og.checks / "runs.jsonl").read_text()
    monkeypatch.setattr(og, "now", lambda: datetime(2026, 1, 7, 18, 5, tzinfo=UTC))
    og.judge_code = og.BLOCK
    og.gate(SHA, IMAGE)
    text = (og.checks / "runs.jsonl").read_text()
    assert text.startswith(first) and [r["code"] for r in records(og)] == [0, 1]


def test_the_record_goes_to_wt_deploys_notes_file_when_it_names_one(og, monkeypatch, tmp_path):
    notes = tmp_path / "notes.json"
    monkeypatch.setenv("DEPLOY_RECORD_NOTES", str(notes))
    og.gate(SHA, IMAGE)
    assert json.loads(notes.read_text())["owner_action_gate"]["tried"] == 3


# QA #228 F1: an unpinned json.py or stale .pyc in the builders' harness folder turned a block into a pass.

def test_the_harness_mounted_is_a_read_only_copy_of_only_the_pinned_files(og):
    og.gate(SHA, IMAGE)
    copy = og.checks / "runs" / records(og)[0]["run_id"] / "harness"
    files = sorted(p.relative_to(copy).as_posix() for p in copy.rglob("*") if not p.is_dir())
    assert files == sorted(PINNED)
    assert sorted(p.relative_to(copy).as_posix() for p in copy.rglob("*") if p.is_dir()) == ["owner_gate"]
    for rel in PINNED:
        assert (copy / rel).read_bytes() == (og.checks / "harness" / rel).read_bytes()
        assert (copy / rel).stat().st_mode & 0o777 == 0o444
    assert copy.stat().st_mode & 0o777 == 0o555 and (copy / "owner_gate").stat().st_mode & 0o777 == 0o555


def test_the_judge_checks_the_clean_copy_in_isolated_mode(og):
    run = og.checks / "runs" / "r1"
    argv = og.judge_argv(run, 0)
    assert argv[1:4] == ["-I", "-B", str(og.skill / "judge.py")]
    assert argv[argv.index("--harness-root") + 1] == str(run / "harness")
    assert argv[argv.index("--pins") + 1] == str(og.skill / "pins.json")


def test_a_pinned_file_that_changed_cannot_be_judged_and_runs_nothing(og):
    (og.checks / "harness" / "owner_gate" / "pairs.py").write_text("PAIRS = ('skip follow_mid',)\n")
    result = og.gate(SHA, IMAGE)
    assert result.code == og.CANNOT_JUDGE and "owner_gate/pairs.py" in result.record["reason"]
    assert not [c for c in og.calls if c[0] == "run"]


def test_a_pinned_file_that_is_a_symlink_cannot_be_judged(og, tmp_path):
    entry = og.checks / "harness" / "entry.py"
    (tmp_path / "elsewhere.py").write_bytes(entry.read_bytes())
    entry.unlink()
    entry.symlink_to(tmp_path / "elsewhere.py")
    result = og.gate(SHA, IMAGE)
    assert result.code == og.CANNOT_JUDGE and "entry.py" in result.record["reason"]
    assert not [c for c in og.calls if c[0] == "run"]


def test_no_pins_cannot_be_judged(og):
    (og.skill / "pins.json").write_text('{"files": {}}')
    result = og.gate(SHA, IMAGE)
    assert result.code == og.CANNOT_JUDGE and "pins" in result.record["reason"]
    assert not [c for c in og.calls if c[0] == "run"]


def test_old_run_folders_are_pruned(og, monkeypatch):
    monkeypatch.setattr(og, "KEEP_RUNS", 2)
    for minute in range(4):
        monkeypatch.setattr(og, "now", lambda m=minute: datetime(2026, 1, 7, 18, m, tzinfo=UTC))
        og.gate(SHA, IMAGE)
    assert len(list((og.checks / "runs").iterdir())) == 2 and len(records(og)) == 4


# These tests run the CLI in separate processes, with the real subprocess path for both Docker
# and judge. Run the Docker stand-in as a Python argument so noexec /tmp works too.
GATE_LAUNCHER = """
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import rollcall_owner_gate as og

og.LOCK_WAIT_S = float(sys.argv[2])
sha, image = sys.argv[3:]
og.now = lambda: datetime(2026, 1, 7, 18, 0, tzinfo=UTC)


def traced(label, fn):
    def call(*args, **kwargs):
        with Path(os.environ["GATE_EVENTS"]).open("a") as trace:
            trace.write(label + "\\n")
        return fn(*args, **kwargs)
    return call


og.check_mirror = traced("mirror", og.check_mirror)
og.pick_snapshots = traced("snapshots", og.pick_snapshots)
og.stage_harness = traced("stage", og.stage_harness)
real_run = og.subprocess.run


def substitute_docker(argv, *args, **kwargs):
    if argv[0] == "docker":
        argv = [sys.executable, "-B", str(Path(__file__).with_name("docker_stub.py")), sha, *argv[1:]]
    return real_run(argv, *args, **kwargs)


og.subprocess.run = substitute_docker
sys.exit(og.main(["run", "--sha", sha, "--image", image]))
"""

DOCKER_STUB = """
import json
import os
import socket
import sys
from pathlib import Path

sha, *args = sys.argv[1:]
with Path(os.environ["GATE_EVENTS"]).open("a") as trace:
    trace.write("docker " + args[0] + "\\n")

if args[:2] == ["image", "inspect"]:
    print("sha256:" + "d" * 64, json.dumps(["ROLLCALL_COMMIT=" + sha[:8]]))
elif args[0] == "run":
    Path(args[args.index("--cidfile") + 1]).write_text("a" * 64)
    out = Path(next(a for a in args if a.endswith(":/out")).rsplit(":", 1)[0])
    (out / "results.jsonl").write_text('{"type": "run"}\\n')
    if os.environ["GATE_HOLD"] == "docker":
        # Inherit only ordinary stdin; the parent can keep this child alive even after
        # killing the CLI blocked in subprocess.run(). EOF also releases it on failure.
        with socket.socket(fileno=0) as control:
            control.settimeout(60)
            control.sendall(f"{os.getpid()}\\n".encode())
            control.recv(1)
elif args[0] == "inspect":
    print("false")
elif args[0] != "rm":
    sys.exit("unexpected Docker call")
"""

JUDGE_STUB = """
import json
import os
import socket
import sys
from pathlib import Path

with Path(os.environ["GATE_EVENTS"]).open("a") as trace:
    trace.write("judge\\n")
assert sys.argv[sys.argv.index("--harness-exit") + 1] == "0"
if os.environ["GATE_HOLD"] == "judge":
    with socket.socket(fileno=0) as control:
        control.settimeout(60)
        control.sendall(f"{os.getpid()}\\n".encode())
        control.recv(1)
Path(sys.argv[sys.argv.index("--out") + 1]).write_text(json.dumps({
    "verdict": "pass", "tried": 1, "refused": 0, "not_exercisable": 0,
}))
"""

PROCESS_TIMEOUT = 15
WAIT_LINE = b"waiting for another owner-action check"


@pytest.fixture
def cli(og, tmp_path):
    launcher = tmp_path / "launch_gate.py"
    launcher.write_text(GATE_LAUNCHER)
    (tmp_path / "docker_stub.py").write_text(DOCKER_STUB)
    for folder in (og.skill, og.checks / "judge"):
        (folder / "judge.py").write_text(JUDGE_STUB)

    def stop(proc):
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=PROCESS_TIMEOUT)

    with ExitStack() as cleanup:
        def start(role, *, stdin=subprocess.DEVNULL, wait=PROCESS_TIMEOUT, hold_stage=""):
            trace = tmp_path / f"{role}.events"
            proc = subprocess.Popen(
                [sys.executable, "-B", str(launcher), str(BIN), str(wait), SHA, IMAGE],
                env={**os.environ, "GATE_EVENTS": str(trace), "GATE_HOLD": hold_stage},
                stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            )
            cleanup.callback(stop, proc)
            return proc, trace

        def hold(stage="docker"):
            control, child_socket = socket.socketpair()
            cleanup.enter_context(control)
            control.settimeout(PROCESS_TIMEOUT)
            with child_socket:
                proc, trace = start("holder", stdin=child_socket, hold_stage=stage)
            # EOF releases the stand-in even when the PID handshake fails.
            cleanup.callback(control.close)
            with control.makefile("rb") as stream:
                pid = int(stream.readline())
            pidfd = os.pidfd_open(pid)

            def finish_child():
                control.close()
                try:
                    assert select.select([pidfd], [], [], PROCESS_TIMEOUT)[0], "stand-in child did not exit"
                finally:
                    os.close(pidfd)

            cleanup.callback(finish_child)
            return proc, trace, control, pidfd

        yield start, hold


def wait_for_lock_notice(proc):
    deadline = time.monotonic() + PROCESS_TIMEOUT
    seen = b""
    while time.monotonic() < deadline:
        ready, _, _ = select.select([proc.stdout], [], [], max(0, deadline - time.monotonic()))
        if not ready:
            break
        chunk = os.read(proc.stdout.fileno(), 4096)
        if not chunk:
            break
        seen += chunk
        if any(WAIT_LINE in line and b"timed out" not in line for line in seen.split(b"\n")[:-1]):
            return seen
    pytest.fail(f"CLI never announced the lock wait: {seen.decode(errors='replace')}")


def finish_cli(proc, code, seen=b""):
    rest, _ = proc.communicate(timeout=PROCESS_TIMEOUT)
    output = (seen + rest).decode(errors="replace")
    assert proc.returncode == code, output
    return output


def test_same_sha_clis_serialize_before_staging_and_use_capture_added_during_wait(og, cli):
    start, hold = cli
    holder, holder_trace, control, _ = hold()
    assert "docker run" in holder_trace.read_text().splitlines()
    assert (og.checks / "gate.lock").stat().st_mode & 0o777 == 0o600
    runs = og.checks / "runs"
    [first_run] = runs.iterdir()

    waiter, waiter_trace = start("waiter")
    seen = wait_for_lock_notice(waiter)
    assert not waiter_trace.exists()  # No mirror/capture reads, staging, Docker, or judge yet.
    assert list(runs.iterdir()) == [first_run]
    assert not (og.checks / "runs.jsonl").exists()

    latest = snapshot(og.checks / "corpus" / "latest", "latest-2026-01-06T160000Z", "2026-01-06T16:00:00Z")
    control.sendall(b"x")
    finish_cli(holder, 0)
    output = finish_cli(waiter, 0, seen)
    assert output.count(WAIT_LINE.decode()) == 1

    first, second = records(og)
    assert first["sha"] == second["sha"] == SHA
    assert first["run_id"] == first_run.name and second["run_id"] != first_run.name
    assert first["snapshots"]["latest"] is None
    assert second["snapshots"]["latest"]["snapshot"] == latest.stem
    assert (runs / second["run_id"] / "snapshots" / latest.name).read_bytes() == latest.read_bytes()
    assert isinstance(second["wait_ms"], int) and second["wait_ms"] > 0


@pytest.mark.parametrize("stage", ["docker", "judge"])
def test_killing_cli_releases_lock_while_its_child_is_still_alive(og, cli, stage):
    start, hold = cli
    holder, _, control, child_pidfd = hold(stage)
    waiter, waiter_trace = start("waiter")
    seen = wait_for_lock_notice(waiter)
    assert not waiter_trace.exists()

    holder.kill()
    assert holder.wait(timeout=PROCESS_TIMEOUT) < 0
    finish_cli(waiter, 0, seen)
    assert not select.select([child_pidfd], [], [], 0)[0], "stand-in child exited before the waiter finished"
    [record] = records(og)
    assert record["verdict"] == "pass"

    control.sendall(b"x")


def test_capped_waiter_exits_cli_2_and_records_once_without_doing_gate_work(og, cli):
    start, hold = cli
    holder, _, control, _ = hold()
    runs = og.checks / "runs"
    [first_run] = runs.iterdir()
    waiter, waiter_trace = start("waiter", wait=0.4)
    seen = wait_for_lock_notice(waiter)
    output = finish_cli(waiter, 2, seen)
    [record] = records(og)
    reason = "timed out waiting for another owner-action check"
    assert reason in output and reason in record["reason"]
    assert record["code"] == 2 and record["verdict"] == "cannot_judge" and record["judge_exit"] is None
    assert isinstance(record["wait_ms"], int) and record["wait_ms"] >= 390
    assert not waiter_trace.exists()
    assert list(runs.iterdir()) == [first_run]

    control.sendall(b"x")
    finish_cli(holder, 0)
    assert [row["code"] for row in records(og)] == [2, 0]


def test_lock_symlink_cannot_be_judged_and_leaves_target_untouched(og, cli, tmp_path):
    start, _ = cli
    target = tmp_path / "outside-lock"
    target.write_text("untouched")
    link = og.checks / "gate.lock"
    link.symlink_to(target)

    proc, trace = start("alone")
    finish_cli(proc, 2)
    [record] = records(og)
    assert record["verdict"] == "cannot_judge" and record["reason"]
    assert not trace.exists()
    assert link.is_symlink() and target.read_text() == "untouched"
