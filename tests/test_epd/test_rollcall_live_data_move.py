"""Moving RollCall's live data and taking it back (configs/epd/bin/rollcall_live_data_move.py).

The files are real: throwaway folders and a small synthetic database whose rows are still in its -wal, as a stopped
RollCall leaves it. docker, standee, systemctl and git are one fake (World), whose container opens the database it
is given, as the app does. The point of most tests: stop the run after every single step, or let any one command
fail, and both ways out must still work with every row there.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import fcntl
import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[2] / "configs" / "epd" / "bin"
SHA, IMAGE = "c" * 40, "sha256:" + "1" * 64
SECRET = "not-a-real-key-4711"
UNIT = "standin-backup.service"


class Killed(BaseException):
    """The run is gone at this point, as by SIGKILL: nothing of its own runs any more."""


@pytest.fixture
def M(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(BIN))
    mod = importlib.import_module("rollcall_live_data_move")
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(mod, "GIVE_UP_S", 0.05)
    monkeypatch.setattr(mod.os, "fsync", lambda fd: None)  # thousands of them, and no power cut to survive
    return mod


class World:
    """One throwaway RollCall: its two places, its clone, its container, its nightly backup's unit."""

    def __init__(self, M, base: Path, monkeypatch, live: bool = False):
        self.M, self.base = M, base
        self.s = M.Settings(old=base / "rollcall", new=base / "live-data" / "rollcall", env="rcmove-prod",
                            container="rcmove-prod-rollcall-1", port=18020, clone=base / "clone",
                            locks=base / "locks", unit=UNIT, live=live)
        self.commands: list[list[str]] = []
        self.fail_at = 0                 # the n-th command from here on fails without doing anything
        self.lock_busy = 0               # how many `standee up`s find standee's lock taken
        self.up_leaves_it_ill = False
        self.unit_state = "inactive"
        self.unit_loaded = ""            # ROLLCALL_HOME in the unit, as of the last daemon-reload
        self.started_with: list[str] = []
        self.on_empty = False            # the app was started on a missing or empty database: must never be
        old = self.s.old
        for d in (old / "var", old / "fixtures", old / "data", self.s.clone):
            d.mkdir(parents=True)
        (old / "fixtures" / "example_book.json").write_text("{}")
        (old / ".gitignore").write_text("/var\n.env\n")
        self.env_text = f"ROLLCALL_MASTER_KEY={SECRET}\nDATABASE_URL=sqlite:///{old}/var/rollcall.db\n"
        (old / ".env").write_text(self.env_text)
        (old / ".env").chmod(0o600)
        (old / "var" / "asset-archive").mkdir()
        (old / "var" / "rollcall.db.bak-x").write_bytes(b"old copy")
        (old / "var" / "rollcall.db.bak-x").chmod(0o644)
        (self.s.clone / "standee.yaml").write_text(
            "compose: [compose.yaml]\nbackup: {files: [.env]}\ntiers: {prod: {compose: [compose.yaml, live.yaml]}}\n")
        (self.s.clone / ".env").symlink_to(old / ".env")
        with sqlite3.connect(self.db(old)) as c:
            c.executescript("PRAGMA journal_mode=wal; CREATE TABLE tenants (id TEXT PRIMARY KEY);"
                            "CREATE TABLE audit_events (id TEXT PRIMARY KEY, hash TEXT);"
                            "INSERT INTO tenants VALUES ('t1'), ('t2');")
        c.close()
        self.rows = 0
        self.app = {"running": False, "data": str(old / "var")}
        monkeypatch.setenv("XDG_CONFIG_HOME", str(base / "config"))
        monkeypatch.setenv("STANDEE_HOME", str(base / "standee"))
        monkeypatch.setattr(M, "run", self.run)
        monkeypatch.setattr(M, "get_json", self.get_json)
        self.now = dt.datetime(2026, 12, 27, 21, 30, tzinfo=M.PACIFIC)  # a Sunday evening
        monkeypatch.setattr(M, "pacific_now", lambda: self.now)
        self.start(self.app["data"])

    @staticmethod
    def db(home: Path) -> Path:
        return home / "var" / "rollcall.db"

    # ---- the app ----

    def start(self, data: str) -> None:
        """The app starts: it writes one audit row, which stays in the -wal (a stopped RollCall leaves it there)."""
        db = Path(data) / "rollcall.db"
        self.started_with.append(data)
        if not db.is_file() or not db.stat().st_size:
            self.on_empty = True
            return
        self.app = {"running": True, "data": data}
        self.rows += 1
        aside = db.with_name("aside")
        c = sqlite3.connect(db)
        c.execute("PRAGMA wal_autocheckpoint=0")
        c.execute("INSERT INTO audit_events VALUES (?, ?)", (f"a{self.rows}", f"h{self.rows}"))
        c.commit()
        shutil.copyfile(f"{db}-wal", aside)
        shutil.copyfile(db, f"{aside}.db")
        c.close()
        os.replace(f"{aside}.db", db)
        os.replace(aside, f"{db}-wal")
        assert Path(f"{db}-wal").stat().st_size > 0

    def get_json(self, url: str) -> dict | None:
        if not self.app or not self.app["running"] or self.up_leaves_it_ill:
            return None
        return {"ok": True, "db_ok": True, "scheduler_running": True, "scheduler_lock": "held", "commit": SHA}

    # ---- the commands ----

    def run(self, cmd: list[str], env=None, timeout=0) -> subprocess.CompletedProcess:
        self.commands.append(cmd)
        if self.fail_at:
            self.fail_at -= 1
            if not self.fail_at:
                return subprocess.CompletedProcess(cmd, 1, "", f"boom MASTER={SECRET}")
        code, out = self.answer(cmd, env or {})
        return subprocess.CompletedProcess(cmd, code, out if not code else "", "" if not code else out)

    def answer(self, cmd: list[str], env: dict) -> tuple[int, str]:
        match cmd[:3]:
            case ["docker", "inspect", _]:
                if self.app is None:
                    return 1, "Error: No such container"
                return 0, json.dumps({"id": "x", "running": self.app["running"], "image": IMAGE, "tag": "rcmove:rcmove-prod",
                                      "sha": SHA, "mounts": [{"Source": self.app["data"], "Destination": "/data"}]})
            case ["docker", "image", "inspect"]:
                return 0, f"{IMAGE} {SHA}\n"
            case ["docker", "compose", _]:
                if not (Path(env["ROLLCALL_HOME"]) / ".env").is_file():
                    return 1, "env file not found"
                return 0, json.dumps({"services": {"rollcall": {"volumes": [
                    {"source": f"{env['ROLLCALL_HOME']}/var", "target": "/data"}]}}})
            case ["docker", "stop", self.s.container]:
                self.app["running"] = False
                return 0, ""
            case ["docker", "start", self.s.container]:
                if not Path(self.app["data"]).is_dir():
                    return 1, "not a directory"
                self.start(self.app["data"])
                return 0, ""
            case ["standee", "up", _]:
                assert "--no-wait" in cmd and "--no-build" in cmd and env["GIT_SHA"] == SHA
                assert ("--name" in cmd) is not self.s.live and cmd[2] == str(self.s.clone)
                if self.lock_busy:
                    self.lock_busy -= 1
                    return 1, "another standee command holds the lock (x); waited 60s"
                home = Path(env["ROLLCALL_HOME"])
                if not (home / ".env").is_file() or not (home / "var").is_dir():
                    return 1, "env file not found, or not a directory"
                self.start(str(home / "var"))
                return 0, ""
            case ["standee", "exec", _]:
                return 0, ""
            case ["standee", "url", _]:
                return 0, "https://rcmove.example\n"
            case ["standee", "backup", _]:
                to = self.base / "standee" / "backups" / self.s.env / "files" / f"{len(self.commands):06d}.deploy"
                to.mkdir(parents=True)
                if (self.s.clone / ".env").exists():
                    shutil.copy(self.s.clone / ".env", to / ".env")
                return 0, ""
            case ["systemctl", "--user", "daemon-reload"]:
                drop = self.base / "config/systemd/user" / f"{UNIT}.d" / "20-rollcall-home.conf"
                self.unit_loaded = drop.read_text().split("ROLLCALL_HOME=")[1].split()[0] if drop.exists() else ""
                return 0, ""
            case ["systemctl", "--user", "show"]:
                if "--value" in cmd:
                    return 0, "inactive\n"
                extra = f" ROLLCALL_HOME={self.unit_loaded}" if self.unit_loaded else ""
                return 0, f"LoadState=loaded\nActiveState={self.unit_state}\nEnvironment=PATH=/bin A=b{extra}\n"
            case ["git", "-C", _]:
                return (0, SHA + "\n") if "rev-parse" in cmd else (0, "")
        raise AssertionError(f"not expected: {cmd}")

    # ---- driving and judging ----

    def go(self, what: str, stop_after: int = 0) -> int | None:
        """One run; None when it was killed after its `stop_after`-th step. self.steps: the steps that ended."""
        self.steps: list[str] = []

        def after(name):
            self.steps.append(name)
            if len(self.steps) == stop_after:
                raise Killed(name)

        mover = self.M.Mover(self.s, after)
        try:
            return mover.go(what)
        except Killed:
            return None

    def judge(self, at: Path) -> None:
        """Everything is in `at`, runs there, and nothing was lost, doubled or left behind."""
        other = self.s.new if at == self.s.old else self.s.old
        assert self.app == {"running": True, "data": str(at / "var")} and not self.on_empty
        assert not self.db(other).exists() and not (other / ".env").exists()
        want = self.env_text.replace(str(self.s.old / "var"), str(at / "var"))
        assert (at / ".env").read_text() == want and (at / ".env").stat().st_mode & 0o777 == 0o600
        with sqlite3.connect(f"file:{self.db(at)}?mode=ro", uri=True) as c:
            assert c.execute("SELECT id FROM audit_events ORDER BY rowid").fetchall() == [
                (f"a{n}",) for n in range(1, self.rows + 1)]
            assert c.execute("SELECT count(*) FROM tenants").fetchone() == (2,)
        c.close()
        assert (at / "var" / "asset-archive").is_dir() and (at / "var" / "rollcall.db.bak-x").exists()
        assert os.readlink(self.s.clone / ".env") == str(at / ".env")
        assert sorted(p.name for p in self.s.clone.iterdir()) == [".env", "standee.yaml"]  # clean for a release
        moved = at == self.s.new
        assert self.unit_loaded == (str(at) if moved else "")
        assert (self.s.old / "var").is_file() if moved else not (self.s.new / "var").exists()
        assert self.M.rollcall_home.find({}, (self.s.old, self.s.new)) == at


