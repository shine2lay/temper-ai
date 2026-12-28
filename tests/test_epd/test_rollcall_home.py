"""Where RollCall's live data is (configs/epd/bin/rollcall_home.py), and what the release tools do with the answer:
the one of two places that holds the database; in both or in neither they refuse, and none of them makes a .env.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_epd.test_rollcall_cd_deploy import A, fresh_module

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "configs" / "epd" / "bin"


@pytest.fixture
def home(monkeypatch):
    monkeypatch.syspath_prepend(str(BIN))
    return importlib.import_module("rollcall_home")


@pytest.fixture
def places(tmp_path, home, monkeypatch):
    """The two places, both empty, as the ones looked at; EPD_PROD_HOME unset."""
    two = (tmp_path / "rollcall", tmp_path / "live-data" / "rollcall")
    monkeypatch.setattr(home, "PLACES", two)
    monkeypatch.delenv("EPD_PROD_HOME", raising=False)
    return two


def give_db(place: Path, data: bytes = b"synthetic") -> Path:
    (place / "var").mkdir(parents=True, exist_ok=True)
    (place / "var" / "rollcall.db").write_bytes(data)
    return place


# ---- the lookup -------------------------------------------------------------------------------------


@pytest.mark.parametrize("which", [0, 1])
def test_the_home_is_the_place_that_holds_the_database(home, places, which):
    (places[1 - which] / "var").mkdir(parents=True)  # a folder alone, with a .env, is not the home
    (places[1 - which] / ".env").write_text("X=1\n")
    give_db(places[which])
    assert home.find({}) == places[which]


def test_in_both_places_it_refuses_and_names_both(home, places):
    for p in places:
        give_db(p)
    with pytest.raises(home.HomeRefused, match="in both places") as e:
        home.find({})
    assert all(str(p / "var" / "rollcall.db") in str(e.value) for p in places)


def test_in_neither_place_it_refuses_and_names_both(home, places):
    with pytest.raises(home.HomeRefused, match="in neither place") as e:
        home.find({})
    assert all(str(p / "var" / "rollcall.db") in str(e.value) for p in places)


def test_an_empty_file_a_folder_or_a_file_in_place_of_var_is_no_database(home, places):
    give_db(places[0], b"")
    (places[1]).mkdir(parents=True)
    (places[1] / "var").write_text("moved\n")
    with pytest.raises(home.HomeRefused, match="in neither"):
        home.find({})
    (places[0] / "var" / "rollcall.db").unlink()
    (places[0] / "var" / "rollcall.db").mkdir()
    with pytest.raises(home.HomeRefused, match="in neither"):
        home.find({})


def test_a_link_to_the_live_data_is_never_taken_for_it(home, places, tmp_path):
    elsewhere = give_db(tmp_path / "elsewhere")
    places[0].mkdir()
    (places[0] / "var").symlink_to(elsewhere / "var")
    with pytest.raises(home.HomeRefused, match="through a link"):
        home.find({})
    give_db(places[1])
    with pytest.raises(home.HomeRefused, match="in both places"):
        home.find({})


def test_a_named_home_wins_but_must_hold_the_database(home, places, tmp_path):
    for p in places:
        give_db(p)
    named = tmp_path / "named"
    with pytest.raises(home.HomeRefused, match="EPD_PROD_HOME names .*named"):
        home.find({"EPD_PROD_HOME": str(named)})
    give_db(named)
    assert home.find({"EPD_PROD_HOME": str(named)}) == named


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_a_place_that_cannot_be_looked_at_is_refused_not_skipped(home, places):
    give_db(places[0])
    give_db(places[1])
    (places[1] / "var").chmod(0)
    try:
        with pytest.raises(home.HomeRefused, match="cannot look at .*PermissionError"):
            home.find({})
    finally:
        (places[1] / "var").chmod(0o700)


# ---- the driver -------------------------------------------------------------------------------------


@pytest.fixture
def driver(tmp_path, places, monkeypatch):
    """epd_loop as it is imported on this machine for a release: no home named, only throwaway places."""
    for name in ("EPD_PROD_ENV_FILE", "EPD_PROD_DB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ROLLCALL_HOME", "/from/the/shell")  # put back by monkeypatch
    monkeypatch.setenv("EPD_WORKSPACES", str(tmp_path / "workspaces"))
    monkeypatch.setenv("EPD_DEPLOY_LOCK", str(tmp_path / "deploy.lock"))
    spec = importlib.util.spec_from_file_location("epd_loop_lookup", BIN / "epd_loop.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.PROD_HOME is None and os.environ["ROLLCALL_HOME"] == "/from/the/shell"  # nothing looked up at import
    return mod


def test_the_driver_looks_when_a_release_starts_and_again_at_the_next(driver, places, monkeypatch):
    seen = []
    monkeypatch.setattr(driver, "_deploy_prod", lambda *a: seen.append(
        (driver.PROD_HOME, driver.PROD_ENV_FILE, driver.PROD_DB, os.environ["ROLLCALL_HOME"])))
    give_db(places[0])
    driver.deploy_prod(A)
    places[1].parent.mkdir()
    places[0].rename(places[1])  # moved between two releases, the driver still running
    driver.deploy_prod(A)
    assert seen == [(p, p / ".env", p / "var" / "rollcall.db", str(p)) for p in places]


@pytest.mark.parametrize("in_both", [True, False])
def test_the_driver_refuses_before_anything_when_the_place_is_not_clear(driver, places, monkeypatch, capsys, in_both):
    for p in places if in_both else ():
        give_db(p)
    monkeypatch.setattr(driver, "_deploy_prod", lambda *a: pytest.fail("a release started"))
    for kind in ("forward", "undo"):
        with pytest.raises(SystemExit) as e:
            driver.deploy_prod(A, kind=kind)
        assert e.value.code == driver.DEPLOY_STOPPED
        out = capsys.readouterr().out
        assert str(places[0]) in out and str(places[1]) in out and "nothing was changed" in out


def test_the_qa_password_is_added_to_the_live_settings_wherever_they_are(driver, places):
    env = give_db(places[1]) / ".env"
    env.write_text("KEEP=1")
    pw = driver.ensure_qa_password()
    assert env.read_text().startswith("KEEP=1\n") and f"ROLLCALL_QA_PASSWORD={pw}\n" in env.read_text()
    assert driver.ensure_qa_password() == pw and env.stat().st_mode & 0o777 == 0o600


def test_no_settings_file_is_ever_made(driver, places, monkeypatch, capsys):
    for p in places:
        p.mkdir(parents=True)
    with pytest.raises(SystemExit):
        driver.ensure_qa_password()  # no database: no home
    give_db(places[1])
    with pytest.raises(SystemExit):
        driver.ensure_qa_password()  # the home, without its .env
    assert "is missing; it is never made here" in capsys.readouterr().out
    monkeypatch.setenv("EPD_PROD_ENV_FILE", str(places[0] / "named.env"))
    driver._live_paths(places[1])
    with pytest.raises(SystemExit):
        driver.ensure_qa_password()  # a named one that is not there
    assert not [*places[0].rglob("*.env"), *places[1].rglob("*.env")]


def test_the_driver_can_be_imported_and_asked_for_help_where_there_is_no_rollcall(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("EPD_")} | {"HOME": str(tmp_path)}
    r = subprocess.run([sys.executable, "-B", str(BIN / "epd_loop.py"), "--help"], env=env, text=True, capture_output=True)
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / "rollcall").exists() and not (tmp_path / "live-data").exists()


# ---- the release hook -------------------------------------------------------------------------------


@pytest.mark.parametrize("in_both", [True, False])
def test_the_hook_refuses_before_it_touches_the_clone(tmp_path, places, monkeypatch, capsys, in_both):
    cd = fresh_module(tmp_path, monkeypatch)
    monkeypatch.setattr(cd.rollcall_home, "PLACES", places)
    monkeypatch.delenv("EPD_PROD_HOME")
    for p in places if in_both else ():
        give_db(p)
    for name in ("ensure_clone", "fetch_head", "checkout", "run_release"):
        monkeypatch.setattr(cd, name, lambda *a: pytest.fail("the clone was touched"))
    for kind in cd.KINDS:
        assert cd.deploy(A, kind, "why") == 1
        assert "refused:" in (out := capsys.readouterr().out) and all(str(p) in out for p in places)


def test_the_hook_links_and_releases_with_the_home_it_found(tmp_path, places, monkeypatch):
    cd = fresh_module(tmp_path, monkeypatch)
    monkeypatch.setattr(cd.rollcall_home, "PLACES", places)
    monkeypatch.delenv("EPD_PROD_HOME")
    give_db(places[1])
    got = []
    monkeypatch.setattr(cd, "ensure_clone", lambda: None)
    monkeypatch.setattr(cd, "fetch_head", lambda: A)
    monkeypatch.setattr(cd, "checkout", lambda sha, home: got.append(home))
    monkeypatch.setattr(cd, "run_release", lambda sha, kind, reason, home: got.append(home) or (0, "ok"))
    assert cd.deploy(A, "deploy", "why") == 0 and got == [places[1], places[1]]
