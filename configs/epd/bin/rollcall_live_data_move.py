#!/usr/bin/env python3
"""Move RollCall's live data (var/ with the database, .env) out of its code folder, check it, or take it back.

    rollcall_live_data_move.py move  --live        stop the app, rename, start it at the new place
    rollcall_live_data_move.py check --live        is everything right where the data is now? (makes one backup)
    rollcall_live_data_move.py back  --live        rename back, start it at the old place, from any half-done state
    rollcall_live_data_move.py move  --rehearsal --old DIR --new DIR --env NAME --container NAME --port N
                                     --clone DIR --locks DIR --unit NAME.service

--live is ~/rollcall -> ~/live-data/rollcall on rollcall-prod and takes no other setting. --rehearsal needs every
setting and refuses any that is, or lies in or around, a live one: nothing of it has a default.

Each step first reads what is there (the files, the container, the unit) and does only what is still missing, so
`move` and `back` can be started again after a stop, a crash or a kill at any point, and `back` also takes a
half-done `move` back. The note it keeps (<locks>/live-data-move-<env>.json: which image ran, how many accounts,
the last audit row's id and hash) is only compared with, never used to decide what is done.

It holds both release locks for the whole run, so no release and no undo can start; a release that comes meanwhile
exits 75 and tries again. The home itself is found as the release tools find it (rollcall_home): the renamed folder
is the switch. Every standee call gets ROLLCALL_HOME. The nightly backup's unit runs standee on its own, so `move`
gives it the variable by a drop-in and `back` takes it away.

`standee up` runs with --no-wait on purpose: with --wait a start that fails makes standee go back to the previous
release's image and point the environment's tag at it. Here a failed start must change no image; this waits itself.

Works before and after RollCall drops the fixtures/ and data/ mounts and moves its settings files: both folders are
always made at the new place (a release from before that change mounts them), and what the backup takes from the
clone is read from its standee.yaml.

Prints no setting's value. Exit: 0 done; 1 stopped (says what is where and what to do next); 3 `check`: go back;
4 `check`: repair forward, the data is safe; 75 a release holds a lock, nothing was changed.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))

import rollcall_home  # noqa: E402
import rollcall_release_db  # noqa: E402

BUSY, GO_BACK, REPAIR = 75, 3, 4
#: The app must answer this long after it was stopped (or after a start was tried); else it is time to go back.
GIVE_UP_S = 5 * 60
POLL_S = 1.0
LOCK_PAUSE_S = 5
STANDEE_BUSY = "another standee command holds the lock"
GiB = 1 << 30
MARKER = "RollCall's live data moved out of this folder to {new}/var\n"
DROP_IN = "20-rollcall-home.conf"
RELEASE_UNIT = "wt-deploy-release-rollcall.service"
PACIFIC = ZoneInfo("America/Los_Angeles")
REVISION = "org.opencontainers.image.revision"
INSPECT = ('{"id":{{json .Id}},"running":{{json .State.Running}},"image":{{json .Image}},'
           '"tag":{{json .Config.Image}},"sha":{{json (index .Config.Labels "' + REVISION + '")}},'
           '"mounts":{{json .Mounts}}}')


class Stop(RuntimeError):
    """Something is not as expected: nothing after this point is done."""


class Busy(Stop):
    """A release holds one of the locks: nothing was changed."""


@dataclass(frozen=True)
class Settings:
    old: Path
    new: Path
    env: str
    container: str
    port: int
    clone: Path
    locks: Path
    unit: str
    live: bool


LIVE = Settings(old=rollcall_home.PLACES[0], new=rollcall_home.PLACES[1], env="rollcall-prod",
                container="rollcall-prod-rollcall-1", port=8020, clone=Path.home() / "rollcall-deploy",
                locks=Path.home() / ".local" / "state" / "rollcall-cd", unit="standee-backup.service", live=True)


# ---------------------------------------------------------------- the outside world --
# Each of these is replaced by a fake in tests/test_epd/test_rollcall_live_data_move.py.

def run(cmd: list[str], env: dict[str, str] | None = None, timeout: float = 600) -> subprocess.CompletedProcess:
    """Run `cmd` and take in what it says. Its output is never printed as it is: it may hold settings."""
    try:
        return subprocess.run(cmd, text=True, capture_output=True, env=env, timeout=timeout)
    except FileNotFoundError as e:
        raise Stop(f"`{cmd[0]}` is not on this machine's PATH") from e
    except subprocess.TimeoutExpired as e:
        raise Stop(f"`{' '.join(cmd[:3])}` did not end within {timeout:.0f} s") from e


def get_json(url: str) -> dict | None:
    """The JSON object `url` answers with, or None when it does not (yet)."""
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            body = json.loads(resp.read().decode() or "null")
    except (urllib.error.URLError, OSError, ValueError):
        return None
    return body if isinstance(body, dict) else None


def pacific_now() -> dt.datetime:
    return dt.datetime.now(PACIFIC)


def say(text: str) -> None:
    print(f"[{pacific_now():%H:%M:%S}] {text}", flush=True)


# -------------------------------------------------------------------------- helpers --

def closed_hours(now: dt.datetime) -> str | None:
    """Why the app may not be stopped at `now` (Pacific time), else None."""
    t = now.time()
    if dt.time(3, 15) <= t < dt.time(5, 30):
        return "3:15 to 5:30 AM PST belongs to the nightly backup and the copy off this machine"
    if now.weekday() < 5 and dt.time(6, 15) <= t < dt.time(13, 0):  # from 15 minutes before the open
        return "the market is open or about to open (weekdays 6:15 AM to 1:00 PM PST)"
    return None


def kind_of(path: Path) -> str:
    """none | file | dir | link | other, without following a link."""
    try:
        mode = path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return "none"
    if stat.S_ISLNK(mode):
        return "link"
    return "file" if stat.S_ISREG(mode) else "dir" if stat.S_ISDIR(mode) else "other"


def fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def put_file(path: Path, data: bytes, mode: int = 0o600) -> None:
    """`path` with exactly `data`, whole or not at all."""
    part = path.with_name(f".{path.name}.part")
    with contextlib.suppress(FileNotFoundError):
        part.unlink()  # what a killed run left
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(part, mode)
    os.replace(part, path)
    fsync_dir(path.parent)


def rename(src: Path, dst: Path) -> None:
    os.rename(src, dst)
    fsync_dir(src.parent)
    fsync_dir(dst.parent)


@contextlib.contextmanager
def both_locks(folder: Path) -> Iterator[None]:
    """The release tools' two locks (rollcall_cd_deploy.CHECKOUT_LOCK, epd_loop.DEPLOY_LOCK), without waiting."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    held: list[int] = []
    try:
        for name in ("checkout.lock", "deploy.lock"):
            fd = os.open(folder / name, os.O_RDWR | os.O_CREAT, 0o600)
            held.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise Busy(f"a release, or another run of this, holds {folder / name}") from e
        yield
    finally:
        for fd in held:
            os.close(fd)


