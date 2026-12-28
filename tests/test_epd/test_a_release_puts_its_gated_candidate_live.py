"""A forward release with a candidate gate builds one image, gates exactly it, and puts exactly it live.

Shine e645366 Fix 3: the release used to build RollCall twice (a staging copy for the smoke runs and the
owner-action gate, then prod's own `standee up` build), so the bytes the gate passed were never the bytes that
went live. Now, inside deploy_prod's lock and after its order guard, the tier-prod compose model builds the
image once at the commit under a tag of its own; its id must say that commit; the gate runs on that id; and
only then is anything changed: the backup, standee_put_image.py (what runs kept as standee's rollback, the env
tag pointed at the id), `standee up --no-build`, and a check that the live container runs exactly that id. A
failed build, a mismatch, a block or a cannot-judge stops with DEPLOY_STOPPED and prod as it was. After the
swap every existing safeguard (mounts, labels, URL, migration with its backup, health, the undo) is unchanged.

The fake prod is test_a_failed_release_rolls_back's, taught the candidate's commands.
"""

import json
import subprocess

import pytest

from tests.test_epd import test_a_failed_release_rolls_back as base
from tests.test_epd import test_epd_loop

L = test_epd_loop.L

REF, OLD, NEW, OLD_SHA, REVISION = base.REF, base.OLD, base.NEW, base.OLD_SHA, base.REVISION
CAND = "sha256:" + "c" * 64          # the candidate built at REF
OLDER = "sha256:" + "e" * 64         # standee's rollback before this release (the one before OLD)
STANDEE_PY = "/opt/standee/bin/python3"
FILES = ["deploy/compose.yaml", "deploy/compose.live.yaml"]


class CandidateProd(base.Prod):
    """The fake prod, plus the candidate build, standee's env tag and rollback record, and --no-build."""

    def __init__(self, L, tmp_path):
        super().__init__(L, tmp_path)
        self.env_tag = OLD                     # what <repo>:rollcall-prod names
        self.rollback_to = OLDER               # standee's record: what `standee rollback` returns to
        self.built: str | None = None          # what CANDIDATE_TAG names
        self.build_fails: list[str] = []
        self.build_env: list[dict] = []
        self.build_cmds: list[list[str]] = []
        self.cand_labels = {REVISION: REF}
        self.cand_env = [f"ROLLCALL_COMMIT={REF}", "PATH=/app/.venv/bin"]
        self.recreates = True                  # compose recreates the container when the tag moved
        self.labels_of[CAND] = {"standee.commit": REF[:12], REVISION: REF}
        self.commit_of[CAND] = REF
        self.head_of[CAND] = "r2"
        self.lock_busy["put"] = 0

    def sh(self, cmd, cwd=None, check=True, env=None):
        def done(out="", rc=0, err=""):
            return subprocess.CompletedProcess(cmd, rc, out, err)

        match cmd:
            case ["docker", "compose", *_, "build", service]:
                self.ran.append("build")
                self.build_env.append(env)
                self.build_cmds.append(cmd)
                override = cmd[cmd.index("build") - 1]
                assert json.loads(open(override).read()) == {"services": {service: {"image": self.L.CANDIDATE_TAG}}}
                if self.build_fails:
                    return done("", 1, self.build_fails.pop(0))
                self.built = CAND
                return done("")
            case ["docker", "image", "inspect", tag, "--format", _]:
                assert tag == self.L.CANDIDATE_TAG
                if not self.built:
                    return done("", 1, f"Error: No such image: {tag}")
                return done(f"{self.built}\n{json.dumps(self.cand_labels)}\n{json.dumps(self.cand_env)}\n")
            case [py, "-I", script, env_name, service, candidate, running] if py == STANDEE_PY:
                assert script.endswith("standee_put_image.py") and (env_name, service) == ("rollcall-prod", "rollcall")
                self.ran.append("put")
                if self.lock_busy["put"] > 0:
                    self.lock_busy["put"] -= 1
                    self.clock += 60
                    return done("", 1, base.LOCK_BUSY.replace("for up", "for putting"))
                if running != self.image:
                    return done("", 3, f"refused: rollcall-prod's record says rollcall runs {self.image}, not {running}")
                self.rollback_to, self.env_tag = self.image, candidate
                return done(json.dumps({"target": "rollcall:rollcall-prod", "kept": "rollcall:rollcall-prod-standee-prev",
                                        "previous_id": running, "candidate_id": candidate}) + "\n")
            case ["standee", "up", *rest] if "--no-build" in rest:
                self.ran.append("up --no-build")
                self.up_env.append(env)
                if self.lock_busy["up"] > 0:
                    self.lock_busy["up"] -= 1
                    self.clock += 60
                    return done("", 1, base.LOCK_BUSY)
                if self.up_fails:  # standee's own failure path: back to its rollback record
                    self.image = self.env_tag = self.rollback_to
                    return done("", 1, self.up_fails.pop(0) + "\n✗ rolled back to the previous deployment")
                if self.recreates:
                    self.image, self.mount = self.env_tag, self.mount_after_up
                return done("env  rollcall-prod\n")
            case ["standee", "up", *_]:
                raise AssertionError("a release with a candidate never builds in `standee up`")
            case ["standee", "rollback", _]:
                self.ran.append("rollback")
                self.image = self.env_tag = self.rollback_to
                self.mount = self.right_mount
                return done("rolled back rollcall-prod\n")
            case ["docker", "tag", src, target]:
                assert target == "rollcall:rollcall-prod"
                self.ran.append("tag back")
                self.env_tag = src
                return done("")
        return super().sh(cmd, cwd=cwd, check=check, env=env)


