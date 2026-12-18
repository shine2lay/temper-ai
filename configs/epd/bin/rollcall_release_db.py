"""RollCall's pre-start database copy: the exact image a failed release start goes back to (ops #827).

WHY. RollCall #802 lets `rollcall serve` rewrite its SQLite file at start-up (one VACUUM, ROLLCALL_DB_COMPACT=auto,
off by default) before it binds the port. Until now deploy_prod restored the database only after a failed
migration, from the newest `standee backup --label deploy` it could list, and unconditionally: a start-up that
changed the file and then failed left the change in place, and a restore could put an old copy over writes the
app accepted after it. This module is the narrow, RollCall-specific piece that makes a failed start recoverable
without either problem:

  take        before the new code can start: one copy of the live database, by SQLite's backup API, into a
              directory of its own named by the release attempt (never a glob, never "the newest"), then
              checked (`PRAGMA quick_check` ok) and fingerprinted (sha256). Anything short of that refuses.
  check_fresh just before the start: the copy is this attempt's, still there, unchanged and recent.
  fence       after a failure, with the app stopped: no process holds the live file open, and the live
              database holds exactly the rows, schema and settings of the copy (a logical digest, so a
              VACUUM that only moved pages passes and any accepted write, migration step or startup write
              does not). That is the proof that putting the copy back loses nothing; without it the caller
              must not restore.
  restore     the copy's exact bytes back as the live file (the failed file, -wal and -shm kept aside under
              .failed-<attempt> names), then the live file's sha256 must be the copy's and quick_check ok.
  discard     a release that went live and healthy does not keep its attempt copy.

Nothing here runs a container or a migration; every function takes its paths, so the tests use synthetic files.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

GiB = 1 << 30
#: Free space kept beyond the copy itself, on the copy's filesystem and the live one (a restore stages a copy).
HEADROOM_BYTES = 1 * GiB
#: The copy must be at most this old when the new code starts (it is taken just before; a copy from an earlier
#: attempt or one that waited out a lock for long is stale).
MAX_AGE_S = 15 * 60
#: Planner statistics: ANALYZE / PRAGMA optimize rewrite them; they are not writes the app accepted.
_STAT_TABLES = ("sqlite_stat1", "sqlite_stat2", "sqlite_stat3", "sqlite_stat4")
SIDE = ("-wal", "-shm")


class SnapshotRefused(RuntimeError):
    """There is no verified copy for this attempt: the new code must not start."""


class RestoreFailed(RuntimeError):
    """The copy could not be put back exactly; `changed` says whether the live files were touched."""

    def __init__(self, msg: str, changed: bool):
        super().__init__(msg)
        self.changed = changed


@dataclass(frozen=True)
class Snapshot:
    """One release attempt's copy of the live database: where, which bytes, when."""

    attempt: str
    live: Path
    path: Path
    sha256: str
    size: int
    taken_at: float
    mtime_ns: int


def attempt_dir(store: Path, attempt: str) -> Path:
    return store / attempt


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _fsync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _connect(path: Path, *, immutable: bool) -> sqlite3.Connection:
    """A read-only connection. `immutable` for a file nothing else may write (the copy, a stopped live file
    without a -wal): SQLite then creates no -wal/-shm beside it. Otherwise mode=ro, which reads a -wal."""
    uri = f"file:{path}?{'immutable=1' if immutable else 'mode=ro'}"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None)
    conn.text_factory = bytes
    return conn


def quick_check(path: Path, *, immutable: bool) -> str:
    """`PRAGMA quick_check` of the file: 'ok', else what it said (or the error that stopped it)."""
    try:
        with contextlib.closing(_connect(path, immutable=immutable)) as conn:
            rows = conn.execute("PRAGMA quick_check").fetchall()
    except sqlite3.Error as e:
        return f"{type(e).__name__}: {e}"
    said = "; ".join((r[0].decode(errors="replace") if isinstance(r[0], bytes) else str(r[0])) for r in rows)
    return said or "no answer"