# ------------------------------------------------------------------------- the mover --

class Mover:
    """One run of move, check or back. `after_step(name)` is called after every step (the tests stop it there)."""

    def __init__(self, s: Settings, after_step: Callable[[str], None] = lambda name: None):
        self.s = s
        self.after_step = after_step
        self.changed = False          # this run has changed something
        self.down_since: float | None = None
        self.sha = ""

    # ---- running and reporting ----

    def step(self, name: str, fn: Callable[[], str | None]) -> None:
        """Do one step; `fn` says what it did, None when it was done already."""
        did = fn()
        if did:
            self.changed = True
        say(f"{name}: {did or 'nothing to do'}")
        self.after_step(name)

    def hide(self, text: str) -> str:
        """`text` without any value of the settings file (compose quotes a line it cannot read)."""
        for home in (self.s.old, self.s.new):
            with contextlib.suppress(OSError):
                for line in (home / ".env").read_text(errors="replace").splitlines():
                    value = line.partition("=")[2].strip().strip("'\"") if "=" in line else ""
                    if len(value) >= 4:
                        text = text.replace(value, "<hidden>")
        return text

    def tail(self, r: subprocess.CompletedProcess) -> str:
        lines = [ln.strip() for ln in f"{r.stdout}\n{r.stderr}".splitlines() if ln.strip()]
        return self.hide(" | ".join(lines[-3:]))[:600] or "it said nothing"

    def tool_env(self, home: Path) -> dict[str, str]:
        path = os.pathsep.join([str(Path.home() / ".local" / "bin"), os.environ.get("PATH", ""), "/usr/bin", "/bin"])
        return {**os.environ, "PATH": path, "ROLLCALL_HOME": str(home), "GIT_SHA": self.sha}

    # ---- what is there ----

    def home(self) -> Path:
        """The one of the two places that holds the database."""
        try:
            return rollcall_home.find({}, (self.s.old, self.s.new))
        except rollcall_home.HomeRefused as e:
            raise Stop(str(e)) from e

    def settings_home(self) -> Path:
        """The one of the two places that holds .env."""
        kinds = {h: kind_of(h / ".env") for h in (self.s.old, self.s.new)}
        found = [h for h, k in kinds.items() if k == "file"]
        if len(found) != 1 or set(kinds.values()) - {"file", "none"}:
            raise Stop(f"the settings file must be a real file in exactly one place: "
                       f"{', '.join(f'{h}/.env is {k}' for h, k in kinds.items())}")
        return found[0]

    def app(self) -> dict | None:
        """The app's container ({id, running, image, tag, sha, data: what it has at /data}); None when there is none."""
        r = run(["docker", "inspect", "--type", "container", "--format", INSPECT, self.s.container])
        if r.returncode != 0:
            if "no such" in r.stderr.lower():
                return None
            raise Stop(f"`docker inspect {self.s.container}` exited {r.returncode}")
        got = json.loads(r.stdout)
        got["data"] = next((m.get("Source") for m in got.pop("mounts") or [] if m.get("Destination") == "/data"), None)
        if got["data"] not in {str(h / "var") for h in (self.s.old, self.s.new)}:
            raise Stop(f"the container {self.s.container} has {got['data'] or 'nothing'} at /data, neither of the two places")
        return got

    def runs_on(self, home: Path) -> bool:
        app = self.app()
        return bool(app and app["running"] and app["data"] == str(home / "var"))

    def health_problem(self) -> str | None:
        body = get_json(f"http://127.0.0.1:{self.s.port}/api/health")
        if body is None:
            return "the app does not answer"
        want = {"ok": True, "db_ok": True, "scheduler_running": True, "scheduler_lock": "held", "commit": self.sha}
        wrong = [k for k, v in want.items() if body.get(k) != v]
        return f"/api/health is not as expected in: {', '.join(wrong)}" if wrong else None

    # ---- step 1: ready ----

    def check_same_commit(self) -> None:
        """What runs, the clone and the image a start would use are one commit; self.sha is it."""
        r = run(["git", "-C", str(self.s.clone), "rev-parse", "HEAD"])
        self.sha = r.stdout.strip()
        if r.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", self.sha):
            raise Stop(f"{self.s.clone} is not a checkout at a commit")
        note, app = self.note_kept(), self.app()
        tag = app["tag"] if app else note.get("tag")
        if not tag:
            raise Stop(f"there is no container {self.s.container} and no note of its image: start it once by a release")
        r = run(["docker", "image", "inspect", "--format", "{{.Id}} {{index .Config.Labels \"" + REVISION + "\"}}", tag])
        words = r.stdout.split()
        if r.returncode != 0 or len(words) != 2:
            raise Stop(f"the image {tag} is missing or does not say its commit")
        if words[1] != self.sha:
            raise Stop(f"the image {tag} is commit {words[1][:12]}, the clone is at {self.sha[:12]}")
        if app and app["image"] != words[0]:
            raise Stop(f"the container does not run the image {tag} names now; a start would change the code")

    def check_mount(self, home: Path) -> None:
        """Compose itself says that this commit, told `home`, has `home`/var at /data."""
        import yaml  # the host's python3 has it

        spec = yaml.safe_load((self.s.clone / "standee.yaml").read_text()) or {}
        files = ((spec.get("tiers") or {}).get("prod") or {}).get("compose") or spec.get("compose") or []
        cmd = ["docker", "compose", "--project-directory", str(self.s.clone)]
        for f in [files] if isinstance(files, str) else files:
            cmd += ["-f", str(self.s.clone / f)]
        r = run([*cmd, "config", "--format", "json"], env=self.tool_env(home))
        if r.returncode != 0:
            raise Stop(f"`docker compose config` exited {r.returncode}: {self.hide(r.stderr.strip()[-300:])}")
        sources = [v.get("source") for svc in (json.loads(r.stdout).get("services") or {}).values()
                   for v in svc.get("volumes") or [] if v.get("target") == "/data"]
        if sources != [str(home / "var")]:
            raise Stop(f"this commit does not take the live data from ROLLCALL_HOME (it would mount {sources})")

    def unit_env(self) -> dict[str, str]:
        r = run(["systemctl", "--user", "show", "-p", "LoadState", "-p", "ActiveState", "-p", "Environment", self.s.unit])
        got = dict(ln.split("=", 1) for ln in r.stdout.splitlines() if "=" in ln)
        if r.returncode != 0 or got.get("LoadState") != "loaded":
            raise Stop(f"the backup's unit {self.s.unit} is not there")
        env = dict(w.split("=", 1) for w in shlex.split(got.get("Environment", "")) if "=" in w)
        return {**env, "": got.get("ActiveState", "")}

    def check_quiet(self) -> None:
        """Neither the backup nor a release is running."""
        if (state := self.unit_env()[""]) not in ("inactive", "failed"):
            raise Stop(f"{self.s.unit} is {state}: wait until the backup has ended")
        if self.s.live:
            r = run(["systemctl", "--user", "show", "-p", "ActiveState", "--value", RELEASE_UNIT])
            if r.returncode != 0 or r.stdout.strip() not in ("inactive", "failed"):
                raise Stop(f"{RELEASE_UNIT} is {r.stdout.strip() or 'unreadable'}: wait until the release has ended")

    def check_clock(self, src: Path) -> None:
        """An app that answers is not stopped at a bad hour. One that is down, or not to be stopped, may always
        be helped."""
        why = closed_hours(pacific_now()) if self.s.live else None
        if why and self.runs_on(src) and self.health_problem() is None:
            raise Stop(f"not now: {why}")

    def check_free(self, src: Path, dst: Path) -> None:
        """What `src` still holds has a free name at `dst`: nothing is ever overwritten."""
        for var in (src / "var", dst / "var"):
            if kind_of(var) == "file" and not self.is_marker(var):
                raise Stop(f"{var} is a file, and is not the note this leaves")
        for name in ("var", ".env"):
            there = kind_of(dst / name)
            if kind_of(src / name) == "none" or self.is_marker(src / name) or self.is_marker(dst / name):
                continue
            if there != "none" and not (there == "dir" and not any((dst / name).iterdir())):
                raise Stop(f"{dst / name} is there already ({there}); it is not clear which one is right")

    # ---- the note ----

    @property
    def note_file(self) -> Path:
        return self.s.locks / f"live-data-move-{self.s.env}.json"

    def note_kept(self) -> dict:
        try:
            got = json.loads(self.note_file.read_text())
        except (FileNotFoundError, ValueError):
            return {}
        return got if isinstance(got, dict) else {}

    @staticmethod
    def read_note(conn: sqlite3.Connection) -> dict:
        row = conn.execute("SELECT id, hash FROM audit_events ORDER BY rowid DESC LIMIT 1").fetchone()
        accounts = conn.execute("SELECT count(*) FROM tenants").fetchone()[0]
        if not accounts:
            raise Stop("the database holds no account: this is not the live one")
        return {"accounts": accounts, "audit": list(row) if row else None}

    def take_note(self, closed: bool) -> str:
        """Note what must come back: from the running app's database (read-only), or the closed one."""
        db = self.home() / rollcall_home.DB
        mode = "immutable=1" if closed else "mode=ro"
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db}?{mode}", uri=True, timeout=10)) as conn:
                note = self.read_note(conn)
        except sqlite3.Error as e:
            raise Stop(f"{db} cannot be read ({type(e).__name__})") from e
        app, kept = self.app(), self.note_kept()
        note["tag"] = app["tag"] if app else kept.get("tag")
        put_file(self.note_file, json.dumps(note).encode())
        return "accounts and the last audit row, to compare after the start"

    # ---- the steps ----

    def make_new_place(self) -> str | None:
        did = []
        new = self.s.new
        if kind_of(new.parent) == "none":
            new.parent.mkdir(mode=0o700, parents=True)
            did.append("its parent")
        for folder in (new, new / "fixtures", new / "data"):
            if kind_of(folder) == "none":
                folder.mkdir(mode=0o700 if folder == new else 0o755)
                did.append(folder.name)
        if stat.S_IMODE(new.stat().st_mode) != 0o700:
            new.chmod(0o700)
            did.append("rights 0700")
        old_books = self.s.old / "fixtures"
        for book in sorted(old_books.iterdir()) if kind_of(old_books) == "dir" else []:
            to = new / "fixtures" / book.name
            if kind_of(book) == "file" and (kind_of(to) != "file" or to.read_bytes() != book.read_bytes()):
                put_file(to, book.read_bytes(), 0o644)
                did.append(book.name)
        return f"made {', '.join(did)} in {new}" if did else None

    def stop_app(self) -> str | None:
        app = self.app()
        if not app or not app["running"]:
            return None
        self.changed = True
        self.down_since = time.monotonic()
        r = run(["docker", "stop", self.s.container])
        app = self.app()
        if app and app["running"]:
            raise Stop(f"`docker stop {self.s.container}` did not stop it (exit {r.returncode})")
        return "stopped"

    def close_db(self) -> str:
        """Nobody has the database open, and everything in the -wal is in the file itself."""
        db = self.home() / rollcall_home.DB
        if held := rollcall_release_db.holders(db):
            raise Stop(f"processes {', '.join(map(str, held))} still have {db} open")
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db}?mode=rw", uri=True, timeout=10)) as conn:
                busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        except sqlite3.Error as e:
            raise Stop(f"{db} could not be closed cleanly ({type(e).__name__})") from e
        if busy or kind_of(Path(f"{db}-wal")) != "none":
            raise Stop(f"{db} still has a -wal beside it: somebody has it open")
        return "nobody has it open, the -wal is in the file"

    def keep_copy(self) -> str | None:
        """The closed database as it is before the move. Made only while it is at the old place: once the app may
        have run at the new one, the copy there is the only one from before and stays as it is."""
        db, copy = self.s.old / rollcall_home.DB, self.s.new / "before-move.db"
        if self.home() != self.s.old:
            return None
        st = db.stat()
        if kind_of(copy) == "file" and (copy.stat().st_size, copy.stat().st_mtime_ns) == (st.st_size, st.st_mtime_ns):
            return None
        part = copy.with_name(".before-move.db.part")
        with contextlib.suppress(FileNotFoundError):
            part.unlink()
        shutil.copyfile(db, part)
        os.chmod(part, 0o600)
        fd = os.open(part, os.O_RDONLY)
        os.fsync(fd)
        os.close(fd)
        if part.stat().st_size != st.st_size:
            raise Stop(f"the copy {part} is not whole")
        os.utime(part, ns=(st.st_atime_ns, st.st_mtime_ns))
        rename(part, copy)
        return f"{copy} ({st.st_size / GiB:.1f} GiB)"

    def is_marker(self, path: Path) -> bool:
        return kind_of(path) == "file" and path.read_bytes() == MARKER.format(new=self.s.new).encode()

    def rename_over(self, name: str, src: Path, dst: Path) -> str | None:
        """`src`/name becomes `dst`/name on the same disk; an empty folder there (docker makes one) gives way."""
        if kind_of(src / name) == "none" or (name == "var" and self.is_marker(src / name)):
            return None
        if kind_of(dst / name) == "dir":
            (dst / name).rmdir()  # only ever succeeds on an empty one
        if kind_of(dst / name) != "none":
            raise Stop(f"{dst / name} is there already")
        rename(src / name, dst / name)
        return f"{src / name} -> {dst / name}"

    def only_mine(self, home: Path) -> str | None:
        """The database, every old copy beside it and .env: readable by the owner only."""
        did = []
        for f in [home / ".env", *sorted((home / "var").glob("rollcall.db*"))]:
            if kind_of(f) == "file" and stat.S_IMODE(f.stat().st_mode) != 0o600:
                f.chmod(0o600)
                did.append(f.name)
        return f"0600 now: {', '.join(did)}" if did else None

    def put_marker(self) -> str | None:
        """A plain file where var/ was: nothing can start on, or read, the old path any more."""
        at = self.s.old / "var"
        if self.is_marker(at):
            return None
        if kind_of(at) == "dir":
            at.rmdir()
        if kind_of(at) != "none":
            raise Stop(f"{at} is there and is not the note this leaves")
        put_file(at, MARKER.format(new=self.s.new).encode(), 0o644)
        return f"{at} is a plain file now"

    def take_marker(self) -> str | None:
        at = self.s.old / "var"
        if not self.is_marker(at):
            return None
        at.unlink()
        return f"the plain file {at} is gone"

    def paths_in_env(self, src: Path, dst: Path) -> str | None:
        """DATABASE_URL holds the full path; the app in its container does not use it, commands on the host do."""
        env = dst / ".env"
        text, was = env.read_bytes(), f"{src / 'var'}/".encode()
        if not (n := text.count(was)):
            return None
        put_file(env, text.replace(was, f"{dst / 'var'}/".encode()))
        return f"paths changed in .env: {n}"

    def link_clone(self, home: Path) -> str | None:
        """What the backup takes from the clone leads to `home`."""
        import yaml  # the host's python3 has it

        backup = (yaml.safe_load((self.s.clone / "standee.yaml").read_text()) or {}).get("backup") or {}
        did = []
        for name in [*(backup.get("files") or []), *(backup.get("cold_files") or [])]:
            link, target = self.s.clone / name, str(home / name)
            part = link.with_name(f".{link.name}.part")
            with contextlib.suppress(FileNotFoundError):
                part.unlink()  # what a killed run left: git would see it, and a release refuses a changed clone
            if kind_of(link) == "link" and os.readlink(link) == target:
                continue
            if kind_of(link) not in ("link", "none"):
                raise Stop(f"{link} is a file of its own, not a link to the live one")
            link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(target, part)
            os.replace(part, link)
            did.append(name)
        return f"{', '.join(did)} in {self.s.clone} lead to {home}" if did else None

    @property
    def drop_in(self) -> Path:
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        return config / "systemd" / "user" / f"{self.s.unit}.d" / DROP_IN

    def tell_backup(self, home: Path | None) -> str | None:
        """The nightly backup's unit has ROLLCALL_HOME=`home` (None: no longer has it), and systemd says so."""
        want = str(home) if home else None
        text = (f"# rollcall_live_data_move.py: until RollCall's own default is the new place, standee needs this.\n"
                f"[Service]\nEnvironment=ROLLCALL_HOME={home}\n").encode()
        there = kind_of(self.drop_in)
        right = there == "none" if home is None else (there == "file" and self.drop_in.read_bytes() == text)
        if right and self.unit_env().get("ROLLCALL_HOME") == want:
            return None
        if home is None:
            with contextlib.suppress(FileNotFoundError):
                self.drop_in.unlink()
            with contextlib.suppress(OSError):  # other drop-ins live there too: only an empty folder goes
                self.drop_in.parent.rmdir()
        else:
            self.drop_in.parent.mkdir(parents=True, exist_ok=True)
            put_file(self.drop_in, text, 0o644)
        self.changed = True
        r = run(["systemctl", "--user", "daemon-reload"])
        seen = self.unit_env().get("ROLLCALL_HOME")
        if r.returncode != 0 or seen != want:
            raise Stop(f"{self.s.unit} has ROLLCALL_HOME={seen or 'nothing'}, not {want or 'nothing'} "
                       f"(daemon-reload exit {r.returncode}); the next nightly backup would fail")
        return f"{self.s.unit} {'has ROLLCALL_HOME=' + want if want else 'no longer has ROLLCALL_HOME'}"

    def start_app(self, home: Path) -> str | None:
        app = self.app()
        if app and app["running"] and app["data"] == str(home / "var"):
            return None
        self.changed = True
        deadline = (self.down_since or time.monotonic()) + GIVE_UP_S
        self.down_since = self.down_since or time.monotonic()
        if home == self.s.old and app and not app["running"] and app["data"] == str(home / "var"):
            r = run(["docker", "start", self.s.container])  # the container that ran there before, untouched
            if r.returncode != 0:
                raise Stop(f"`docker start {self.s.container}` exited {r.returncode}: {self.tail(r)}")
            return "the container from before the move started again"
        cmd = ["standee", "up", str(self.s.clone), "--tier", "prod", "--host-port", str(self.s.port), "--no-build",
               "--no-wait"]
        if not self.s.live:  # never --name for the live one: it would change its address (epd_loop.up_prod)
            cmd += ["--name", self.s.env]
        while (r := run(cmd, env=self.tool_env(home))).returncode != 0:
            if STANDEE_BUSY not in f"{r.stdout}\n{r.stderr}" or time.monotonic() > deadline:
                raise Stop(f"`standee up` exited {r.returncode}: {self.tail(r)}")
            say("another standee command holds its lock; trying again")
            time.sleep(LOCK_PAUSE_S)
        return f"standee up with ROLLCALL_HOME={home}"

    def wait_healthy(self, home: Path) -> str:
        deadline = (self.down_since or time.monotonic()) + GIVE_UP_S
        while True:
            app = self.app()
            problem = self.health_problem() if app and app["running"] else "the container does not run"
            if app and app["data"] != str(home / "var"):
                raise Stop(f"the app has {app['data']} at /data, not {home / 'var'}")
            if problem is None:
                break
            if time.monotonic() > deadline:
                raise Stop(f"not healthy {GIVE_UP_S // 60} minutes after the stop ({problem}): time to go back")
            time.sleep(POLL_S)
        down = f"; {time.monotonic() - self.down_since:.0f} s after the stop" if self.down_since else ""
        return f"healthy on {home / 'var'}{down}"

    # ---- move, back, check ----

    def ready(self, src: Path, dst: Path) -> None:
        """Everything that can be seen to be wrong is seen here, before anything is changed."""
        self.check_same_commit()
        self.check_quiet()
        home, settings, app = self.home(), self.settings_home(), self.app()
        if app and app["running"] and app["data"] != str(home / "var"):
            raise Stop(f"the app runs on {app['data']}, but the database is in {home / 'var'}")
        self.check_free(src, dst)
        if home == settings:
            self.check_mount(home)
        if len({next(p for p in (h, *h.parents) if p.exists()).stat().st_dev for h in (src, dst)}) > 1:
            raise Stop(f"{src} and {dst} are not on the same disk: a move would be a copy")
        self.check_clock(src)

    def move(self) -> None:
        old, new = self.s.old, self.s.new
        self.ready(old, new)
        if self.home() == old:
            ignore = old / ".gitignore"
            if kind_of(ignore) == "file" and not {"/var", "var"} & set(ignore.read_text().split()):
                raise Stop(f"{ignore} does not leave out a plain file named var: update that folder first, or git "
                           f"shows it as a change there")
            size = (old / rollcall_home.DB).stat().st_size
            room_at = new if new.exists() else old
            if shutil.disk_usage(room_at).free < size + GiB:
                raise Stop(f"{room_at} has no room for the copy of the database")
            if self.runs_on(old) and (problem := self.health_problem()):
                raise Stop(f"the app is not well before the move: {problem}")
        say(f"ready: {self.sha[:12]}, {old} -> {new}")
        if not self.runs_on(new):
            self.step("new place", self.make_new_place)
            if self.runs_on(old):
                self.step("note", lambda: self.take_note(closed=False))
            self.step("stop", self.stop_app)
            self.step("close the database", self.close_db)
            if self.home() == old:
                self.step("note again", lambda: self.take_note(closed=True))
            self.step("copy", self.keep_copy)
            self.step("rename var", lambda: self.rename_over("var", old, new))
            self.step("rename .env", lambda: self.rename_over(".env", old, new))
        self.step("rights", lambda: self.only_mine(new))
        self.step("old path", self.put_marker)
        self.step("path in .env", lambda: self.paths_in_env(old, new))
        self.step("backup's link", lambda: self.link_clone(new))
        self.step("start", lambda: self.start_app(new))
        self.step("backup's unit", lambda: self.tell_backup(new))
        self.step("healthy", lambda: self.wait_healthy(new))
        self.same_note(new)
        say(f"moved. The live data is in {new}. Now run `check`; the way back is `back`")

    def back(self) -> None:
        old, new = self.s.old, self.s.new
        self.ready(new, old)
        say(f"ready: {self.sha[:12]}, {new} -> {old}")
        if not self.note_kept().get("accounts"):  # nothing to compare with yet
            self.step("note", lambda: self.take_note(closed=False))
        if not self.runs_on(old):
            self.step("stop", self.stop_app)
            self.step("close the database", self.close_db)
            self.step("old path", self.take_marker)
            self.step("rename var", lambda: self.rename_over("var", new, old))
            self.step("rename .env", lambda: self.rename_over(".env", new, old))
        self.step("path in .env", lambda: self.paths_in_env(new, old))
        self.step("backup's link", lambda: self.link_clone(old))
        self.step("start", lambda: self.start_app(old))
        self.step("backup's unit", lambda: self.tell_backup(None))
        self.step("healthy", lambda: self.wait_healthy(old))
        self.same_note(old)
        say(f"back. The live data is in {old}. {new} keeps its copies (before-move.db, fixtures); `move` can use it again")

    def note_problem(self, home: Path) -> str | None:
        """Why the database is not the one noted, else None. The proof health cannot give: it is not an empty one."""
        kept = self.note_kept()
        if not kept.get("accounts"):
            return "there is no note from before the move to compare with"
        db = home / rollcall_home.DB
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)) as conn:
                accounts = conn.execute("SELECT count(*) FROM tenants").fetchone()[0]
                row = conn.execute("SELECT hash FROM audit_events WHERE id = ?", (kept["audit"][0],)).fetchone() \
                    if kept.get("audit") else None
        except sqlite3.Error as e:
            return f"{db} cannot be read ({type(e).__name__})"
        if accounts < kept["accounts"]:
            return "the database holds fewer accounts than before"
        if kept.get("audit") and (not row or row[0] != kept["audit"][1]):
            return "the audit row noted before the move is not there, or not the same"
        return None

    def same_note(self, home: Path) -> None:
        if problem := self.note_problem(home):
            raise Stop(f"{problem}: time to go back")
        say("same accounts, same last audit row as before")

    def check(self) -> int:
        """Section 6 step 4 of the plan, except the sign-in, on wherever the data is now."""
        self.check_same_commit()
        home = self.home()
        moved = home == self.s.new
        say(f"the live data is in {home}{'' if moved else ': NOT moved'}")
        env = self.tool_env(home)
        go_back: list[str] = []
        repair: list[str] = []

        def look(into: list[str], what: str, problem: str | None) -> None:
            say(f"{'FAIL' if problem else 'ok'}: {what}{': ' + problem if problem else ''}")
            if problem:
                into.append(what)

        def on_time() -> str | None:
            with contextlib.suppress(Stop):
                self.wait_healthy(home)
                return None
            return self.health_problem() or "it does not run on the live data"

        look(go_back, "the app is healthy and runs this commit", on_time())
        look(go_back, "it runs on the live data", None if self.runs_on(home) else f"not on {home / 'var'}")
        look(go_back, "the same accounts and audit row as noted", self.note_problem(home))
        r = run(["standee", "exec", self.s.env, "rollcall", "rollcall", "doctor"], env=env)
        look(go_back, "the master key opens the broker credentials (rollcall doctor)",
             f"exit {r.returncode}" if r.returncode else None)

        url = run(["standee", "url", self.s.env], env=env).stdout.strip()
        body = get_json(f"{url.rstrip('/')}/api/health") if url.startswith("http") else None
        look(repair, "the address people use answers", None if body and body.get("ok") is True else "no good answer")
        if moved:
            look(repair, "the old path leads nowhere", None if self.is_marker(self.s.old / "var")
                 and kind_of(self.s.old / ".env") == "none" else f"{self.s.old} still has var/ or .env")
            if (self.s.old / ".git").exists():
                r = run(["git", "-C", str(self.s.old), "status", "--porcelain", "--", "var", ".env", "data", "fixtures"])
                look(repair, "git sees nothing new in the old folder",
                     None if r.returncode == 0 and not r.stdout.strip() else "it does")
            copy = self.s.new / "before-move.db"
            look(repair, "the copy from before the move is whole", None if kind_of(copy) == "file" and
                 rollcall_release_db.quick_check(copy, immutable=True) == "ok" else f"{copy} is missing or damaged")
        look(repair, "commands on the host find the database", None if f"{(self.s.old if moved else self.s.new) / 'var'}/"
             not in (home / ".env").read_text() else ".env still names the other place")
        seen = self.unit_env().get("ROLLCALL_HOME")
        look(repair, "the nightly backup's unit knows the place", None if seen == (str(home) if moved else None)
             else f"it has ROLLCALL_HOME={seen or 'nothing'}")
        look(repair, "a backup now is good and holds the settings file", self.backup_problem(home, env))
        if go_back:
            say(f"check: {len(go_back)} thing(s) that matter most are wrong: "
                + ("run `back`" if moved else "the app needs help where it is"))
            return GO_BACK
        if repair:
            say(f"check: the data is safe and the app runs; repair: {'; '.join(repair)}")
            return REPAIR
        say(f"check: all good. The live data is in {home}. Still by hand: sign in with the QA account")
        return 0

    def backup_problem(self, home: Path, env: dict[str, str]) -> str | None:
        root = Path(os.environ.get("STANDEE_HOME") or Path.home() / ".standee") / "backups" / self.s.env / "files"
        before = {p.name for p in root.iterdir()} if root.is_dir() else set()
        r = run(["standee", "backup", self.s.env, "--label", "deploy"], env=env, timeout=1800)
        if r.returncode != 0:
            return f"`standee backup` exited {r.returncode}: {self.tail(r)}"
        fresh = sorted({p.name for p in root.iterdir()} - before) if root.is_dir() else []
        if not fresh or kind_of(root / fresh[-1] / ".env") != "file":
            return "the settings file is not in it"
        if (root / fresh[-1] / ".env").read_bytes() != (home / ".env").read_bytes():
            return "its settings file is not the live one"
        return None

    # ---- the whole run ----

    def where(self) -> str:
        """What is where now, for a stop's last words."""
        try:
            place = str(self.home())
        except Stop:
            place = "NOT CLEAR (see above)"
        try:
            app = self.app()
            up = "runs" if app and app["running"] else "is DOWN"
        except Stop:
            up = "cannot be asked"
        return f"The live data is in {place}; the app {up}."

    @staticmethod
    def place_of(e: BaseException) -> str:
        """An error nobody expected: its type, where it came from and the file it is about."""
        at = traceback.extract_tb(e.__traceback__)[-1]
        about = f" on {e.filename}" if isinstance(e, OSError) and e.filename else ""
        return f"{type(e).__name__}{about} in {at.name}, line {at.lineno} of {Path(at.filename).name}"

    def go(self, what: str) -> int:
        doing = {"move": self.move, "back": self.back, "check": self.check}[what]
        try:
            with both_locks(self.s.locks):
                try:
                    return doing() or 0
                except (Exception, KeyboardInterrupt) as e:  # whatever it is, say what is where; never its text
                    why = str(e) if isinstance(e, Stop) else self.place_of(e)
                    say(f"STOP: {why}")
                    if what == "check":
                        say(f"{self.where()} `check` moves nothing.")
                    elif self.changed:
                        say(f"{self.where()} Go back with `back`, or go on with `{what}`: both start from what is there.")
                    else:
                        say(f"{self.where()} This run changed nothing.")
                    return 1
        except Busy as e:
            say(f"not now: {e}; nothing was changed")
            return BUSY


