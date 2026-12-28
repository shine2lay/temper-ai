"""Restore the two tracked sample books for a release that still bind-mounts them."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

BOOKS = ("example_book.json", "empty_book.json")


def _error(error: OSError | subprocess.CalledProcessError) -> str:
    # Do not print Git output, file contents, or command arguments.
    code = f"exit {error.returncode}" if isinstance(error, subprocess.CalledProcessError) else f"errno {error.errno}"
    return f"{type(error).__name__}, {code}"


def _install(folder: int, name: str, blob: bytes, created: list[str], warnings: list[str]) -> None:
    # Publish a complete, readable file, atomically and only if the name is unused.
    # Unlike replace(), link() cannot overwrite an existing file (even one that just arrived).
    temp = f".sample-{os.urandom(12).hex()}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=folder)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(blob)
            os.fchmod(out.fileno(), 0o644)
        try:
            os.link(temp, name, src_dir_fd=folder, dst_dir_fd=folder)
        except FileExistsError:  # someone installed it between the stat and the link
            return
        created.append(name)
    finally:
        try:
            os.unlink(temp, dir_fd=folder)
        except OSError as error:
            warnings.append(f"fixtures/{name}: could not remove the temporary copy ({_error(error)})")


def restore(checkout: Path, ref: str, home: Path) -> tuple[list[str], list[str]]:
    """(New filenames, warnings). Keep all existing entries, even when their bytes differ from ref."""
    created: list[str] = []
    warnings: list[str] = []
    folder = home / "fixtures"
    made_dir = False
    try:
        try:
            folder.mkdir(mode=0o755)
            made_dir = True
        except FileExistsError:  # may be a directory; never follow a symlink here
            pass
        dir_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as error:
        return created, [f"fixtures/{name}: could not open or create the home fixtures directory ({_error(error)})"
                         for name in BOOKS]
    try:
        if made_dir:
            try:
                # Do not let the driver's umask make a new mount unreadable to the app's uid.
                os.fchmod(dir_fd, 0o755)
            except OSError as error:
                return created, [f"fixtures/{name}: could not make the new fixtures directory readable ({_error(error)})"
                                 for name in BOOKS]
        for name in BOOKS:
            path = f"fixtures/{name}"
            try:
                try:
                    os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass  # missing: read the tracked blob from the exact commit being started
                else:
                    continue
                try:
                    blob = subprocess.run(["git", "cat-file", "blob", f"{ref}:{path}"], cwd=checkout,
                                          check=True, capture_output=True).stdout
                except (OSError, subprocess.CalledProcessError) as error:
                    warnings.append(f"{path}: could not read the target commit's Git blob ({_error(error)})")
                    continue
                _install(dir_fd, name, blob, created, warnings)
            except OSError as error:
                warnings.append(f"{path}: could not copy into the home fixtures directory ({_error(error)})")
    finally:
        os.close(dir_fd)
    return created, warnings