def take(live: Path, store: Path, attempt: str, *, now=time.time) -> Snapshot:
    """Copy the live database (consistent: one read transaction of SQLite's backup API, the app may keep
    running) to <store>/<attempt>/rollcall.db, check it and fingerprint it. SnapshotRefused when the live file
    is missing, the attempt directory exists already, there is no room, or the copy does not check out."""
    live = Path(live)
    if not live.is_file() or live.is_symlink():
        raise SnapshotRefused(f"the live database {live} is not a regular file")
    if not attempt or "/" in attempt or attempt.startswith("."):
        raise SnapshotRefused(f"bad attempt name {attempt!r}")
    need = live.stat().st_size + sum(p.stat().st_size for p in (Path(f"{live}{s}") for s in SIDE) if p.exists())
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    free = shutil.disk_usage(store).free
    if free < need + HEADROOM_BYTES:
        raise SnapshotRefused(f"{store} has {free} bytes free; the copy needs {need} plus {HEADROOM_BYTES}")
    adir = attempt_dir(store, attempt)
    try:
        adir.mkdir(mode=0o700)
    except FileExistsError as e:
        raise SnapshotRefused(f"{adir} exists already: an attempt's copy is written once") from e
    partial, final = adir / "rollcall.db.partial", adir / "rollcall.db"
    try:
        with contextlib.closing(sqlite3.connect(f"file:{live}?mode=ro", uri=True)) as src, \
                contextlib.closing(sqlite3.connect(partial)) as dst:
            src.backup(dst)
        _fsync(partial)
        os.chmod(partial, 0o600)
        os.rename(partial, final)
        _fsync(adir)
        said = quick_check(final, immutable=True)
        if said != "ok":
            raise SnapshotRefused(f"the copy {final} fails quick_check: {said[:200]}")
        st = final.stat()
        snap = Snapshot(attempt=attempt, live=live, path=final, sha256=sha256_of(final), size=st.st_size,
                        taken_at=now(), mtime_ns=st.st_mtime_ns)
    except SnapshotRefused:
        raise
    except (OSError, sqlite3.Error) as e:
        raise SnapshotRefused(f"copying {live} to {final} failed: {type(e).__name__}: {e}") from e
    (adir / "manifest.json").write_text(json.dumps({
        "attempt": attempt, "live": str(live), "path": str(final), "sha256": snap.sha256, "size": snap.size,
        "taken_at": snap.taken_at, "quick_check": "ok"}, indent=2) + "\n")
    return snap


def check_fresh(snap: Snapshot | None, attempt: str, store: Path, *, max_age_s: float = MAX_AGE_S,
                now=time.time) -> None:
    """The copy the next start may rely on: this attempt's, at its own path, still the bytes that were
    checked (size and mtime; the sha256 is checked again before a restore), and at most `max_age_s` old.
    SnapshotRefused otherwise."""
    if snap is None:
        raise SnapshotRefused("there is no copy for this attempt")
    if snap.attempt != attempt or snap.path != attempt_dir(store, attempt) / "rollcall.db":
        raise SnapshotRefused(f"the copy {snap.path} belongs to attempt {snap.attempt}, not {attempt}")
    try:
        st = snap.path.stat()
    except OSError as e:
        raise SnapshotRefused(f"the copy {snap.path} is gone: {e}") from e
    if (st.st_size, st.st_mtime_ns) != (snap.size, snap.mtime_ns):
        raise SnapshotRefused(f"the copy {snap.path} changed after it was checked")
    age = now() - snap.taken_at
    if age > max_age_s or age < -60:
        raise SnapshotRefused(f"the copy {snap.path} is {age:.0f}s old (at most {max_age_s:.0f}s)")


