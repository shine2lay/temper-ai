"""Restore only the legacy rollout's missing fixtures from its own Git ref."""

from __future__ import annotations

import errno
import importlib.util
import os
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from threading import Barrier

import pytest

BIN = Path(__file__).resolve().parents[2] / "configs" / "epd" / "bin"
EXAMPLE = "example_book.json"
EMPTY = "empty_book.json"
OLD_EXAMPLE = b'{"edition":"legacy"}\n'
OLD_EMPTY = b'{"entries":[]}\n'
HEAD_EXAMPLE = b'{"edition":"new"}\n'


@pytest.fixture
def restorer():
    spec = importlib.util.spec_from_file_location("rollcall_fixtures", BIN / "rollcall_fixtures.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=10,
    ).stdout.strip()


def commit(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    # Do not inherit an alternate object store, index, worktree, or hooks.
    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "checkout"
    repo.mkdir()
    git(repo, "init", "-q", "--template=")
    git(repo, "config", "user.name", "Fixture Test")
    git(repo, "config", "user.email", "fixture-test@example.invalid")
    tracked = repo / "fixtures"
    tracked.mkdir()
    (tracked / EXAMPLE).write_bytes(OLD_EXAMPLE)
    (tracked / EMPTY).write_bytes(OLD_EMPTY)
    old_ref = commit(repo, "legacy fixtures")
    (tracked / EXAMPLE).write_bytes(HEAD_EXAMPLE)
    (tracked / EMPTY).unlink()
    (tracked / "head-only.json").write_bytes(b"{}\n")
    head = commit(repo, "different fixtures at checkout HEAD")
    assert head != old_ref
    return repo, old_ref, head


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize(("place", "existing"), [("rollcall", False), ("live-data/rollcall", True)])
def test_restore_uses_target_ref_not_checkout_head(restorer, checkout, tmp_path, place, existing):
    repo, ref, head = checkout
    home = tmp_path / place
    home.mkdir(parents=True)
    fixtures = home / "fixtures"
    if existing:
        fixtures.mkdir()
        fixtures.chmod(0o755)
    before = os.umask(0o077)
    try:
        created, failures = restorer.restore(repo, ref, home)
    finally:
        os.umask(before)

    assert failures == []
    assert sorted(created) == [EMPTY, EXAMPLE]
    assert sorted(p.name for p in fixtures.iterdir()) == [EMPTY, EXAMPLE]
    assert mode(fixtures) == 0o755
    for name, data in [(EXAMPLE, OLD_EXAMPLE), (EMPTY, OLD_EMPTY)]:
        assert (fixtures / name).read_bytes() == data
        assert mode(fixtures / name) == 0o644
    inodes = {p.name: p.stat().st_ino for p in fixtures.iterdir()}
    assert restorer.restore(repo, ref, home) == ([], [])
    assert {p.name: p.stat().st_ino for p in fixtures.iterdir()} == inodes
    assert git(repo, "rev-parse", "HEAD") == head
    assert (repo / "fixtures" / EXAMPLE).read_bytes() == HEAD_EXAMPLE
    assert git(repo, "status", "--porcelain") == ""


def test_existing_files_keep_bytes_modes_and_inodes_on_each_call(restorer, checkout, tmp_path):
    repo, ref, _ = checkout
    fixtures = tmp_path / "rollcall" / "fixtures"
    fixtures.mkdir(parents=True)
    expected = {EXAMPLE: (OLD_EXAMPLE, 0o600), EMPTY: (b"locally changed\n", 0o400)}
    before = {}
    for name, (contents, permissions) in expected.items():
        path = fixtures / name
        path.write_bytes(contents)
        path.chmod(permissions)
        before[name] = path.stat().st_ino

    for _ in range(2):
        assert restorer.restore(repo, ref, fixtures.parent) == ([], [])
        for name, (contents, permissions) in expected.items():
            path = fixtures / name
            assert (path.read_bytes(), mode(path), path.stat().st_ino) == (contents, permissions, before[name])


def test_unwritable_fixtures_are_reported_without_touching_existing_files(restorer, checkout, tmp_path, monkeypatch):
    repo, ref, _ = checkout
    fixtures = tmp_path / "rollcall" / "fixtures"
    fixtures.mkdir(parents=True)
    (fixtures / EXAMPLE).write_bytes(OLD_EXAMPLE)
    fixtures.chmod(0o555)
    if os.access(fixtures, os.W_OK):
        # Privileged runners can bypass directory modes; inject only the refused file creation.
        real_open = os.open
        folder_stat = fixtures.stat()

        def deny_creation(path, flags, mode=0o777, *, dir_fd=None):
            if flags & os.O_CREAT and dir_fd is not None and os.path.samestat(os.fstat(dir_fd), folder_stat):
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
            return real_open(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(restorer.os, "open", deny_creation)
    try:
        created, failures = restorer.restore(repo, ref, fixtures.parent)
        assert created == []
        assert len(failures) == 1 and EMPTY in failures[0]
        assert "PermissionError" in failures[0] and f"errno {errno.EACCES}" in failures[0]
        assert "fixtures directory" in failures[0]
        assert mode(fixtures) == 0o555
        assert (fixtures / EXAMPLE).read_bytes() == OLD_EXAMPLE
        assert sorted(p.name for p in fixtures.iterdir()) == [EXAMPLE]
    finally:
        fixtures.chmod(0o755)


def test_a_regular_file_at_the_fixtures_directory_is_not_replaced(restorer, checkout, tmp_path):
    repo, ref, _ = checkout
    home = tmp_path / "rollcall"
    home.mkdir()
    collision = home / "fixtures"
    collision.write_bytes(b"unrelated file\n")
    collision.chmod(0o600)

    created, failures = restorer.restore(repo, ref, home)

    assert created == []
    assert len(failures) == 2
    assert all(any(name in failure for failure in failures) for name in (EXAMPLE, EMPTY))
    assert all("NotADirectoryError" in failure and f"errno {errno.ENOTDIR}" in failure for failure in failures)
    assert collision.read_bytes() == b"unrelated file\n"
    assert mode(collision) == 0o600


def test_a_missing_git_blob_does_not_prevent_restoring_the_other_file(restorer, checkout, tmp_path):
    repo, _, ref = checkout  # this commit includes the example book but not the empty book
    home = tmp_path / "live-data" / "rollcall"
    home.mkdir(parents=True)

    created, failures = restorer.restore(repo, ref, home)

    assert created == [EXAMPLE]
    assert len(failures) == 1 and EMPTY in failures[0] and "Git blob" in failures[0]
    assert "CalledProcessError" in failures[0] and "exit" in failures[0]
    assert str(repo) not in failures[0] and ref not in failures[0]
    assert (home / "fixtures" / EXAMPLE).read_bytes() == HEAD_EXAMPLE
    assert not (home / "fixtures" / EMPTY).exists()


def test_concurrent_calls_publish_only_one_complete_file(restorer, checkout, tmp_path, monkeypatch):
    repo, _, _ = checkout
    tracked = repo / "fixtures"
    (tracked / "head-only.json").unlink()
    left = b'{"value":"' + b"A" * (1024 * 1024) + b'"}\n'
    right = left.replace(b"A", b"B")
    (tracked / EXAMPLE).write_bytes(left)
    left_ref = commit(repo, "first race candidate")
    (tracked / EXAMPLE).write_bytes(right)
    right_ref = commit(repo, "second race candidate")
    home = tmp_path / "rollcall"
    fixtures = home / "fixtures"
    fixtures.mkdir(parents=True)
    (fixtures / EMPTY).write_bytes(OLD_EMPTY)
    target = fixtures / EXAMPLE
    start = Barrier(3, timeout=10)
    both_read = Barrier(2, timeout=10)
    real_run = subprocess.run

    def read_together(command, *args, **kwargs):
        result = real_run(command, *args, **kwargs)
        if command[:3] == ["git", "cat-file", "blob"]:
            # Force both callers past the absence check with their respective real Git blobs.
            both_read.wait()
        return result

    monkeypatch.setattr(restorer.subprocess, "run", read_together)

    def restore(ref):
        start.wait()
        return restorer.restore(repo, ref, home)

    first_visible = None
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(restore, ref) for ref in (left_ref, right_ref)]
        start.wait()
        while True:
            try:
                current = target.read_bytes()
            except FileNotFoundError:
                current = None  # Nothing is published yet.
            if current is not None:
                assert current in (left, right)
                if first_visible is None:
                    first_visible = current
                else:
                    assert current == first_visible
            if not wait(jobs, timeout=0.001).not_done:
                break
        results = [job.result() for job in jobs]

    assert sorted(results) == [([], []), ([EXAMPLE], [])]
    winner = left if results[0][0] else right
    assert first_visible is None or first_visible == winner
    assert target.read_bytes() == winner
    assert mode(target) == 0o644