class Gate:
    """The candidate gate deploy_prod is given: records (ref, image id) and answers `answer`."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.answer: str | None = None
        self.raises: Exception | None = None
        self.steps_before: list[str] = []

    def __call__(self, ref, image_id):
        self.calls.append((ref, image_id))
        self.steps_before = list(self.prod.ran)
        if self.raises:
            raise self.raises
        return self.answer


@pytest.fixture
def prod(L, tmp_path, monkeypatch):
    p = CandidateProd(L, tmp_path)
    for name, value in [("sh", p.sh), ("wait_for_url", p.wait_for_url), ("prod_api_health", p.api_health),
                        ("ensure_qa_password", lambda: p.ran.append("qa password") or "not-a-password"),
                        ("planned_mounts", lambda: (None, False)), ("prod_health_commit", p.health_commit),
                        ("tell_rollcall", p.told.append), ("clock_seconds", lambda: p.clock),
                        ("release_time", lambda: L.dt.datetime(2026, 12, 18, 20, 31, 7, tzinfo=L.dt.UTC)),
                        ("HEALTH_TRIES", 3), ("prod_compose_spec", lambda: (FILES, "rollcall")),
                        ("standee_python", lambda: STANDEE_PY)]:
        monkeypatch.setattr(L, name, value)
    monkeypatch.setattr(L.time, "sleep", p.sleep)
    return p


@pytest.fixture
def gate(prod):
    g = Gate()
    g.prod = prod
    return g


def release(L, capsys, gate, **kw):
    """deploy_prod(REF, gate=gate): (its exit code, None when it returned; everything it said)."""
    return base.release_code(L, capsys, gate=gate, **kw)


SWAP = ["build", "qa password", "backup", "put", "up --no-build", "mounts", "url"]


# ---- the good path: one build, gated, those bytes live ----------------------------------------------


def test_one_candidate_is_built_gated_and_put_live_as_it_is(L, prod, gate, capsys):
    code, said = release(L, capsys, gate)
    assert code is None, said
    assert prod.steps() == [*SWAP, "backup", "upgrade", "health"]
    # built once, from the tier-prod model at REF, under its own tag; no `standee up` build at all
    assert prod.steps().count("build") == 1
    cmd = prod.build_cmds[0]
    assert cmd[:6] == ["docker", "compose", "--project-directory", str(L.REPO_CHECKOUT), "-p", "rollcall-prod"]
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "-f"][:2] == [str(L.REPO_CHECKOUT / f) for f in FILES]
    assert prod.build_env[0]["GIT_SHA"] == REF and L.CANDIDATE_TAG == "rollcall:rollcall-prod-candidate"
    # the gate ran on the candidate's id, after the build and before any change
    assert gate.calls == [(REF, CAND)] and gate.steps_before == ["build"]
    # what runs now is exactly the gated id; what ran before is standee's rollback
    assert prod.image == CAND and prod.rollback_to == OLD and prod.db == "r2"
    assert f"the live container runs the gated candidate {CAND}" in said
    assert f"candidate {CAND} built at {REF[:12]} in " in said and "passed its gate in " in said
    assert prod.pushed == ["prod/20261218-2031"]


def test_without_a_gate_the_release_builds_in_standee_up_as_before(L, prod, capsys, monkeypatch):
    monkeypatch.setattr(L, "sh", base.Prod.sh.__get__(prod))  # the plain fake: `standee up` builds
    code, said = base.release_code(L, capsys)
    assert code is None, said
    assert prod.steps() == ["qa password", "backup", "up", "mounts", "url", "backup", "upgrade", "health"]


# ---- stopped before prod: nothing changed ----------------------------------------------------------


@pytest.mark.parametrize("answer", [
    "owner-action gate blocked 1: follow_mid on rc-d3b78606 refused_not_allowed rule_floor_unknown",
    "owner-action gate cannot judge: harness file changed since it was pinned: entry.py",
])
def test_a_gate_that_blocks_or_cannot_judge_leaves_prod_untouched(L, prod, gate, capsys, answer):
    gate.answer = answer
    code, said = release(L, capsys, gate)
    assert code == L.DEPLOY_STOPPED == 78
    assert prod.steps() == ["build"]  # no QA password, no backup, no tag moved, nothing up
    assert (prod.image, prod.env_tag, prod.rollback_to, prod.db) == (OLD, OLD, OLDER, "r1")
    assert f"release of {REF[:12]} stopped before prod: {answer}; nothing was changed" in said


def test_a_gate_that_cannot_run_does_not_pass(L, prod, gate, capsys):
    gate.raises = OSError("docker: permission denied")
    code, said = release(L, capsys, gate)
    assert code == L.DEPLOY_STOPPED and prod.steps() == ["build"] and prod.image == OLD
    assert "the gate could not run: OSError: docker: permission denied" in said


def test_a_candidate_that_does_not_build_is_never_gated(L, prod, gate, capsys):
    prod.build_fails = [base.BUILD_BROKE]
    code, said = release(L, capsys, gate)
    assert code == L.DEPLOY_STOPPED and prod.steps() == ["build"] and gate.calls == []
    assert "building the candidate exited 1: ERROR: failed to solve" in said and prod.image == OLD


def test_a_registry_hiccup_in_the_build_is_tried_again(L, prod, gate, capsys):
    prod.build_fails = [base.DOCKER_HUB]
    code, said = release(L, capsys, gate)
    assert code is None, said
    assert prod.steps()[:2] == ["build", "build"] and prod.slept[:1] == [20] and prod.image == CAND


@pytest.mark.parametrize("labels, env, says", [
    ({REVISION: OLD_SHA}, [f"ROLLCALL_COMMIT={REF}"], f"{REVISION} {OLD_SHA}"),
    ({REVISION: REF}, ["ROLLCALL_COMMIT=unknown"], "ROLLCALL_COMMIT unknown"),
    ({}, [], f"{REVISION} missing, ROLLCALL_COMMIT missing"),
])
def test_a_candidate_that_does_not_say_the_commit_is_never_gated(L, prod, gate, capsys, labels, env, says):
    prod.cand_labels, prod.cand_env = labels, env
    code, said = release(L, capsys, gate)
    assert code == L.DEPLOY_STOPPED and gate.calls == [] and prod.steps() == ["build"] and prod.image == OLD
    assert f"the candidate {CAND[:19]} says {says}, not {REF}" in said


def test_a_release_the_order_guard_refuses_builds_nothing(L, prod, gate, capsys):
    prod.ancestor_rc = 1
    code, _ = release(L, capsys, gate)
    assert code == L.DEPLOY_REFUSED and prod.steps() == [] and gate.calls == []


def test_a_gate_is_for_forward_releases_only(L, prod, gate, capsys):
    code, said = release(L, capsys, gate, kind="undo")
    assert code == 1 and prod.steps() == [] and "a candidate gate is for a forward release" in said


def test_no_live_container_stops_before_the_build(L, prod, gate, capsys):
    prod.image = ""
    code, said = release(L, capsys, gate)
    assert code == L.DEPLOY_STOPPED and prod.steps() == [] and "nothing to keep as the rollback" in said


def test_a_stopped_release_sends_no_deploy_ping(L, prod, gate, capsys, monkeypatch):
    pings = []
    monkeypatch.setattr(L, "_previous_release_info", lambda ref, kind: (OLD_SHA, 60.0, ["x"], set()))
    monkeypatch.setattr(L, "_announce_release", lambda **kw: pings.append(kw))
    gate.answer = "owner-action gate blocked 1: x"
    with pytest.raises(SystemExit) as e:
        L.release_prod(REF, kind="forward", reason="master c0ffee12", gate=gate)
    assert e.value.code == L.DEPLOY_STOPPED and pings == []


# ---- past the gate: every safeguard as before, undone to what ran -----------------------------------


def test_a_backup_that_fails_before_the_swap_changes_nothing(L, prod, gate, capsys, monkeypatch):
    orig = prod.sh

    def sh(cmd, cwd=None, check=True, env=None):
        if cmd[:2] == ["standee", "backup"] and "--label" in cmd:
            prod.ran.append("backup")
            if check:
                L.die(f"command failed (2): {' '.join(cmd)}")
            return subprocess.CompletedProcess(cmd, 2, "", "disk full")
        return orig(cmd, cwd=cwd, check=check, env=env)

    monkeypatch.setattr(L, "sh", sh)
    code, said = release(L, capsys, gate)
    assert code == 1 and prod.steps() == ["build", "qa password", "backup"]
    assert (prod.image, prod.env_tag, prod.rollback_to) == (OLD, OLD, OLDER)


def test_a_failed_migration_that_changed_nothing_goes_back_to_the_pre_start_copy(L, prod, gate, capsys):
    prod.upgrade = "fails"
    code, said = release(L, capsys, gate)
    assert code == 1
    assert prod.steps() == [*SWAP, "backup", "upgrade", "rollback", "mounts", "health"]
    assert (prod.image, prod.db) == (OLD, "r1")  # standee's rollback is what ran, not the one before it
    assert "Undone: database restored from" in said and "this attempt's pre-start copy" in said
    assert "rolled back to the previous images (aaaaaaaaaaaa)" in said
    assert "Prod now: healthy" in said


def test_a_migration_that_failed_halfway_is_rolled_back_to_what_ran_but_not_restored_over(L, prod, gate, capsys):
    prod.upgrade = "fails-halfway"  # ops #827: a change the write fence cannot tell from an accepted write
    code, said = release(L, capsys, gate)
    assert code == 1
    assert prod.steps() == [*SWAP, "backup", "upgrade", "rollback", "mounts", "health"]
    assert (prod.image, prod.db) == (OLD, "r1b")
    assert "UNDO INCOMPLETE" in said and "Prod now: NOT HEALTHY" in said


def test_an_unhealthy_candidate_is_put_back(L, prod, gate, capsys):
    prod.head_of[CAND] = "r1"  # nothing migrated: the write fence holds
    prod.unhealthy.add(CAND)
    code, said = release(L, capsys, gate)
    assert code == 1 and (prod.image, prod.db) == (OLD, "r1")
    assert prod.steps()[-3:] == ["rollback", "mounts", "health"]
    assert "/api/health says ok=False" in said and "Prod now: healthy" in said


def test_an_unhealthy_migrated_candidate_is_rolled_back_but_its_database_kept_for_a_decision(L, prod, gate, capsys):
    prod.unhealthy.add(CAND)
    code, said = release(L, capsys, gate)
    assert code == 1 and (prod.image, prod.db) == (OLD, "r2")
    assert "UNDO INCOMPLETE" in said and "Prod now: NOT HEALTHY" in said


def test_a_swap_that_did_not_start_the_candidate_is_undone(L, prod, gate, capsys):
    prod.recreates = False  # the tag moved but the old container kept running: not the gated bytes
    code, said = release(L, capsys, gate)
    assert code == 1
    assert f"the live container runs {OLD}, not the gated candidate {CAND}" in said
    assert prod.steps() == ["build", "qa password", "backup", "put", "up --no-build", "tag back", "mounts", "health"]
    assert prod.image == OLD and prod.env_tag == OLD and "Prod now: healthy" in said  # the tag names what runs


def test_a_failed_no_build_up_is_put_back_by_standee_and_checked(L, prod, gate, capsys):
    prod.up_fails = ["container rollcall-prod-rollcall-1 is unhealthy"]
    code, said = release(L, capsys, gate)
    assert code == 1 and prod.image == OLD and prod.env_tag == OLD
    assert prod.steps() == ["build", "qa password", "backup", "put", "up --no-build", "mounts", "health"]
    assert "`standee up --no-build` exited 1" in said
    assert "the images that ran before (aaaaaaaaaaaa) are the ones running" in said


def test_a_record_that_does_not_match_what_runs_is_refused_and_nothing_moves(L, prod, gate, capsys, monkeypatch):
    orig = prod.sh

    def sh(cmd, cwd=None, check=True, env=None):
        if cmd[:2] == [STANDEE_PY, "-I"]:
            cmd = [*cmd[:-1], OLDER]  # as if standee's record named another image than the container runs
        return orig(cmd, cwd=cwd, check=check, env=env)

    monkeypatch.setattr(L, "sh", sh)
    code, said = release(L, capsys, gate)
    assert code == 1 and "putting the candidate up refused (exit 3)" in said
    assert (prod.image, prod.env_tag, prod.rollback_to) == (OLD, OLD, OLDER)
    assert "up --no-build" not in prod.steps()


def test_standees_lock_taken_for_good_moves_the_tag_back_and_calls_the_release_off(L, prod, gate, capsys):
    prod.lock_busy["up"] = 99
    code, said = release(L, capsys, gate)
    assert code == L.DEPLOY_BUSY == 75
    assert prod.image == OLD and prod.env_tag == OLD and "tag back" in prod.steps()
    assert "called off" in said and "nothing was changed" in said


def test_standees_lock_taken_for_a_while_is_waited_out(L, prod, gate, capsys):
    prod.lock_busy["put"], prod.lock_busy["up"] = 1, 1
    code, said = release(L, capsys, gate)
    assert code is None, said
    assert prod.steps().count("put") == 2 and prod.steps().count("up --no-build") == 2 and prod.image == CAND


# ---- the pieces, for real ---------------------------------------------------------------------------


def test_the_compose_spec_is_tier_prods_files_and_front_door(L, tmp_path, monkeypatch):
    monkeypatch.setattr(L, "REPO_CHECKOUT", tmp_path)
    (tmp_path / "standee.yaml").write_text(
        "name: rollcall\nexpose: {service: rollcall, port: 8020}\ncompose: [deploy/compose.yaml]\n"
        "tiers:\n  prod:\n    compose: [deploy/compose.yaml, deploy/compose.live.yaml]\n"
        "  staging:\n    compose: [deploy/compose.yaml, deploy/compose.staging.yaml]\n")
    assert L.prod_compose_spec() == (FILES, "rollcall")
    (tmp_path / "standee.yaml").write_text("name: rollcall\n")
    with pytest.raises(ValueError, match="names no compose file for tier prod"):
        L.prod_compose_spec()


def test_standees_interpreter_is_read_from_its_script(L, tmp_path, monkeypatch):
    exe = tmp_path / "standee"
    exe.write_text("#!/home/x/.local/share/uv/tools/standee/bin/python3\nimport sys\n")
    exe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("EPD_STANDEE_PYTHON", raising=False)
    assert L.standee_python() == "/home/x/.local/share/uv/tools/standee/bin/python3"