def verify(snap: Snapshot) -> None:
    """The copy is still exactly the bytes taken, and SQLite still reads it. SnapshotRefused otherwise."""
    try:
        got = sha256_of(snap.path)
    except OSError as e:
        raise SnapshotRefused(f"the copy {snap.path} cannot be read: {e}") from e
    if got != snap.sha256:
        raise SnapshotRefused(f"the copy {snap.path} is not the one taken (sha256 {got[:16]}, not {snap.sha256[:16]})")
    said = quick_check(snap.path, immutable=True)
    if said != "ok":
        raise SnapshotRefused(f"the copy {snap.path} fails quick_check: {said[:200]}")


# ---- the write fence ----------------------------------------------------------------------------------------

def holders(live: Path, proc: Path = Path("/proc")) -> list[int]:
    """The processes (that this user may inspect) holding the live database, its -wal or its -shm open,
    by device and inode, so a container's /data path counts too."""
    want = set()
    for p in (live, *(Path(f"{live}{s}") for s in SIDE)):
        with contextlib.suppress(OSError):
            st = p.stat()
            want.add((st.st_dev, st.st_ino))
    found = []
    me = os.getpid()
    for pid_dir in proc.iterdir():
        if not pid_dir.name.isdigit() or int(pid_dir.name) == me:
            continue
        try:
            fds = list((pid_dir / "fd").iterdir())
        except OSError:
            continue
        for fd in fds:
            try:
                st = fd.stat()
            except OSError:
                continue
            if (st.st_dev, st.st_ino) in want:
                found.append(int(pid_dir.name))
                break
    return found


def logical_digest(path: Path, *, immutable: bool) -> dict[str, str]:
    """What the database holds, independent of its page layout: one entry for the schema (every table, index,
    view and trigger with its SQL), one for user_version/application_id, and one per table (row count plus an
    order-free sum of each row's sha256, so VACUUM's reordering does not count). Virtual tables are covered by
    their shadow tables; planner statistics are left out. sqlite3.Error/OSError when it cannot be read."""
    out: dict[str, str] = {}
    with contextlib.closing(_connect(path, immutable=immutable)) as conn:
        conn.execute("BEGIN")  # one read transaction: one consistent view
        schema = [row for row in conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name")
                  if (row[1].decode() if isinstance(row[1], bytes) else row[1]) not in _STAT_TABLES]
        out["schema"] = hashlib.sha256(repr(schema).encode()).hexdigest()
        pragmas = [conn.execute(f"PRAGMA {p}").fetchone()[0] for p in ("user_version", "application_id")]
        out["pragmas"] = repr(pragmas)
        for typ, name, _tbl, sql in schema:
            name = name.decode() if isinstance(name, bytes) else name
            sql = (sql.decode() if isinstance(sql, bytes) else sql) or ""
            if typ != b"table" and typ != "table":
                continue
            if name in _STAT_TABLES or sql.upper().startswith("CREATE VIRTUAL"):
                continue
            total, count = 0, 0
            quoted = '"' + name.replace('"', '""') + '"'
            for row in conn.execute(f"SELECT * FROM {quoted}"):
                h = hashlib.sha256()
                for v in row:
                    if v is None:
                        h.update(b"n;")
                    elif isinstance(v, int):
                        h.update(b"i%d;" % v)
                    elif isinstance(v, float):
                        h.update(b"f" + v.hex().encode() + b";")
                    else:  # TEXT and BLOB both come as bytes (text_factory)
                        h.update(b"b%d:" % len(v) + bytes(v) + b";")
                total = (total + int.from_bytes(h.digest(), "big")) % (1 << 256)
                count += 1
            out[f"table {name}"] = f"{count}:{total:064x}"
        conn.execute("COMMIT")
    return out


