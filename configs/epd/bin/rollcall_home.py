"""Where RollCall's live data is: the one rule of the release tools (epd_loop.py, rollcall_cd_deploy.py) and of
rollcall_live_data_move.py.

The home (var/ with the database, .env) is the one of the two places whose var/rollcall.db is a real, non-empty
file. Moving the folder is therefore the whole switch: no setting has to change with it. In both places or in
neither: refused, never guessed. RollCall's read-only checks outside this repository use the same rule and the
same two places (rollcall-look's live_db.py); change both together.
"""

from __future__ import annotations

import stat
from collections.abc import Mapping, Sequence
from pathlib import Path

#: Inside RollCall's code folder (until the move), and outside all code (after it).
PLACES = (Path.home() / "rollcall", Path.home() / "live-data" / "rollcall")
DB = Path("var") / "rollcall.db"
#: Names one home and wins over PLACES (rehearsals, tests); it must hold the database too.
SETTING = "EPD_PROD_HOME"


class HomeRefused(RuntimeError):
    """It is not clear where the live data is: nothing may be released, undone or written."""


def holds_db(home: Path) -> bool:
    """Whether `home`/var/rollcall.db is a non-empty file. HomeRefused when that cannot be seen."""
    db = home / DB
    try:
        st = db.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:
        raise HomeRefused(f"RollCall's live database: cannot look at {db} ({type(e).__name__})") from e
    return stat.S_ISREG(st.st_mode) and st.st_size > 0


def find(env: Mapping[str, str], places: Sequence[Path] | None = None) -> Path:
    """The live data's home now; HomeRefused (naming every place looked at) when there is not exactly one.
    Asked when a live action starts, inside its lock, never at import: tests and CI have neither place."""
    places = PLACES if places is None else places
    if named := env.get(SETTING):
        home = Path(named)
        if not holds_db(home):
            raise HomeRefused(f"{SETTING} names {home}, but {home / DB} is missing or empty")
    else:
        found = [p for p in places if holds_db(p)]
        names = " and ".join(str(p / DB) for p in places)
        if len(found) > 1:
            raise HomeRefused(f"RollCall's live database is in both places, so it is not clear which one is live: {names}")
        if not found:
            raise HomeRefused(f"RollCall's live database is in neither place (missing or empty): {names}")
        home = found[0]
    if (home / DB).is_symlink() or (home / DB).parent.is_symlink():
        raise HomeRefused(f"{home / DB} is reached through a link; the live data must be the real folder")
    return home