# ------------------------------------------------------------------------- arguments --

def near(a: Path, b: Path) -> bool:
    """The same folder, or one lies in the other."""
    a, b = a.resolve(), b.resolve()
    return a == b or a in b.parents or b in a.parents


def rehearsal(a: argparse.Namespace) -> Settings:
    """The rehearsal's settings: every one given, none a live one."""
    missing = [f"--{n}" for n in ("old", "new", "env", "container", "port", "clone", "locks", "unit")
               if getattr(a, n) is None]
    if missing:
        raise Stop(f"a rehearsal needs {', '.join(missing)}: nothing has a default")
    s = Settings(old=Path(a.old), new=Path(a.new), env=a.env, container=a.container, port=a.port, clone=Path(a.clone),
                 locks=Path(a.locks), unit=a.unit, live=False)
    for name in ("env", "container", "port", "unit"):
        if getattr(s, name) == getattr(LIVE, name):
            raise Stop(f"--{name} is the live one")
    if s.env == "rollcall-staging" or s.port == 8030:
        raise Stop("that is the standing staging copy")
    if s.unit == RELEASE_UNIT or not re.fullmatch(r"[A-Za-z0-9._-]+\.service", s.unit):
        raise Stop("--unit must be a stand-in's name, like my-backup.service")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", s.env):
        raise Stop("--env must be small letters, digits and dashes")
    if not s.container.startswith(f"{s.env}-"):
        raise Stop(f"--container must be one of {s.env}'s own ({s.env}-...)")
    for name in ("old", "new", "clone", "locks"):
        path = getattr(s, name)
        if not re.fullmatch(r"/[A-Za-z0-9._/-]+", str(path)) or path != path.resolve():
            raise Stop(f"--{name} must be a full path without links, spaces or signs")
        if any(near(path, p) for p in (LIVE.old, LIVE.new, LIVE.clone, LIVE.locks)):
            raise Stop(f"--{name} is, holds or lies in a live folder")
    if near(s.old, s.new) or near(s.new, s.clone) or near(s.old, s.clone):
        raise Stop("--old, --new and --clone must be apart from each other")
    return s


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=("move", "check", "back"))
    which = ap.add_mutually_exclusive_group(required=True)
    which.add_argument("--live", action="store_true", help="the live data itself")
    which.add_argument("--rehearsal", action="store_true", help="a throwaway environment; needs every setting below")
    for name in ("old", "new", "env", "container", "clone", "locks", "unit"):
        ap.add_argument(f"--{name}")
    ap.add_argument("--port", type=int)
    a = ap.parse_args(argv)
    try:
        if a.live:
            given = [n for n in ("old", "new", "env", "container", "port", "clone", "locks", "unit") if getattr(a, n) is not None]
            if given:
                raise Stop(f"--live takes no --{given[0]}")
            s = LIVE
        else:
            s = rehearsal(a)
    except Stop as e:
        say(f"STOP: {e}; nothing was changed")
        return 1

    def end(signum, _frame):
        raise Stop(f"asked to end (signal {signum})")

    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, end)
    return Mover(s).go(a.what)


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
