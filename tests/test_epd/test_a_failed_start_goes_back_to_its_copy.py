"""A release whose new code may change the database at start-up goes back to its exact pre-start copy (ops #827).

RollCall #802: `rollcall serve` may rewrite its SQLite file at start-up (a VACUUM, ROLLCALL_DB_COMPACT=auto, off
by default) before it binds the port. deploy_prod used to restore the database only after a failed migration,
from whichever standee copy was newest, and over anything written since. Now:

- before the new code can start, the release takes one copy of the live file for its own attempt (SQLite's
  backup API, quick_check ok, sha256), at a path named by the attempt; no such copy, no start;
- when the release fails after the new code started, the app is stopped and the copy's exact bytes go back,
  but only when the write fence holds: nothing holds the file open and it holds exactly what the copy holds;
  otherwise the database is left as it is and the undo is INCOMPLETE and prod NOT HEALTHY;
- then the previous images, health, the database version and quick_check are checked.

The live database is a real synthetic SQLite file (test_a_failed_release_rolls_back.make_db); standee, docker,
alembic and /api/health are that file's fake prod. Nothing here reaches a real container or database.
"""

import dataclasses
import hashlib
import sqlite3
import subprocess
import sys
import time

import pytest

from tests.test_epd import test_a_failed_release_rolls_back as base

L, prod = base.L, base.prod  # its fixtures, by name: epd_loop and the fake prod (with the steps named)
REF, OLD, NEW = base.REF, base.OLD, base.NEW
UNDO_BACK = ["stop", "restore db", "restart", "mounts", "health"]
REFUSED_AT_START = "db compact: quick_check failed after VACUUM; refusing to start (StartupRefused)"


