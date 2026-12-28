"""RollCall's release hook for `wt deploy` (configs/epd/bin/rollcall_cd_deploy.py deploy).

wt deploy decides when and what (agent-tools lib/deploy, tested there); this hook releases one commit from the
deploy clone through epd_loop.deploy_prod and answers with deploy_prod's exit codes. Here the release itself is
a fake; the checkout tests use a real git repository with a bare origin.
"""

from __future__ import annotations

import fcntl
import importlib
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "configs" / "epd" / "bin"
A, B = ("a" * 40), ("b" * 40)


def fresh_module(tmp_path, monkeypatch):
    monkeypatch.setenv("ROLLCALL_CD_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("ROLLCALL_CD_CHECKOUT", str(tmp_path / "rollcall-deploy"))
    monkeypatch.setenv("EPD_PROD_HOME", str(tmp_path / "prod-home"))
    monkeypatch.syspath_prepend(str(BIN))
    sys.modules.pop("rollcall_cd_deploy", None)
    cd = importlib.import_module("rollcall_cd_deploy")
    cd.home = tmp_path / "prod-home"  # where this test's live data is: the database makes it the home
    (cd.home / "var").mkdir(parents=True)
    (cd.home / "var" / "rollcall.db").write_bytes(b"synthetic")
    assert cd.STATE_DIR == tmp_path / "state" and cd.CHECKOUT == tmp_path / "rollcall-deploy"
    return cd


@pytest.fixture
def cd(tmp_path, monkeypatch):
    """The hook with the clone and the release faked: `cd.released` lists (sha, kind, reason)."""
    cd = fresh_module(tmp_path, monkeypatch)
    cd.released = []
    cd.checked_out = []
    cd.release_result = (0, "live and healthy")
    monkeypatch.setattr(cd, "ensure_clone", lambda: None)
    monkeypatch.setattr(cd, "fetch_head", lambda: A)
    monkeypatch.setattr(cd, "checkout", lambda sha, home: cd.checked_out.append(sha))
    monkeypatch.setattr(cd, "run_release", lambda sha, kind, reason, home: cd.released.append((sha, kind, reason))
                        or cd.release_result)
    fake_gate(cd, monkeypatch)
    return cd


def fake_gate(cd, monkeypatch):
    """The owner-action gate faked: `cd.gated` lists (sha, image); `cd.gate_code` sets its answer (default pass)."""
    og = cd.rollcall_owner_gate
    cd.gated, cd.gate_code = [], og.PASS
    records = {og.PASS: {"tried": 25, "refused": 0, "not_exercisable": 24, "ms": 20000},
               og.BLOCK: {"blocked": 1, "blocked_items": [{"action": "follow_mid", "item_id": "rc-d3b78606",
                                                          "why": "refused_not_allowed", "code": "rule_floor_unknown"}]},
               og.CANNOT_JUDGE: {"reason": "harness file changed since it was pinned: entry.py"}}

    def gate(sha, image, *, lock_wait_s):
        assert lock_wait_s == 60
        cd.gated.append((sha, image))
        return og.Gate(cd.gate_code, records[cd.gate_code])

    monkeypatch.setattr(og, "gate", gate)


# ---- what wt deploy reads: the exit code ------------------------------------------------------------


def test_the_exit_codes_are_the_ones_deploy_prod_names(cd):
    text = (BIN / "epd_loop.py").read_text()
    for name in ("DEPLOY_BUSY", "DEPLOY_REFUSED", "DEPLOY_ALREADY_LIVE", "DEPLOY_STOPPED"):
        assert f"{name} = {getattr(cd, name)}\n" in text, name
    assert set(cd.RELEASE_KIND) == set(cd.KINDS) and set(cd.RELEASE_KIND.values()) == {"forward", "undo"}
    assert 'RELEASE_KINDS = ("forward", "undo")' in text


def test_a_healthy_release_exits_0_after_one_release_of_that_commit(cd):
    assert cd.deploy(A, "deploy", "master aaaaaaaa, quiet 2m") == 0
    assert cd.checked_out == [A] and cd.released == [(A, "deploy", "master aaaaaaaa, quiet 2m")]


# ---- one candidate, gated, then live (Shine e645366 Fix 3): no staging put, no smoke in the release ----


CAND = "sha256:" + "c" * 64


def test_the_release_has_no_staging_put_and_no_browser_smoke(cd):
    """The standing staging copy and QA's smoke suites are not part of a release any more."""
    text = (BIN / "rollcall_cd_deploy.py").read_text()
    code = text.split('"""', 2)[2]  # past the docstring, which says what is no longer here
    for gone in ("rollcall-staging", "smoke-before", "smoke-live", "8030", "make smoke", "ROLLCALL_SMOKE"):
        assert gone not in code, gone
    for name in ("before_prod", "smoke", "run_step", "container_secret", "STAGING_PUT", "STAGING_IMAGE"):
        assert not hasattr(cd, name), name
    assert "rollcall-staging" not in (BIN / "epd_loop.py").read_text().split("# ---- one candidate image", 1)[1] \
        .split("def prod_mount_problem", 1)[0]


def test_a_forward_release_hands_deploy_prod_the_owner_action_gate_and_an_undo_none(tmp_path, monkeypatch):
    cd = fresh_module(tmp_path, monkeypatch)
    # the child really imports the hook and finds the gate it names
    r = subprocess.run([sys.executable, "-c", "import rollcall_cd_deploy as m; print(callable(m.owner_action_gate))"],
                       cwd=BIN, capture_output=True, text=True, env={**os.environ, "ROLLCALL_CD_STATE": str(tmp_path)})
    assert r.stdout.strip() == "True", r.stderr
    seen = []

    class P:
        def __init__(self, cmd, cwd, env, **kw):
            seen.append(cmd)
            self.stdout = iter(["ok\n"])

        def wait(self):
            return 0

    monkeypatch.setattr(cd.subprocess, "Popen", P)
    cd.run_release(A, "deploy", "master aaaaaaaa", cd.home)
    cd.run_release(B, "undo", "money test failed", cd.home)
    code = seen[0][2]
    assert "gate=rollcall_cd_deploy.owner_action_gate if sys.argv[2] == 'forward' else None" in code
    assert [c[-2] for c in seen] == ["forward", "undo"]


def test_a_passing_gate_on_the_candidate_id_lets_the_release_go_on(cd, monkeypatch, capsys):
    og = cd.rollcall_owner_gate
    def gate(sha, image, *, lock_wait_s):
        assert lock_wait_s == 60
        cd.gated.append((sha, image))
        return og.Gate(og.PASS, {"tried": 25, "refused": 0, "not_exercisable": 24, "ms": 20000, "image_id": image})

    monkeypatch.setattr(og, "gate", gate)
    assert cd.owner_action_gate(A, CAND) is None
    assert cd.gated == [(A, CAND)]  # by id: the bytes that go live, not a tag another build can move
    out = capsys.readouterr().out
    assert f"owner-action gate on the candidate {CAND} at {A[:12]}" in out and "gate passed: tried 25" in out


def test_a_gate_that_passed_on_another_image_does_not_pass(cd, monkeypatch):
    og = cd.rollcall_owner_gate
    monkeypatch.setattr(og, "gate", lambda sha, image, *, lock_wait_s:
                        og.Gate(og.PASS, {"image_id": "sha256:" + "d" * 64}))
    assert "not the candidate" in cd.owner_action_gate(A, CAND)


def test_a_gate_block_or_cannot_judge_is_why_the_release_stops(cd):
    cd.gate_code = cd.rollcall_owner_gate.BLOCK
    assert cd.owner_action_gate(A, CAND).startswith("owner-action gate blocked 1: follow_mid on rc-d3b78606")
    cd.gate_code = cd.rollcall_owner_gate.CANNOT_JUDGE
    assert cd.owner_action_gate(A, CAND) == "owner-action gate cannot judge: harness file changed since it was " \
                                            "pinned: entry.py"


def test_a_candidate_stopped_before_prod_exits_1_saying_prod_was_not_touched(cd, capsys):
    cd.release_result = (cd.DEPLOY_STOPPED, "release of aaaaaaaaaaaa stopped before prod: owner-action gate "
                                            "blocked 1: follow_mid; nothing was changed")
    assert cd.deploy(A, "deploy", "master aaaaaaaa") == 1
    out = capsys.readouterr().out
    assert "stopped before prod: release of aaaaaaaaaaaa stopped before prod: owner-action gate blocked 1" in out
    assert "prod was not touched" in out


def test_an_undo_and_a_forward_release_both_go_through_one_release(cd, capsys):
    assert cd.deploy(B, "undo", "money test failed on aaaaaaaa") == 0
    assert cd.deploy(A, "deploy", "master aaaaaaaa") == 0
    assert cd.released == [(B, "undo", "money test failed on aaaaaaaa"), (A, "deploy", "master aaaaaaaa")]
    assert cd.gated == []  # the gate runs inside deploy_prod (faked here), never in the hook itself
    out = capsys.readouterr().out
    assert f"undo of {B[:12]} took " in out and f"deploy of {A[:12]} took " in out


@pytest.mark.parametrize("release_code, exit_code", [
    (77, 0),  # deploy_prod: the commit asked for is live already; nothing changed
    (75, 75),  # deploy_prod's lock is held (epd_loop's own deploy): wt deploy tries again next tick
    (76, 76),  # the order guard refused: the live commit is no ancestor of this one
    (1, 1),  # the release failed (deploy_prod undid it by itself)
])
def test_deploy_prods_answer_is_passed_on_as_wt_deploy_reads_it(cd, release_code, exit_code, capsys):
    cd.release_result = (release_code, "why it ended")
    assert cd.deploy(B, "undo", "money test failed on aaaaaaaa") == exit_code
    assert cd.released == [(B, "undo", "money test failed on aaaaaaaa")]
    if exit_code != 0:
        assert f"ended {release_code}: why it ended" in capsys.readouterr().out


def test_a_release_while_the_clone_is_in_use_exits_75_and_changes_nothing(cd):
    cd.STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(cd.CHECKOUT_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert cd.deploy(B, "undo", "money test failed on aaaaaaaa") == cd.DEPLOY_BUSY == 75
    finally:
        os.close(fd)
    assert cd.released == [] and cd.checked_out == []
    assert cd.deploy(B, "undo", "again, next tick") == 0  # the lock is not left behind


def test_the_lock_lives_in_a_private_directory(cd):
    cd.deploy(A, "deploy", "x")
    assert stat.S_IMODE(cd.STATE_DIR.stat().st_mode) == 0o700
    assert stat.S_IMODE(cd.CHECKOUT_LOCK.stat().st_mode) == 0o600


@pytest.mark.parametrize("sha, kind, reason, match", [
    ("abc123", "deploy", "x", "full 40-character"),
    (A.upper(), "deploy", "x", "full 40-character"),
    (A, "rollback", "x", "--kind must be one of deploy, undo"),
    (A, "undo", "  ", "--reason must say why"),
])
def test_a_deploy_with_a_bad_argument_fails_before_anything(cd, sha, kind, reason, match):
    with pytest.raises(ValueError, match=match):
        cd.deploy(sha, kind, reason)
    assert cd.released == [] and cd.checked_out == []


def test_the_cli_has_only_the_deploy_verb(cd):
    with pytest.raises(SystemExit) as e:
        cd.main(["tick"])  # the interim tick moved to `wt deploy tick`
    assert e.value.code == 2
    assert cd.main(["deploy", "--sha", A, "--kind", "deploy", "--reason", "by hand"]) == 0
    assert cd.released == [(A, "deploy", "by hand")]


# ---- the deploy clone, for real ---------------------------------------------------------------------


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A bare origin with two commits on master, a plain clone of it as the deploy clone, the live home."""
    cd = fresh_module(tmp_path, monkeypatch)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    (tmp_path / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@t\n[init]\n\tdefaultBranch = master\n")
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    git("init", "--quiet", "--bare", str(origin), cwd=tmp_path)
    git("clone", "--quiet", str(origin), str(work), cwd=tmp_path)
    (work / "standee.yaml").write_text(
        "name: rollcall\nbackup:\n  files: [.env, fixtures/shine_book.json]\n  cold_files: [data/backtest.db]\n"
    )
    (work / ".gitignore").write_text(".env\nfixtures/shine_book.json\n*.db\n")
    git("add", ".", cwd=work)
    git("commit", "--quiet", "-m", "one", cwd=work)
    first = git("rev-parse", "HEAD", cwd=work)
    (work / "app.py").write_text("print('two')\n")
    git("add", ".", cwd=work)
    git("commit", "--quiet", "-m", "two", cwd=work)
    second = git("rev-parse", "HEAD", cwd=work)
    git("push", "--quiet", "origin", "HEAD:master", cwd=work)
    home = tmp_path / "prod-home"
    (home / "fixtures").mkdir(parents=True)
    (home / ".env").write_text("NOT_A_SECRET=1\n")
    monkeypatch.setattr(cd, "REPO_URL", str(origin))
    fake_gate(cd, monkeypatch)
    cd.ensure_clone()
    return cd, work, first, second


def test_the_checkout_is_a_plain_clone_detached_at_the_commit_and_clean(repo):
    cd, _, first, second = repo
    assert (cd.CHECKOUT / ".git").is_dir()  # a plain clone, not a wt worktree (whose .git is a file)
    assert cd.fetch_head() == second
    cd.checkout(first, cd.home)
    assert git("rev-parse", "HEAD", cwd=cd.CHECKOUT) == first
    assert subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=cd.CHECKOUT).returncode == 1  # detached
    env = cd.CHECKOUT / ".env"
    assert env.is_symlink() and os.readlink(env) == str(cd.home / ".env")
    assert os.readlink(cd.CHECKOUT / "fixtures" / "shine_book.json") == str(cd.home / "fixtures" / "shine_book.json")
    # backup.cold_files too: the live cache the container mounts at /app/data, linked even while absent
    cold = cd.CHECKOUT / "data" / "backtest.db"
    assert os.readlink(cold) == str(cd.home / "data" / "backtest.db") and not cold.exists()
    assert cd.dirty() == ""
    cd.checkout(second, cd.home)  # and on to the next, links kept
    assert git("rev-parse", "HEAD", cwd=cd.CHECKOUT) == second


def test_a_checkout_with_changes_is_refused(repo):
    cd, _, first, _ = repo
    (cd.CHECKOUT / "scratch.txt").write_text("left over\n")
    with pytest.raises(cd.CheckoutProblem, match="has changes; refusing to build from it: \\?\\? scratch.txt"):
        cd.checkout(first, cd.home)


def test_a_commit_that_is_not_on_master_is_refused(repo):
    cd, work, _, second = repo
    (work / "side.py").write_text("x = 1\n")
    git("add", ".", cwd=work)
    git("commit", "--quiet", "-m", "never pushed", cwd=work)
    local_only = git("rev-parse", "HEAD", cwd=work)
    git("fetch", "--quiet", str(work), "HEAD", cwd=cd.CHECKOUT)  # the object exists, but not on origin/master
    cd.fetch_head()
    with pytest.raises(cd.CheckoutProblem, match="is not a commit on origin/master"):
        cd.checkout(local_only, cd.home)
    with pytest.raises(cd.CheckoutProblem, match="is not a commit on origin/master"):
        cd.checkout("f" * 40, cd.home)
    assert git("rev-parse", "HEAD", cwd=cd.CHECKOUT) == second  # untouched


def test_a_real_file_where_a_live_link_belongs_is_refused(repo):
    cd, _, first, _ = repo
    (cd.CHECKOUT / ".env").write_text("A_COPY=1\n")  # gitignored, so not "changes": still refused
    with pytest.raises(cd.CheckoutProblem, match="is a file of its own"):
        cd.checkout(first, cd.home)


def test_a_deploy_from_a_dirty_clone_is_refused_before_any_release(repo, monkeypatch, capsys):
    cd, _, _, second = repo
    released = []
    monkeypatch.setattr(cd, "run_release", lambda sha, kind, reason, home: released.append(sha) or (0, "ok"))
    (cd.CHECKOUT / "scratch.txt").write_text("left over\n")
    assert cd.deploy(second, "deploy", "by hand") == 1
    out = capsys.readouterr().out
    assert released == [] and "refused:" in out and "scratch.txt" in out
    (cd.CHECKOUT / "scratch.txt").unlink()
    assert cd.deploy(second, "deploy", "by hand") == 0
    assert released == [second] and git("rev-parse", "HEAD", cwd=cd.CHECKOUT) == second


def test_a_worktree_is_not_taken_for_the_clone(repo, tmp_path, monkeypatch):
    cd, work, _, _ = repo
    wt = tmp_path / "a-worktree"
    git("worktree", "add", "--quiet", "--detach", str(wt), cwd=work)
    monkeypatch.setattr(cd, "CHECKOUT", wt)
    with pytest.raises(cd.CheckoutProblem, match="not a plain clone"):
        cd.ensure_clone()


# ---- the release ------------------------------------------------------------------------------------


def test_the_release_runs_deploy_prod_from_the_clone_with_the_live_home(tmp_path, monkeypatch):
    cd = fresh_module(tmp_path, monkeypatch)
    seen = {}

    class P:
        def __init__(self, cmd, cwd, env, **kw):
            seen.update(cmd=cmd, cwd=cwd, env=env)
            self.stdout = iter(["[18:00:01] backing up\n", "[18:03:00] ERROR: /api/health says ok=False\n",
                                "Undone: images put back. Prod now: healthy\n"])

        def wait(self):
            return 1

    monkeypatch.setattr(cd.subprocess, "Popen", P)
    code, why = cd.run_release(A, "undo", "money test failed on bbbbbbbb", cd.home)
    assert code == 1 and why == "/api/health says ok=False"
    # --kind undo is release_prod's kind undo, the reason goes to its tag; each its own argument
    assert seen["cmd"][-3:] == [A, "undo", "money test failed on bbbbbbbb"]
    assert "epd_loop.release_prod(sys.argv[1], kind=sys.argv[2], reason=sys.argv[3], gate=" in seen["cmd"][2]
    seen.clear()
    cd.run_release(A, "deploy", "master aaaaaaaa", cd.home)
    assert seen["cmd"][-3:] == [A, "forward", "master aaaaaaaa"]
    assert seen["cwd"] == BIN
    assert seen["env"]["EPD_REPO_CHECKOUT"] == str(cd.CHECKOUT)
    assert seen["env"]["EPD_PROD_HOME"] == str(cd.home)


def test_the_hook_finds_host_tools_without_a_login_path(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    cd = fresh_module(tmp_path, monkeypatch)
    assert str(Path.home() / ".local" / "bin") in os.environ["PATH"].split(os.pathsep)
    assert cd.EXTRA_PATH[0] == str(Path.home() / ".local" / "bin")


def test_the_interim_deployer_is_retired():
    """wt deploy took over the tick, the verdicts and the money-test undo (Systems #112, DESIGN T6)."""
    for gone in ("configs/triggers/epd_cd.yaml", "configs/epd/workflows/epd_cd.yaml",
                 "configs/epd/agents/epd_cd.yaml", "configs/epd/bin/rollcall_cd_verdict.py"):
        assert not (ROOT / gone).exists(), gone
    assert (BIN / "rollcall_cd_money.py").exists()  # wt deploy's ci.critical_check