@pytest.fixture
def world(M, tmp_path, monkeypatch):
    made = []

    def make(**kw) -> World:
        made.append(World(M, tmp_path / f"w{len(made)}", monkeypatch, **kw))
        return made[-1]

    return make


# ---- the whole way ----------------------------------------------------------------------------------


def test_move_back_and_move_again(world, capsys):
    w = world()
    assert w.go("move") == 0
    w.judge(w.s.new)
    new = w.s.new
    assert (new / "fixtures" / "example_book.json").read_text() == "{}" and (new / "data").is_dir()
    assert new.stat().st_mode & 0o777 == 0o700 and new.parent.stat().st_mode & 0o777 == 0o700
    assert (new / "var" / "rollcall.db.bak-x").stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(f"file:{new / 'before-move.db'}?immutable=1", uri=True) as c:  # closed: no -wal needed
        assert c.execute("SELECT count(*) FROM audit_events").fetchone() == (1,)
    c.close()
    assert w.go("check") == 0
    assert w.go("back") == 0
    w.judge(w.s.old)
    assert w.go("check") == 0 and "NOT moved" in capsys.readouterr().out
    assert w.go("move") == 0
    w.judge(w.s.new)
    assert w.go("check") == 0


def test_a_second_move_or_back_changes_nothing(world):
    w = world()
    assert w.go("back") == 0  # nothing to take back: the app is not even stopped
    assert w.started_with == [str(w.s.old / "var")]
    w.judge(w.s.old)
    for what, at in (("move", w.s.new), ("back", w.s.old)):
        assert w.go(what) == 0
        starts, copy = list(w.started_with), (w.s.new / "before-move.db").read_bytes()
        assert w.go(what) == 0
        assert w.started_with == starts and (w.s.new / "before-move.db").read_bytes() == copy
        w.judge(at)