def sha(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def orders(path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return [r[0] for r in conn.execute("SELECT symbol FROM orders ORDER BY id")]
    finally:
        conn.close()


def corrupt_table(path, table: str) -> None:
    """Overwrite `table`'s root page with garbage (a start-up that damaged the file)."""
    conn = sqlite3.connect(path)
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    root = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name = ?", (table,)).fetchone()[0]
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    with open(path, "r+b") as f:
        f.seek((root - 1) * page_size)
        f.write(b"\xa5" * page_size)


def the_copy(L):
    """The one attempt copy in the store: (its directory, the copy)."""
    (adir,) = list(L.RELEASE_DB_STORE.iterdir())
    return adir, adir / "rollcall.db"


def release(L, capsys, **kw):
    return base.release_code(L, capsys, **kw)


# ---- a start-up that changed the database and then failed, with no migration ----------------------


def test_a_start_that_compacted_then_refused_goes_back_to_the_exact_pre_start_copy(L, prod, capsys):
    prod.head_of[NEW] = "r1"  # no migration in this release
    before_rows = orders(L.PROD_DB)
    seen = {}

    def compact(path):  # the new code's start-up: every page moved, then it refuses to serve
        seen["before"] = sha(path)
        base.vacuum(path)
        seen["after"] = sha(path)

    prod.on_start, prod.start_fails = compact, [REFUSED_AT_START]
    code, said = release(L, capsys)
    assert code == 1
    assert seen["before"] != seen["after"]  # the start-up did change the file
    # standee had put the previous images back itself (a new container): the app is stopped, the fence
    # proved, the copy put back, the previous images started again on it, and the result checked
    assert prod.steps() == ["backup", "snapshot", "up", *UNDO_BACK]
    adir, copy = the_copy(L)
    assert sha(L.PROD_DB) == sha(copy)  # exactly the attempt's verified bytes
    assert f"(sha256 {sha(copy)[:16]}, quick_check ok)" in said
    assert orders(L.PROD_DB) == before_rows and prod.db == "r1"
    # the failed file is kept aside, named by the attempt
    assert (L.PROD_DB.parent / f"rollcall.db.failed-{adir.name}").exists()
    assert prod.image == OLD and not prod.stopped
    assert "Undone: database restored from" in said and "the write fence held" in said
    assert "the images that ran before (aaaaaaaaaaaa) started again" in said
    assert "Prod now: healthy" in said
    assert L._LAST_RELEASE_UNDO["outcome"] == "failed_self_undone" and L._LAST_RELEASE_UNDO["health"] == "ok"


def test_the_copy_put_back_is_the_attempts_own_not_the_newest_one(L, prod, capsys, monkeypatch):
    """A newer copy in the store (another attempt's) is never what a restore picks: the attempt is bound."""
    rdb = L.release_db()
    take = rdb.take

    def take_then_plant_a_decoy(live, store, attempt, **kw):
        snap = take(live, store, attempt, **kw)
        decoy = store / "zzzz-newer-attempt"
        decoy.mkdir()
        base.make_db(decoy / "rollcall.db", "r9")
        time.sleep(0.01)
        return snap

    monkeypatch.setattr(rdb, "take", take_then_plant_a_decoy)
    prod.head_of[NEW] = "r1"
    prod.on_start, prod.start_fails = base.vacuum, [REFUSED_AT_START]
    code, said = release(L, capsys)
    assert code == 1 and prod.db == "r1" and "Prod now: healthy" in said
    bound = next(p for p in L.RELEASE_DB_STORE.iterdir() if not p.name.startswith("zzzz"))
    assert sha(L.PROD_DB) == sha(bound / "rollcall.db")


# ---- the write fence: never an old copy over writes accepted after it -----------------------------


def test_a_write_accepted_after_the_copy_is_never_restored_over(L, prod, capsys):
    prod.head_of[NEW] = "r1"

    def compact_and_accept_an_order(path):
        base.vacuum(path)
        prod.write("TSLA")  # accepted after the copy was taken

    prod.on_start, prod.start_fails = compact_and_accept_an_order, [REFUSED_AT_START]
    code, said = release(L, capsys)
    assert code == 1
    assert prod.steps() == ["backup", "snapshot", "up", "stop", "restart", "mounts", "health"]  # no restore
    assert orders(L.PROD_DB)[-1] == "TSLA"  # the write is still there
    assert "UNDO INCOMPLETE" in said
    assert "the database is NOT restored, it is left as the failed release left it" in said
    assert "differs from the copy in table orders" in said and "decide by hand" in said
    _adir, copy = the_copy(L)
    assert str(copy) in said
    assert "Prod now: NOT HEALTHY" in said and "the database is not proven to be the pre-start copy" in said
    assert L._LAST_RELEASE_UNDO["outcome"] == "undo_incomplete" and L._LAST_RELEASE_UNDO["health"] == "failed"


def test_a_start_that_damaged_the_file_beyond_reading_is_reported_incomplete_not_restored(L, prod, capsys):
    prod.head_of[NEW] = "r1"

    def damage(path):
        base.vacuum(path)
        corrupt_table(path, "orders")

    prod.on_start, prod.start_fails = damage, [REFUSED_AT_START]
    code, said = release(L, capsys)
    assert code == 1 and "restore db" not in prod.steps()
    assert "UNDO INCOMPLETE" in said and "cannot be read to compare" in said
    assert "the live database fails quick_check" in said and "Prod now: NOT HEALTHY" in said


def test_an_app_that_does_not_stop_is_not_restored_under(L, prod, capsys, monkeypatch):
    orig = prod.sh

    def stop_fails(cmd, cwd=None, check=True, env=None):
        if cmd[:2] == ["docker", "stop"]:
            prod.ran.append("stop")
            return subprocess.CompletedProcess(cmd, 1, "", "Error response from daemon: cannot stop container")
        return orig(cmd, cwd=cwd, check=check, env=env)

    monkeypatch.setattr(L, "sh", stop_fails)
    prod.head_of[NEW] = "r1"
    prod.url_dead = True
    code, said = release(L, capsys)
    assert code == 1 and "restore db" not in prod.steps()
    assert "did not stop it (exit 1), so writes could not be fenced off" in said
    assert "UNDO INCOMPLETE" in said and "Prod now: NOT HEALTHY" in said


def test_a_copy_that_changed_after_it_was_taken_is_not_put_back(L, prod, capsys):
    prod.head_of[NEW] = "r1"

    def start_and_spoil_the_copy(path):
        _adir, copy = the_copy(L)
        with open(copy, "r+b") as f:
            f.seek(100)
            f.write(b"\x00")

    prod.on_start, prod.start_fails = start_and_spoil_the_copy, [REFUSED_AT_START]
    code, said = release(L, capsys)
    assert code == 1
    assert "UNDO INCOMPLETE" in said and "Prod now: NOT HEALTHY" in said
    # either the fence or the restore's own check refuses it; the live file is never the spoiled copy
    assert "is not the one taken" in said or "cannot be read to compare" in said or "differs from the copy" in said
    assert prod.db == "r1" and orders(L.PROD_DB) == ["SPY", "QQQ", "IWM"]


# ---- no verified copy, no start -----------------------------------------------------------------


def test_no_live_database_file_means_no_start(L, prod, capsys):
    for p in L.PROD_DB.parent.glob("rollcall.db*"):
        p.unlink()
    code, said = release(L, capsys)
    assert code == 1
    assert prod.steps() == ["backup", "snapshot"] and prod.up_env == [] and prod.image == OLD
    assert f"refusing to release {REF[:12]}: no verified copy of the live database to start from" in said
    assert "is not a regular file" in said and "nothing was changed" in said


def test_a_stale_copy_means_no_start(L, prod, capsys, monkeypatch):
    rdb = L.release_db()
    take = rdb.take
    monkeypatch.setattr(rdb, "take", lambda *a, **kw: dataclasses.replace(take(*a, **kw), taken_at=time.time() - 3600))
    code, said = release(L, capsys)
    assert code == 1 and "up" not in prod.steps() and prod.image == OLD
    assert "s old (at most 900s)" in said and "nothing was changed" in said


def test_a_copy_of_another_attempt_means_no_start(L, prod, capsys, monkeypatch):
    rdb = L.release_db()
    take = rdb.take
    monkeypatch.setattr(rdb, "take", lambda *a, **kw: dataclasses.replace(take(*a, **kw), attempt="someone-else"))
    code, said = release(L, capsys)
    assert code == 1 and "up" not in prod.steps()
    assert "belongs to attempt someone-else" in said and "nothing was changed" in said


def test_a_live_file_whose_copy_fails_its_check_means_no_start(L, prod, capsys):
    corrupt_table(L.PROD_DB, "cuts")
    code, said = release(L, capsys)
    assert code == 1 and "up" not in prod.steps()
    assert "fails quick_check" in said and "nothing was changed" in said


def test_no_room_for_the_copy_means_no_start(L, prod, capsys, monkeypatch):
    rdb = L.release_db()
    monkeypatch.setattr(rdb.shutil, "disk_usage", lambda p: type("U", (), {"free": 1024})())
    code, said = release(L, capsys)
    assert code == 1 and "up" not in prod.steps() and "bytes free" in said


# ---- ordinary releases, compaction off --------------------------------------------------------------


def test_an_ordinary_release_does_not_write_the_live_file_and_keeps_no_copy(L, prod, capsys, monkeypatch):
    monkeypatch.delenv("ROLLCALL_DB_COMPACT", raising=False)
    prod.head_of[NEW] = "r1"
    before = sha(L.PROD_DB)
    code, said = release(L, capsys)
    assert code is None, said
    assert prod.steps() == ["backup", "snapshot", "up", "mounts", "url", "health"]
    assert sha(L.PROD_DB) == before  # the copy is read through a read-only connection
    assert list(L.RELEASE_DB_STORE.iterdir()) == []
    assert all("ROLLCALL_DB_COMPACT" not in env for env in prod.up_env)  # the release never turns it on


def test_a_release_called_off_on_standees_lock_keeps_no_copy(L, prod, capsys):
    prod.lock_busy["up"] = 99
    code, said = release(L, capsys)
    assert code == L.DEPLOY_BUSY and prod.image == OLD
    assert list(L.RELEASE_DB_STORE.iterdir()) == []


# ---- the pieces, on synthetic files ------------------------------------------------------------------


@pytest.fixture
def rdb(L):
    return L.release_db()


def test_the_digest_ignores_page_layout_and_sees_every_write(rdb, tmp_path):
    db = tmp_path / "live.db"
    base.make_db(db, "r1")
    first = rdb.logical_digest(db, immutable=True)
    base.vacuum(db)
    assert rdb.logical_digest(db, immutable=True) == first
    conn = sqlite3.connect(db)  # stays open: its writes sit in the -wal, which only a mode=ro read sees
    conn.execute("ANALYZE")  # planner statistics are not accepted writes
    conn.commit()
    assert rdb.logical_digest(db, immutable=False) == first
    for sql in ("UPDATE orders SET qty = 2 WHERE symbol = 'SPY'", "DELETE FROM cuts WHERE id = 1",
                "INSERT INTO cuts (plan) VALUES ('x')", "CREATE INDEX o_sym ON orders (symbol)",
                "PRAGMA user_version = 7"):
        conn.execute(sql)
        conn.commit()
        now = rdb.logical_digest(db, immutable=False)
        assert now != first, sql
        first = now
    conn.close()


def test_the_fence_reads_committed_frames_still_in_the_wal(rdb, tmp_path):
    """A stopped app can leave committed writes in the -wal: the comparison reads them."""
    import shutil

    db, stopped = tmp_path / "live.db", tmp_path / "stopped" / "live.db"
    base.make_db(db, "r1")
    snap = rdb.take(db, tmp_path / "store", "a1")
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.execute("INSERT INTO orders (symbol, qty) VALUES ('NVDA', 1)")
    conn.commit()
    try:
        stopped.parent.mkdir()
        shutil.copyfile(db, stopped)  # as a killed app leaves it: the write only in the -wal
        shutil.copyfile(f"{db}-wal", f"{stopped}-wal")
    finally:
        conn.close()
    assert rdb.fence(dataclasses.replace(snap, live=stopped)) == (
        "the live database differs from the copy in table orders: writes after the copy")


def test_the_fence_sees_another_process_holding_the_file(rdb, tmp_path):
    db = tmp_path / "live.db"
    base.make_db(db, "r1")
    snap = rdb.take(db, tmp_path / "store", "a1")
    assert rdb.fence(snap) is None
    holder = subprocess.Popen([sys.executable, "-c", "import sys, time; f = open(sys.argv[1], 'rb'); "
                               "print('open', flush=True); time.sleep(30)", str(db)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "open"
        assert rdb.holders(db) == [holder.pid]
        assert f"processes {holder.pid} still hold" in rdb.fence(snap)
    finally:
        holder.kill()
        holder.wait()


def test_take_writes_each_attempt_once_and_restore_puts_its_exact_bytes_back(rdb, tmp_path):
    db, store = tmp_path / "var" / "rollcall.db", tmp_path / "store"
    base.make_db(db, "r1")
    snap = rdb.take(db, store, "a1")
    assert snap.path == store / "a1" / "rollcall.db" and (store / "a1" / "manifest.json").exists()
    assert oct(store.stat().st_mode & 0o777) == "0o700" and oct(snap.path.stat().st_mode & 0o777) == "0o600"
    with pytest.raises(rdb.SnapshotRefused, match="exists already"):
        rdb.take(db, store, "a1")
    rdb.check_fresh(snap, "a1", store)
    base.vacuum(db)
    assert rdb.fence(snap) is None
    kept = rdb.restore(snap)
    assert sha(db) == snap.sha256 and rdb.quick_check(db, immutable=True) == "ok"
    assert [p.name for p in kept] == ["rollcall.db.failed-a1"]
    assert not (db.parent / "rollcall.db-wal").exists() and not (db.parent / "rollcall.db-shm").exists()
    rdb.discard(snap)
    assert not (store / "a1").exists()


def test_a_restore_refuses_a_copy_that_is_not_the_one_taken(rdb, tmp_path):
    db = tmp_path / "rollcall.db"
    base.make_db(db, "r1")
    snap = rdb.take(db, tmp_path / "store", "a1")
    before = sha(db)
    snap.path.write_bytes(snap.path.read_bytes()[:-1] + b"\x01")
    with pytest.raises(rdb.RestoreFailed) as e:
        rdb.restore(snap)
    assert not e.value.changed and "is not the one taken" in str(e.value) and sha(db) == before
    with pytest.raises(rdb.SnapshotRefused, match="changed after it was checked"):
        rdb.check_fresh(snap, "a1", tmp_path / "store")