def fence(snap: Snapshot, proc: Path = Path("/proc")) -> str | None:
    """None when it is proven that putting the copy back loses no write accepted after it: nothing holds the
    live database open, and it holds exactly what the copy holds. Else why not (the caller must not restore)."""
    held = holders(snap.live, proc)
    if held:
        return f"processes {', '.join(map(str, held))} still hold {snap.live} open"
    wal = Path(f"{snap.live}-wal")
    try:
        live_digest = logical_digest(snap.live, immutable=not (wal.exists() and wal.stat().st_size))
    except (sqlite3.Error, OSError) as e:
        return f"the live database {snap.live} cannot be read to compare ({type(e).__name__}: {e})"
    try:
        copy_digest = logical_digest(snap.path, immutable=True)
    except (sqlite3.Error, OSError) as e:
        return f"the copy {snap.path} cannot be read to compare ({type(e).__name__}: {e})"
    differs = sorted(k for k in set(live_digest) | set(copy_digest) if live_digest.get(k) != copy_digest.get(k))
    if differs:
        return (f"the live database differs from the copy in {', '.join(differs[:8])}"
                f"{' and more' if len(differs) > 8 else ''}: writes after the copy")
    return None


# ---- putting it back ----------------------------------------------------------------------------------------

def restore(snap: Snapshot) -> list[Path]:
    """Put the copy's exact bytes back as the live database; the caller has stopped the app and proved the
    fence. The failed file and its -wal/-shm are kept aside as <name>.failed-<attempt>[-wal|-shm]. Then the
    live file's sha256 must be the copy's, with no -wal/-shm beside it, and quick_check ok. The paths kept
    aside; RestoreFailed (with whether the live files were changed) otherwise."""
    live = snap.live
    try:
        verify(snap)
    except SnapshotRefused as e:
        raise RestoreFailed(str(e), changed=False) from e
    try:
        mode = live.stat().st_mode & 0o777
    except OSError:
        mode = 0o600
    if shutil.disk_usage(live.parent).free < snap.size + HEADROOM_BYTES:
        raise RestoreFailed(f"{live.parent} has no room to stage the copy ({snap.size} bytes)", changed=False)
    staged = live.parent / f".{live.name}.restore-{snap.attempt}"
    try:
        shutil.copyfile(snap.path, staged)
        os.chmod(staged, mode)
        _fsync(staged)
        if sha256_of(staged) != snap.sha256:
            raise RestoreFailed(f"the staged copy {staged} is not the copy's bytes", changed=False)
    except OSError as e:
        with contextlib.suppress(OSError):
            staged.unlink()
        raise RestoreFailed(f"staging the copy beside {live} failed: {e}", changed=False) from e
    except RestoreFailed:
        with contextlib.suppress(OSError):
            staged.unlink()
        raise
    aside_base = live.parent / f"{live.name}.failed-{snap.attempt}"
    kept: list[Path] = []
    try:
        for s in SIDE:  # the failed state's log first: a stale -wal must never meet the restored file
            side = Path(f"{live}{s}")
            if side.exists():
                os.rename(side, f"{aside_base}{s}")
                kept.append(Path(f"{aside_base}{s}"))
        if live.exists():
            os.link(live, aside_base)
            kept.append(aside_base)
        os.replace(staged, live)
        _fsync(live.parent)
    except OSError as e:
        raise RestoreFailed(f"putting the copy in place of {live} failed after it began ({e}); kept aside: "
                            f"{', '.join(map(str, kept)) or 'nothing'}", changed=True) from e
    left = [str(p) for p in (Path(f"{live}{s}") for s in SIDE) if p.exists()]
    got = sha256_of(live)
    if got != snap.sha256 or left:
        raise RestoreFailed(f"{live} is not the copy after the restore (sha256 {got[:16]}"
                            f"{', ' + ', '.join(left) + ' beside it' if left else ''})", changed=True)
    said = quick_check(live, immutable=True)
    if said != "ok":
        raise RestoreFailed(f"{live} fails quick_check after the restore: {said[:200]}", changed=True)
    return kept


def discard(snap: Snapshot) -> None:
    """Remove the attempt's copy (its release went live and healthy)."""
    shutil.rmtree(snap.path.parent, ignore_errors=True)