def steps_of(world, what: str) -> list[str]:
    w = world()
    if what == "back":
        assert w.go("move") == 0
    assert w.go(what) == 0
    return w.steps


@pytest.mark.parametrize("what", ["move", "back"])
@pytest.mark.parametrize("then", ["move", "back"])
def test_stopped_after_any_step_it_goes_on_or_goes_back(world, what, then):
    names = steps_of(world, what)
    assert len(names) >= 10
    for n in range(1, len(names) + 1):
        w = world()
        if what == "back":
            assert w.go("move") == 0
        assert w.go(what, stop_after=n) is None, names[n - 1]
        assert w.go(then) == 0, f"{what} killed after {names[n - 1]!r}, then {then}"
        w.judge(w.s.new if then == "move" else w.s.old)
        assert w.go("check") == 0, names[n - 1]


@pytest.mark.parametrize("what", ["move", "back"])
@pytest.mark.parametrize("then", ["move", "back"])
def test_when_any_one_command_fails_it_stops_there_and_both_ways_out_work(world, capsys, what, then):
    n = 0
    while True:
        n += 1
        w = world()
        if what == "back":
            assert w.go("move") == 0
        capsys.readouterr()
        w.commands, w.fail_at = [], n
        code = w.go(what)
        said = capsys.readouterr().out
        if w.fail_at:  # fewer commands than n: every one of them has had its turn
            assert code == 0 and n > 15
            return
        failed = w.commands[n - 1]
        assert code == 1 and "STOP:" in said and SECRET not in said, failed
        # nothing after it: only what the last words ask
        assert all(c[:2] == ["docker", "inspect"] or "show" in c for c in w.commands[n:]), (failed, w.commands[n:])
        assert w.go(then) == 0, f"{failed} failed in {what}, then {then}"
        w.judge(w.s.new if then == "move" else w.s.old)


def test_a_kill_in_the_middle_of_a_write_leaves_nothing_in_the_way(world, M, monkeypatch):
    for what in ("move", "back"):
        w = world()
        assert w.go("move", stop_after=4 if what == "move" else 0) in (0, None)
        for part in (w.s.new / ".before-move.db.part", w.s.old / "..env.part", w.s.new / "..env.part",
                     w.s.old / ".var.part", w.s.clone / "..env.part"):
            part.write_text("half")
        assert w.go(what) == 0
        w.judge(w.s.new if what == "move" else w.s.old)


def test_the_copy_from_before_is_never_replaced_once_the_app_may_have_run_at_the_new_place(world):
    w = world()
    assert w.go("move") == 0
    copy = (w.s.new / "before-move.db").read_bytes()
    w.app["running"] = False  # it died there; the operator starts `move` again
    assert w.go("move") == 0
    assert (w.s.new / "before-move.db").read_bytes() == copy
    w.judge(w.s.new)


# ---- what makes it stop -----------------------------------------------------------------------------


def refused(w: World, what: str, capsys, *words: str) -> None:
    """The run stops with these words and nothing has moved or stopped."""
    before = {p: p.lstat().st_mtime_ns for p in w.base.rglob("*") if "locks" not in p.parts and p.is_file()}
    starts = list(w.started_with)
    assert w.go(what) == 1
    said = capsys.readouterr().out
    assert "STOP:" in said and "This run changed nothing." in said, said
    for word in words:
        assert word in said, said
    after = {p: p.lstat().st_mtime_ns for p in w.base.rglob("*") if "locks" not in p.parts and p.is_file()}
    assert after == before and w.started_with == starts
    assert not [c for c in w.commands if c[1] in ("stop", "start", "up")]


def test_the_database_in_both_places_or_in_neither(world, capsys):
    w = world()
    (w.s.new / "var").mkdir(parents=True)
    (w.s.new / "var" / "rollcall.db").write_bytes(b"another")
    refused(w, "move", capsys, "in both places", str(w.s.old), str(w.s.new))
    refused(w, "back", capsys, "in both places")
    w = world()
    w.db(w.s.old).write_bytes(b"")
    refused(w, "move", capsys, "in neither place")


def test_something_already_at_the_new_place(world, capsys):
    w = world()
    (w.s.new / "var").mkdir(parents=True)
    (w.s.new / "var" / "rollcall.db").write_bytes(b"")  # an empty database is somebody's mistake, not a free place
    refused(w, "move", capsys, "is there already")
    shutil.rmtree(w.s.new / "var")
    (w.s.new / ".env").write_text("X=1\n")
    refused(w, "move", capsys, "exactly one place")
    (w.s.new / ".env").unlink()
    (w.s.new / "var").mkdir()  # an empty folder, as docker makes one, gives way
    assert w.go("move") == 0
    w.judge(w.s.new)


def test_a_clone_image_or_mount_that_does_not_fit(world, capsys, monkeypatch):
    for ask, answer, words in ((["git", "-C"], "d" * 40, "the clone is at dddd"),
                               (["docker", "image"], f"sha256:other {SHA}", "a start would change the code"),
                               (["docker", "compose"], json.dumps({"services": {"r": {"volumes": [
                                   {"source": "/clone/var", "target": "/data"}]}}}), "does not take the live data from")):
        w = world()
        real = w.answer
        w.answer = lambda cmd, env, ask=ask, answer=answer, real=real: \
            (0, answer) if cmd[:2] == ask else real(cmd, env)
        refused(w, "move", capsys, words)


def test_the_backup_running_an_ill_app_and_the_clock(world, capsys, monkeypatch):
    w = world()
    w.unit_state = "activating"
    refused(w, "move", capsys, "wait until the backup has ended")
    w = world()
    w.up_leaves_it_ill = True
    refused(w, "move", capsys, "not well before the move")
    w = world(live=True)
    w.now = w.now.replace(day=28, hour=10)  # a Monday, the market open
    refused(w, "move", capsys, "the market is open")
    w.now = w.now.replace(hour=3, minute=20)
    refused(w, "move", capsys, "nightly backup")


@pytest.mark.parametrize("when,closed", [
    ("2026-12-28 06:14", False), ("2026-12-28 06:15", True), ("2026-12-28 12:59", True), ("2026-12-28 13:00", False),
    ("2026-12-27 10:00", False), ("2026-12-27 03:14", False), ("2026-12-27 03:15", True), ("2026-12-29 05:29", True),
    ("2026-12-29 05:30", False), ("2026-12-28 21:00", False), ("2026-12-29 02:30", False)])
def test_the_hours_in_which_the_app_is_not_stopped(M, when, closed):
    assert bool(M.closed_hours(dt.datetime.fromisoformat(when).replace(tzinfo=M.PACIFIC))) is closed


def test_an_app_that_is_down_is_helped_at_any_hour(world):
    n = steps_of(world, "move").index("rename var") + 1
    for then in ("move", "back"):
        w = world()
        assert w.go("move", stop_after=n) is None and not w.app["running"]
        w.now = w.now.replace(day=28, hour=10)
        w.s = dataclasses.replace(w.s, live=True)
        assert w.go(then) == 0


def test_a_release_that_holds_either_lock_wins(world, capsys):
    for name in ("checkout.lock", "deploy.lock"):
        w = world()
        w.s.locks.mkdir()
        with open(w.s.locks / name, "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            for what in ("move", "check", "back"):
                assert w.go(what) == 75 and w.commands == []
        assert w.go("move") == 0


def test_no_release_gets_a_lock_while_it_moves(world, M, monkeypatch):
    w, tried = world(), []

    def after(name):
        for lock in ("checkout.lock", "deploy.lock"):
            with open(w.s.locks / lock) as f, pytest.raises(BlockingIOError):
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            tried.append(name)

    assert M.Mover(w.s, after).go("move") == 0 and len(tried) > 20


def test_somebody_else_has_the_database_open(world, capsys):
    w = world()
    held = subprocess.Popen([sys.executable, "-c", "import sys; f = open(sys.argv[1]); print(1, flush=True); sys.stdin.read()",
                             str(w.db(w.s.old))], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        held.stdout.readline()
        assert w.go("move") == 1
        said = capsys.readouterr().out
        assert f"processes {held.pid} still have" in said and "the app is DOWN" in said and "Go back with `back`" in said
        assert w.db(w.s.old).exists() and not (w.s.new / "before-move.db").exists()
    finally:
        held.communicate(b"")
    assert w.go("back") == 0
    w.judge(w.s.old)


def test_an_app_that_does_not_come_up_is_taken_back(world, capsys):
    w = world()
    real = w.start
    w.start = lambda data: (real(data), setattr(w, "up_leaves_it_ill", data.startswith(str(w.s.new))))
    assert w.go("move") == 1
    assert "time to go back" in capsys.readouterr().out
    assert w.go("back") == 0
    w.judge(w.s.old)


def test_standees_lock_is_waited_for(world, M, monkeypatch):
    monkeypatch.setattr(M, "GIVE_UP_S", 60)
    w = world()
    w.lock_busy = 3
    assert w.go("move") == 0
    w.judge(w.s.new)


def test_a_marker_is_never_mistaken_for_a_file_of_somebody_else(world, capsys):
    w = world()
    assert w.go("move") == 0
    (w.s.old / "var").write_text("mine\n")
    assert w.go("move") == 1 and "is not the note this leaves" in capsys.readouterr().out
    assert (w.s.old / "var").read_text() == "mine\n"


# ---- check ------------------------------------------------------------------------------------------


def test_check_says_go_back_for_a_database_that_is_not_the_one(world, M, capsys):
    w = world()
    assert w.go("move") == 0
    with sqlite3.connect(w.db(w.s.new)) as c:  # healthy, but another history: health alone would say ok
        c.execute("UPDATE audit_events SET hash = 'other'")
    c.close()
    assert w.go("check") == M.GO_BACK
    assert "FAIL: the same accounts and audit row" in (out := capsys.readouterr().out) and "run `back`" in out


def test_check_says_repair_when_the_backup_has_no_or_another_settings_file(world, M, capsys):
    w = world()
    assert w.go("move") == 0
    (w.s.clone / ".env").unlink()
    assert w.go("check") == M.REPAIR and "the settings file is not in it" in capsys.readouterr().out
    (w.s.clone / ".env").write_text("OTHER=1\n")
    assert w.go("check") == M.REPAIR and "is not the live one" in capsys.readouterr().out


def test_nothing_prints_a_setting(world, capsys):
    w = world()
    for what in ("move", "check", "back"):
        assert w.go(what) == 0
    assert SECRET not in capsys.readouterr().out


# ---- the arguments ----------------------------------------------------------------------------------


GOOD = {"old": "/tmp/r/old", "new": "/tmp/r/new", "env": "rcmove-prod", "container": "rcmove-prod-rollcall-1",
        "port": "18020", "clone": "/tmp/r/clone", "locks": "/tmp/r/locks", "unit": "standin.service"}


def args(**change) -> list[str]:
    return [w for k, v in {**GOOD, **change}.items() if v is not None for w in (f"--{k}", v)]


@pytest.fixture
def never(M, monkeypatch):
    """A mover that must not even be made."""
    monkeypatch.setattr(M, "Mover", lambda s: pytest.fail(f"it would have run on {s}"))
    monkeypatch.setattr(M.signal, "signal", lambda *a: None)
    return M


@pytest.mark.parametrize("name", list(GOOD))
def test_a_rehearsal_has_no_default(never, capsys, name):
    assert never.main(["move", "--rehearsal", *args(**{name: None})]) == 1
    assert f"--{name}" in capsys.readouterr().out


def test_a_rehearsal_never_reaches_a_live_thing(never, capsys):
    home = str(Path.home())
    for change in ({"env": "rollcall-prod"}, {"container": "rollcall-prod-rollcall-1"}, {"port": "8020"}, {"port": "8030"},
                   {"unit": "standee-backup.service"}, {"env": "rollcall-staging", "container": "rollcall-staging-rollcall-1"},
                   {"old": f"{home}/rollcall"}, {"new": f"{home}/live-data/rollcall/x"}, {"new": f"{home}/live-data"},
                   {"clone": f"{home}/rollcall-deploy"}, {"locks": f"{home}/.local/state/rollcall-cd"}, {"old": home},
                   {"new": "/tmp/r/old/in"}, {"old": "relative"}, {"unit": "../x.service"}, {"container": "other-1"}):
        assert never.main(["move", "--rehearsal", *args(**change)]) == 1, change
        assert "STOP:" in capsys.readouterr().out


def test_live_takes_no_other_setting_and_one_of_both_is_needed(never, capsys):
    assert never.main(["move", "--live", "--port", "1"]) == 1
    for bad in (["move"], ["move", "--live", "--rehearsal"]):
        with pytest.raises(SystemExit):
            never.main(bad)
    assert never.LIVE.env == "rollcall-prod" and (never.LIVE.old, never.LIVE.new) == never.rollcall_home.PLACES


def test_a_good_rehearsal_gets_exactly_what_was_given(M, monkeypatch):
    got = []
    monkeypatch.setattr(M.signal, "signal", lambda *a: None)
    monkeypatch.setattr(M, "Mover", lambda s: got.append(s) or type("X", (), {"go": lambda self, what: 0})())
    assert M.main(["back", "--rehearsal", *args()]) == 0
    assert {k: str(getattr(got[0], k)) for k in GOOD} == GOOD and got[0].live is False
