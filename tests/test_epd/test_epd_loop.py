"""The EPD driver's bookkeeping: the backlog, a proposal's candidates, picking a bet, collecting a run.

Everything that talks to temper, standee, GitHub or git is patched out; what is under test is the
state the driver keeps on disk and the decisions it takes from it. The driver reads its root from
EPD_WORKSPACES at import, so each test imports it fresh into a temporary tree.
"""

import datetime as dt
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

DRIVER = Path(__file__).resolve().parents[2] / "configs" / "epd" / "bin" / "epd_loop.py"

PITCH = """# Bet {bet_id}: {title}

## Problem

Nothing on the Trade page says which expiries the roll rule considers.

## Invariant

{invariant}

## Success threshold

3 of 3 rejected strikes name the window.
"""


@pytest.fixture
def L(tmp_path, monkeypatch):
    """The driver, imported fresh against a temporary workspace tree, with the outside world stubbed."""
    ws = tmp_path / "workspaces"
    monkeypatch.setenv("EPD_WORKSPACES", str(ws))
    monkeypatch.setenv("EPD_REPO", "rollcall")
    # The driver also knows two paths outside the workspace tree, and they
    # are real: the owner's checkout, and prod's env file, which
    # ensure_qa_password() *appends to*. loop_inputs() asks for the QA
    # login, so on the owner's machine these tests were generating
    # passwords into the live RollCall's .env; on a runner, where the
    # directory does not exist, the same call raised FileNotFoundError.
    # Nothing in a test may reach either.
    monkeypatch.setenv("EPD_REPO_CHECKOUT", str(tmp_path / "checkout"))
    monkeypatch.setenv("EPD_PROD_ENV_FILE", str(tmp_path / "prod.env"))
    (tmp_path / "prod.env").write_text("")  # it is only ever added to, never made
    # The live data's home (var/ is the database) and the one-deploy-at-a-time lock: real paths on
    # this machine, so a temporary one here. ROLLCALL_HOME is set by the driver on import, and
    # monkeypatch puts the process's own value back afterwards.
    monkeypatch.setenv("EPD_PROD_HOME", str(tmp_path / "prod-home"))
    monkeypatch.setenv("ROLLCALL_HOME", str(tmp_path / "prod-home"))
    monkeypatch.setenv("EPD_DEPLOY_LOCK", str(tmp_path / "rollcall-cd" / "deploy.lock"))
    # Nor the autopilot's real temper key, which a write reads from its file on this host.
    monkeypatch.setenv("TEMPER_API_KEY_FILE", str(tmp_path / "no-api-key"))
    spec = importlib.util.spec_from_file_location("epd_loop_under_test", DRIVER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules.pop("epd_loop_under_test", None)
    spec.loader.exec_module(mod)
    mod.LOOP_DIR.mkdir(parents=True)
    mod.BETS_DIR.mkdir()
    mod.REPORTS_DIR.mkdir()
    (mod.LOOP_DIR / "goals.md").write_text("Ship the roll job.\n")
    (mod.LOOP_DIR / "profile.md").write_text("RollCall: covered calls.\n")
    (mod.LOOP_DIR / "reach.md").write_text("# What the checkers can reach\n")
    mod.ledger_write([])
    calls: dict[str, list] = {"standee_down": [], "release_task": [], "propose": [], "start": [],
                              "plan_snapshot": [], "drop_plan_snapshot": []}
    mod._real_cmd_propose = mod.cmd_propose
    mod._real_market_window = mod.market_window
    mod._real_bet_window = mod.bet_window
    mod._real_start_bet = mod.start_bet
    monkeypatch.setattr(mod, "market_window", lambda: (True, "the market is open; it closes Thu Sep 24 13:00 PDT",
                                                        dt.datetime.now(dt.UTC)))
    monkeypatch.setattr(mod, "bet_window", lambda plan=True: (True, "the market is open; it closes Thu Sep 24 13:00 PDT",
                                                              dt.datetime.now(dt.UTC)))
    # The plan stage's snapshot of origin/<base> is made in the server container.
    monkeypatch.setattr(mod, "plan_snapshot", lambda bet_id: calls["plan_snapshot"].append(bet_id)
                        or mod.PLANS_DIR / f"epd-{bet_id}")
    monkeypatch.setattr(mod, "drop_plan_snapshot", lambda bet_id: calls["drop_plan_snapshot"].append(bet_id))
    # So is the pitch stage's copy of the code at the round's commit.
    calls["code_snapshot"] = []
    monkeypatch.setattr(mod, "code_snapshot", lambda head: calls["code_snapshot"].append(head)
                        or mod.CODE_DIR / head[:12])
    monkeypatch.setattr(mod, "require_prod_paper_login", lambda bet_id: None)
    # The token pool is the live server's; no test asks it.
    mod._real_require_models = getattr(mod, "require_models", None)
    monkeypatch.setattr(mod, "require_models", lambda what: None, raising=False)
    # No test reads the real paper keys: one that reaches Alpaca without stubbing it dies on "no keys".
    monkeypatch.setattr(mod, "PAPER_KEYS_FILE", tmp_path / "dev.env")
    mod._real_standee_down = mod.standee_down
    monkeypatch.setattr(mod, "standee_down", lambda env: calls["standee_down"].append(env) or True)
    monkeypatch.setattr(mod, "release_task", lambda bet_id: calls["release_task"].append(bet_id))
    calls["push_branch"] = []
    mod._real_push_branch = mod.push_branch
    monkeypatch.setattr(mod, "push_branch", lambda bet_id: calls["push_branch"].append(bet_id) or True)
    monkeypatch.setattr(mod, "require_tools", lambda *names: None)
    monkeypatch.setattr(mod, "run_cost", lambda run_id, upto=None: (None, None))
    monkeypatch.setattr(mod, "config_versions", lambda wf: {"workflow:" + wf: 1})
    monkeypatch.setattr(mod, "config_versions_all", lambda: {"workflow:epd_loop": 4})
    monkeypatch.setattr(mod, "cmd_propose", lambda keep, wait: calls["propose"].append((keep, wait)))
    monkeypatch.setattr(mod, "start_bet", lambda bet_id, keep, wait: calls["start"].append(bet_id))
    monkeypatch.setattr(mod, "get_run", lambda rid: {"status": "completed", "workflow_output": {}})
    mod._calls = calls
    return mod


def propose(L, round_id="r001", bets=("b001", "b002"), empty=("b003",), env="epd-r001"):
    """A proposal round as the driver leaves it once the run is collected: pitches on disk, ledger rows."""
    rdir = L.REPORTS_DIR / round_id
    rdir.mkdir()
    (rdir / "report.md").write_text("# Report\n\nThe roll window is invisible.\n")
    slots = list(bets) + list(empty)
    for b in slots:
        (L.BETS_DIR / b).mkdir()
    for b in bets:
        (L.BETS_DIR / b / "bet.md").write_text(PITCH.format(bet_id=b, title=f"Title of {b}", invariant=f"Invariant of {b}."))
    rd = {"round_id": round_id, "env": env, "url": "https://x", "slots": slots, "_run_id": "run-" + round_id}
    out = {
        "report_summary": "the window is invisible",
        "candidates": [{"bet_id": b, "title": f"Title of {b}", "invariant": f"Invariant of {b}.",
                        "threshold": f"threshold {b}", "rank": i + 1, "why": "because", "appetite_hours": 4}
                       for i, b in enumerate(bets)],
        "walk_1": "walk one", "walk_2": "walk two", "walk_3": "walk three",
        "_run_id": "run-" + round_id, "_versions": {"workflow:epd_propose": 1},
    }
    L.finish_round(rd, out, keep=False)
    return rd


# ------------------------------------------------------------------ files --


def test_write_replaces_a_file_this_user_cannot_open_for_writing(L, tmp_path):
    p = L.LOOP_DIR / "bet.json"
    p.write_text("theirs")
    os.chmod(p, 0o444)  # the container's user wrote it; we can read it, not open it for writing
    L.write(p, "ours")
    assert p.read_text() == "ours"
    assert stat.S_IMODE(p.stat().st_mode) == 0o666
    assert not list(L.LOOP_DIR.glob(".bet.json.*.tmp"))


def test_start_bet_opens_the_bet_dir_to_the_container(L, monkeypatch):
    # b010, 2026-09-23: a bet dir made by a plain mkdir (0o775, files 0o664) let the container's user
    # write nothing: its tasks node could not save tasks.json, and its ship node died on build.json,
    # then on bet.json, which it rewrites in place.
    bdir = L.BETS_DIR / "b050"
    bdir.mkdir()
    os.chmod(bdir, 0o775)
    (bdir / "bet.json").write_text("{}")
    os.chmod(bdir / "bet.json", 0o664)
    submitted = []
    monkeypatch.setattr(L, "loop_inputs", lambda bet_id: {"bet_id": bet_id})
    monkeypatch.setattr(L, "post_run", lambda wf, inputs, ws: submitted.append(inputs) or "run-1")
    L._real_start_bet("b050", keep=False, wait=False)
    assert stat.S_IMODE(bdir.stat().st_mode) == 0o777
    assert stat.S_IMODE((bdir / "bet.json").stat().st_mode) == 0o666
    # epd_loop v8: the plan stage reads a snapshot of origin/<base> and writes its plan in the bet dir
    assert L._calls["plan_snapshot"] == ["b050"]
    assert stat.S_IMODE((bdir / "plan").stat().st_mode) == 0o777
    assert submitted == [{"bet_id": "b050"}]
    assert L.load_state("b050")["stages"]["loop"]["_run_id"] == "run-1"


# ---------------------------------------------------------------- backlog --


def test_backlog_reads_sections_in_order_with_notes_and_ignores_prose(L):
    L.ensure_backlog()
    assert L.read(L.BACKLOG).startswith("# Backlog")
    assert L.backlog() == [] and L.backlog_lines() == []
    L.write(L.BACKLOG, "# Backlog\n\nb004  the one that matters\n\n## Queue\n- b002\n1. b009 -- after b002\n"
                       "not a bet: b001 is mentioned here\n\n## Later\nb011  when fills ship\n\n## Declined\n"
                       "b006  too broad\n* b005  \u2192 recorded 2026-09-21 10:00 UTC\n")
    # lines above any heading are the queue; `## Later` is the owner's own and left alone
    assert L.backlog() == [("b004", "the one that matters"), ("b002", ""), ("b009", "after b002")]
    assert L.backlog_lines() == [
        ("queue", "b004", "the one that matters", ""), ("queue", "b002", "", ""), ("queue", "b009", "after b002", ""),
        ("declined", "b006", "too broad", ""), ("declined", "b005", "", "recorded 2026-09-21 10:00 UTC")]
    L.backlog_mark("queue", "b002", "taken now")
    assert [b for b, _ in L.backlog()] == ["b004", "b009"]
    text = L.read(L.BACKLOG)
    assert "- b002  \u2192 taken now\n" in text and "not a bet" in text and "b011  when fills ship" in text
    L.backlog_append("queue", "b012")
    L.backlog_append("declined", "b013  no")
    lines = L.read(L.BACKLOG).splitlines()
    assert lines[lines.index("not a bet: b001 is mentioned here") + 1] == "b012", "appended at the end of its section"
    assert lines[-1] == "b013  no"
    assert [b for b, _ in L.backlog()] == ["b004", "b009", "b012"]


def test_approve_queues_once_and_reject_records_without_removing(L):
    propose(L)
    L.approve("b002", None)
    L.approve("b001", "second, after b002")
    L.approve("b002", None)  # already there
    assert L.backlog() == [("b002", ""), ("b001", "second, after b002")]
    with pytest.raises(SystemExit):
        L.approve("b003", None)  # an empty slot: nothing was pitched there
    L.reject("b001", "too broad")
    assert L.backlog() == [("b002", "")], "the queue line stays, marked as overtaken by the decline"
    lines = [(s, b, why, mark.split(" ")[0]) for s, b, why, mark in L.backlog_lines()]
    assert lines == [("queue", "b002", "", ""), ("queue", "b001", "second, after b002", "declined"),
                     ("declined", "b001", "too broad", "recorded")]
    row = {r["bet_id"]: r for r in L.ledger_rows()}["b001"]
    assert row["status"] == "rejected" and row["outcome"] == "declined: too broad"
    assert "Declined on" in L.read(L.BETS_DIR / "b001" / "decision.md")
    assert (L.BETS_DIR / "b001" / "bet.md").exists(), "nothing on disk goes"
    decisions = [json.loads(ln) for ln in L.DECISIONS.read_text().splitlines()]
    assert decisions[-1]["decision"] == "reject" and decisions[-1]["where"] == "cli"
    assert L.pick_bet() == "b002"
    assert L.backlog() == []
    marks = {b: mark for s, b, _, mark in L.backlog_lines() if s == "queue"}
    assert marks["b002"].startswith("taken ") and marks["b001"].startswith("declined ")


def test_a_duplicate_is_declined_but_not_counted_against_its_pitch(L):
    propose(L)
    with pytest.raises(SystemExit):
        L.reject("b001", "same problem", duplicate_of="b003")  # an empty slot: nothing to duplicate
    L.reject("b001", "the same empty-account error", duplicate_of="b002")
    row = {r["bet_id"]: r for r in L.ledger_rows()}["b001"]
    assert row["status"] == "rejected"
    assert row["outcome"] == "declined: duplicate of b002: the same empty-account error"
    decisions = [json.loads(ln) for ln in L.DECISIONS.read_text().splitlines()]
    assert decisions[-1]["decision"] == "duplicate" and decisions[-1]["bet_id"] == "b001"
    L.reject("b002", "too broad")
    card = L.scorecard()
    assert "0/1 approve" in card, "only the real reject is a verdict on a pitch"
    assert "duplicate of b002" in card, "the duplicate is still listed with the decisions"


def test_declines_written_in_the_file_are_recorded_with_the_reason(L, capsys):
    propose(L)
    L.write(L.BACKLOG, L.BACKLOG_HEADER + "b001  no: the window is a Settings bug\nb077  typo\nb002\n")
    L.record_declines()
    row = {r["bet_id"]: r for r in L.ledger_rows()}
    assert row["b001"]["status"] == "rejected" and row["b001"]["outcome"] == "declined: no: the window is a Settings bug"
    assert row["b002"]["status"] == "rejected" and row["b002"]["outcome"].startswith("declined: declined in backlog.md")
    decisions = [json.loads(ln) for ln in L.DECISIONS.read_text().splitlines()]
    assert [(d["bet_id"], d["decision"], d["where"]) for d in decisions] == [("b001", "reject", "backlog"), ("b002", "reject", "backlog")]
    marks = {b: mark for s, b, _, mark in L.backlog_lines() if s == "declined"}
    assert marks["b001"].startswith("recorded ") and marks["b002"].startswith("recorded ") and marks["b077"] == ""
    assert "b077, which has no pitch on file" in capsys.readouterr().out
    L.record_declines()  # idempotent: nothing new
    assert len(L.DECISIONS.read_text().splitlines()) == 2
    assert L.waiting_bets() == []


def test_a_declined_bet_listed_in_the_queue_is_reopened(L):
    propose(L)
    L.reject("b001", "not now")
    L.approve("b001", "changed my mind")
    assert L.pick_bet() == "b001"
    assert L.load_state("b001")["status"] == "approved"
    decisions = [(json.loads(ln)["decision"], json.loads(ln)["where"]) for ln in L.DECISIONS.read_text().splitlines()]
    assert decisions == [("reject", "cli"), ("reopen", "backlog"), ("approve", "backlog")]
    assert [(s, b, bool(m)) for s, b, _, m in L.backlog_lines()] == [("queue", "b001", True), ("declined", "b001", True)]


# --------------------------------------------------------------- proposal --


def test_finish_round_records_the_pitches_and_prunes_empty_slots(L):
    propose(L)
    assert not (L.BETS_DIR / "b003").exists(), "an empty slot is removed"
    rows = {r["bet_id"]: r for r in L.ledger_rows()}
    assert set(rows) == {"b001", "b002"}
    assert rows["b001"]["status"] == "proposed" and rows["b001"]["threshold"] == "threshold b001"
    assert rows["b001"]["title"] == "Title of b001"
    bet = json.loads((L.BETS_DIR / "b002" / "bet.json").read_text())
    assert bet["round"] == "r001" and bet["rank"] == 2 and bet["invariant"] == "Invariant of b002."
    rd = L.load_round("r001")
    assert rd["candidates"] == ["b001", "b002"] and rd["_collected"]
    assert (L.REPORTS_DIR / "r001" / "walk_2.md").read_text() == "walk two"
    assert L._calls["standee_down"] == ["epd-r001"]
    assert L.open_round() is None
    assert L.open_bet() is None, "candidates wait; nothing is open"
    assert L.waiting_bets() == ["b001", "b002"]
    assert L.report_path_for("b001") == L.REPORTS_DIR / "r001" / "report.md"


def test_report_path_for_a_bet_from_before_rounds(L):
    (L.BETS_DIR / "b000").mkdir()
    (L.BETS_DIR / "b000" / "bet.json").write_text(json.dumps({"title": "old"}))
    assert L.report_path_for("b000") == L.BETS_DIR / "b000" / "report.md"


def test_new_bet_ids_skip_taken_slots(L):
    propose(L)  # b001, b002 on the ledger; b003 pruned
    (L.BETS_DIR / "b004").mkdir()  # a directory, no ledger row: still taken
    assert L.new_bet_ids(3) == ["b003", "b005", "b006"]


# ------------------------------------------------------------------- pick --


def test_pick_bet_takes_the_top_line_and_signs_the_pitch_as_it_stands(L):
    propose(L)
    # the owner edits b002's invariant before listing it first
    (L.BETS_DIR / "b002" / "bet.md").write_text(PITCH.format(bet_id="b002", title="Title of b002",
                                                              invariant="Every rejection names the window."))
    L.ensure_backlog()
    L.backlog_append("queue", "b002  do this first")
    L.backlog_append("queue", "b001")
    assert L.pick_bet() == "b002"
    st = L.load_state("b002")
    assert st["status"] == "approved"
    assert st["stages"]["gate"]["edited"] == ["invariant"]
    assert st["stages"]["gate"]["invariant"] == "Every rejection names the window."
    bet = json.loads((L.BETS_DIR / "b002" / "bet.json").read_text())
    assert bet["invariant"] == "Every rejection names the window."
    decision = L.read(L.BETS_DIR / "b002" / "decision.md")
    assert "listed in backlog.md" in decision and "edited the pitch's invariant" in decision and "do this first" in decision
    assert L.backlog() == [("b001", "")]
    assert "b002  do this first  \u2192 taken " in L.read(L.BACKLOG), "the line stays, with the loop's receipt"
    assert L.open_bet() == "b002"
    assert L.waiting_bets() == ["b001"]
    row = json.loads(L.DECISIONS.read_text().splitlines()[-1])
    assert row == {**row, "bet_id": "b002", "kind": "bet", "decision": "approve", "where": "backlog", "note": "do this first"}


def test_pick_bet_marks_and_skips_lines_that_name_nothing_waiting(L):
    propose(L)
    L.write(L.BACKLOG, L.BACKLOG_HEADER.replace("## Declined", "b077\nb002\n\n## Declined"))
    assert L.pick_bet() == "b002"
    assert L.backlog() == []
    L.backlog_append("queue", "b002")
    assert L.pick_bet() is None, "b002 is open now, not waiting"
    assert L.backlog() == []
    marks = [(b, mark.split(" ")[0], mark.rsplit(": ", 1)[-1]) for s, b, _, mark in L.backlog_lines() if s == "queue"]
    assert marks[0] == ("b077", "skipped", "no pitch on file")
    assert marks[1][:2] == ("b002", "taken")
    assert marks[2] == ("b002", "skipped", "already approved")


# -------------------------------------------------------------------- run --


def test_run_proposes_when_nothing_is_on_file(L):
    L.cmd_run(keep=False, wait=False, propose=False, retry=False)
    assert L._calls["propose"] == [(False, False)] and L._calls["start"] == []


def test_run_with_nothing_on_file_and_the_market_shut_says_so_and_is_not_an_error(L, monkeypatch, capsys):
    at = dt.datetime(2026, 9, 24, 13, 45, tzinfo=dt.UTC)
    monkeypatch.setattr(L, "market_window", lambda: (False, "the market is shut; it opens Thu Sep 24 06:30 PDT", at))
    L.cmd_run(keep=False, wait=False, propose=False, retry=False)
    assert L._calls["propose"] == [] and L._calls["start"] == []
    out = capsys.readouterr().out
    assert "no candidates on file, and the market is shut" in out and "`propose --when-open` arms" in out


def test_run_waits_for_the_owner_when_candidates_are_not_listed(L, capsys):
    propose(L)
    L.cmd_run(keep=False, wait=False, propose=False, retry=False)
    assert L._calls["propose"] == [] and L._calls["start"] == []
    assert "waiting for your word: b001, b002" in capsys.readouterr().out


def test_run_starts_the_top_backlog_bet(L):
    propose(L)
    L.approve("b002", None)
    L.cmd_run(keep=False, wait=False, propose=False, retry=False)
    assert L._calls["start"] == ["b002"] and L._calls["propose"] == []
    assert L.load_state("b002")["status"] == "approved"


def test_run_propose_flag_proposes_whatever_the_backlog_holds(L):
    propose(L)
    L.approve("b001", None)
    L.cmd_run(keep=False, wait=False, propose=True, retry=False)
    assert L._calls["propose"] == [(False, False)] and L._calls["start"] == []
    assert L.backlog() == [("b001", "")]


def test_run_leaves_a_running_proposal_alone(L, monkeypatch):
    rd = {"round_id": "r001", "env": "epd-r001", "slots": ["b001"], "_run_id": "run-r001"}
    L.REPORTS_DIR.joinpath("r001").mkdir()
    L.save_round(rd)
    monkeypatch.setattr(L, "get_run", lambda rid: {"status": "running", "nodes": [{"name": "walks", "status": "running"}]})
    L.cmd_run(keep=False, wait=False, propose=False, retry=False)
    assert L._calls["propose"] == [] and L._calls["start"] == []
    assert L.open_round() == "r001"


def test_run_leaves_a_running_bet_alone_and_reports_a_failed_one(L, monkeypatch, capsys):
    propose(L)
    L.approve("b001", None)
    assert L.pick_bet() == "b001"
    st = L.load_state("b001")
    st["status"] = "running"
    st["stages"]["loop"] = {"_run_id": "run-b001"}
    L.save_state(st)
    monkeypatch.setattr(L, "get_run", lambda rid: {"status": "running", "nodes": []})
    L.cmd_run(keep=False, wait=False, propose=False, retry=False)
    assert L._calls["start"] == [] and L._calls["propose"] == []
    monkeypatch.setattr(L, "get_run", lambda rid: {"status": "failed", "error_message": "1 node(s) failed: build"})
    monkeypatch.setattr(L, "rate_limited", lambda rid: False)
    L.cmd_run(keep=False, wait=False, propose=False, retry=False)
    assert L._calls["start"] == [], "a failed run is not retried on its own"
    assert "ended failed: 1 node(s) failed: build" in capsys.readouterr().out
    L.cmd_run(keep=False, wait=False, propose=False, retry=True)
    assert L._calls["start"] == ["b001"], "--retry starts the same bet over"


def test_measure_alone_finds_what_the_composed_loop_recorded(L, monkeypatch):
    """`stage measure --bet X` read stages["build"], which the composed loop never writes -- it
    records under stages["loop"]. So measuring a bet the loop built ran with build_summary=""
    (measuring a change without being told what it claims to do) and skipped the teardown, since
    the env_name it looks for was in the dict it did not read. b004 and b005 were both shipped
    this way."""
    propose(L, bets=("b001",), empty=())
    bdir = L.BETS_DIR / "b001"
    st = L.load_state("b001")
    st["status"] = "shipped"
    st["stages"]["loop"] = {"env_name": "rollcall-dev-epd-b001",
                            "deploy_url": "https://epd-b001.dev.example.com"}
    st["stages"]["ship"] = {"prod_url": "https://prod.example.com", "prod_qa": True}
    L.save_state(st)
    # build.json carries the summary; the loop record carries env_name. Neither has both.
    (bdir / "build.json").write_text(json.dumps(
        {"branch": "epd-b001", "implement_summary": "Made the roll say when it fills."}))

    seen: dict = {}
    monkeypatch.setattr(L, "wait_for_url", lambda *a, **k: None)
    monkeypatch.setattr(L, "preflight_login", lambda *a, **k: None)
    monkeypatch.setattr(L, "ensure_qa_password", lambda: "pw")
    monkeypatch.setattr(L, "standee_down", lambda env: seen.setdefault("down", env))
    monkeypatch.setattr(L, "ledger_upsert", lambda *a, **k: None)

    def fake_run_workflow(name, inputs, **kw):
        seen["inputs"] = inputs
        (bdir / "outcome.md").write_text("# outcome\n")
        return {"verdict": "kept", "summary": "it held", "threshold_met": True}

    monkeypatch.setattr(L, "run_workflow", fake_run_workflow)
    L.stage_measure(L.load_state("b001"), keep=False)

    assert seen["inputs"]["build_summary"] == "Made the roll say when it fills.", (
        "the measurer must be told what the build claims to do"
    )
    assert seen["inputs"]["app_url"] == "https://prod.example.com", "shipped means measure on prod"
    assert seen.get("down") == "rollcall-dev-epd-b001", "the branch stack is reclaimed afterwards"


def test_a_measure_run_alone_releases_the_worktree(L, monkeypatch):
    """RETRO gap 7: `collect` releases a bet's worktree, local branch and claim (finish_loop), but a
    measure run by hand never did, so worktrees of measured bets piled up (b005, b015, b020, b021,
    b023, b024). Once the live check has run, the build's copies have done their job."""
    propose(L, bets=("b001",), empty=())
    bdir = L.BETS_DIR / "b001"
    st = L.load_state("b001")
    st["status"] = "shipped"
    st["stages"]["loop"] = {"env_name": "rollcall-dev-epd-b001", "deploy_url": "https://epd-b001.dev.example.com"}
    st["stages"]["ship"] = {"prod_url": "https://prod.example.com", "prod_qa": True}
    L.save_state(st)
    monkeypatch.setattr(L, "wait_for_url", lambda *a, **k: None)
    monkeypatch.setattr(L, "preflight_login", lambda *a, **k: None)
    monkeypatch.setattr(L, "ensure_qa_password", lambda: "pw")
    monkeypatch.setattr(L, "ledger_upsert", lambda *a, **k: None)

    released_while_measuring: list = []

    def fake_run_workflow(name, inputs, **kw):
        released_while_measuring.append(list(L._calls["release_task"]))
        (bdir / "outcome.md").write_text("# outcome\n")
        return {"verdict": "iterate", "summary": "3 of 4", "threshold_met": False}

    monkeypatch.setattr(L, "run_workflow", fake_run_workflow)
    L.stage_measure(L.load_state("b001"), keep=False)
    assert released_while_measuring == [[]], "the worktree stays until the live check has run"
    assert L._calls["release_task"] == ["b001"], "the measure releases the build's worktree afterwards"

    # the measure after the close runs the same stage again: still one bet, nothing new to hold
    L.stage_measure(L.load_state("b001"), keep=True)
    assert L._calls["release_task"] == ["b001", "b001"], "a second measure finds nothing and says so"


def _running_bet(L, bet_id: str, run_id: str) -> None:
    L.approve(bet_id, None)
    assert L.pick_bet() == bet_id
    st = L.load_state(bet_id)
    st["status"] = "running"
    st["stages"]["loop"] = {"_run_id": run_id}
    st["stages"]["ship"] = {"pr": f"https://x/pull/{bet_id[-1]}"}
    L.save_state(st)


def test_run_builds_the_next_bet_while_a_pr_waits_for_the_owner(L, monkeypatch, capsys):
    """A run parked at the deploy gate is the owner's to decide, in his own time; the loop does
    not idle behind it. b004 sat at its gate with b005 approved and nothing running."""
    propose(L, bets=("b001", "b002", "b003"), empty=())
    _running_bet(L, "b001", "run-b001")
    monkeypatch.setattr(L, "get_run", lambda rid: {"status": "running", "nodes": [{"name": "deploy", "status": "running"}]})
    parked = {"run-b001": [{"node_name": "deploy", "status": "waiting", "opened_at": "2026-09-21T07:00:38Z"}]}
    monkeypatch.setattr(L, "run_gate_decisions", lambda rid: parked.get(rid, []))
    L.approve("b002", None)
    L.cmd_run(keep=False, wait=False, propose=False, retry=False)
    assert L._calls["start"] == ["b002"], "the next approved bet starts behind the parked one"
    out = capsys.readouterr().out
    assert "b001: waiting for you since 2026-09-21T07:00 — merge it, send it back with a note, " \
           "or close it: https://x/pull/1" in out, "the parked line says what the owner can do"
    assert L.open_bets() == ["b001", "b002"] and L.open_bet() == "b002"
    # the second one is now running: nothing more starts
    st = L.load_state("b002")
    st["stages"]["loop"] = {"_run_id": "run-b002"}
    L.save_state(st)
    L.approve("b003", None)
    L.cmd_run(keep=False, wait=False, propose=False, retry=False)
    assert L._calls["start"] == ["b002"], "one build at a time"
    # the second one parks too: two PRs wait, and the loop starts no third
    parked["run-b002"] = [{"node_name": "deploy", "status": "waiting", "opened_at": "2026-09-21T09:00:00Z"}]
    L.cmd_run(keep=False, wait=False, propose=False, retry=False)
    assert L._calls["start"] == ["b002"]
    assert "2 PR(s) waiting for your word (b001, b002); the loop starts no more" in capsys.readouterr().out
    assert [b for b, _ in L.backlog()] == ["b003"], "b003 stays queued, unpicked"


def test_a_completed_run_that_reports_nothing_does_not_overwrite_what_happened(L, monkeypatch, capsys):
    """b004's PR was merged, deployed and measured; temper mapped no outputs on the resumed run,
    and the driver recorded "stopped after build=None" over it. A blank run report is temper's
    failure to say, not the bet's failure to happen."""
    propose(L, bets=("b001",), empty=())
    _running_bet(L, "b001", "run-b001")
    st = L.load_state("b001")
    st["status"] = "pr_opened"
    st["stages"]["ship"] = {"pr": "https://x/pull/1", "pr_number": 1}
    L.save_state(st)
    monkeypatch.setattr(L, "get_run", lambda rid: {"status": "completed", "workflow_output": None, "nodes": []})
    monkeypatch.setattr(L, "run_gate_decisions", lambda rid: [])

    assert L.collect_bet("b001", keep=False, retry=False) is False
    after = L.load_state("b001")
    assert after["status"] == "pr_opened", "the bet keeps the status its own files recorded"
    assert "loop" not in after["stages"] or not after["stages"]["loop"].get("_collected")
    out = capsys.readouterr().out
    assert "completed but reported no outputs" in out and "`pr_opened`" in out


def test_a_failed_bet_stops_the_loop_even_behind_a_parked_one(L, monkeypatch, capsys):
    propose(L, bets=("b001", "b002", "b003"), empty=())
    _running_bet(L, "b001", "run-b001")
    _running_bet(L, "b002", "run-b002")
    monkeypatch.setattr(L, "run_gate_decisions",
                        lambda rid: [{"node_name": "deploy", "status": "waiting"}] if rid == "run-b001" else [])
    monkeypatch.setattr(L, "get_run", lambda rid: {"status": "running", "nodes": []} if rid == "run-b001"
                        else {"status": "failed", "error_message": "1 node(s) failed: build"})
    monkeypatch.setattr(L, "rate_limited", lambda rid: False)
    L.approve("b003", None)
    L.cmd_run(keep=False, wait=False, propose=False, retry=False)
    assert L._calls["start"] == [], "a failed bet needs the owner (or --retry); nothing new starts"
    out = capsys.readouterr().out
    assert "b001: waiting for you" in out and "b002: run run-b002 ended failed" in out


# ---------------------------------------------------------------- collect --


def test_finish_loop_records_a_measured_bet_off_its_pitch(L):
    propose(L)
    L.approve("b001", None)
    L.pick_bet()
    st = L.load_state("b001")
    out = {"verdict": "kept", "vacuous_criteria": 0, "threshold_met": True, "outcome_summary": "3 of 3 name the window",
           "right_threshold": "yes", "shipped": "shipped", "merge_sha": "abcdef0123456789", "pr": "https://x/pull/9",
           "build_verdict": "approve", "implement_commit": "deadbee", "env_name": "epd-b001", "_run_id": "run-b001"}
    L.finish_loop(st, out, keep=False)
    row = {r["bet_id"]: r for r in L.ledger_rows()}["b001"]
    assert row["status"] == "kept" and row["title"] == "Title of b001" and row["threshold"] == "threshold b001"
    assert row["outcome"].startswith("kept: 3 of 3 name the window")
    assert L._calls["standee_down"] == ["epd-r001", "epd-b001"]
    assert L._calls["release_task"] == ["b001"]
    assert L.open_bet() is None
    assert L.previous_bet_id() is None, "no outcome.md on disk in this test; nothing to inherit"


def test_finish_loop_downgrades_a_vacuous_kept_and_keeps_a_shipped_bet_open(L):
    propose(L)
    L.approve("b001", None)
    L.pick_bet()
    st = L.load_state("b001")
    L.finish_loop(st, {"verdict": "kept", "vacuous_criteria": 2, "outcome_summary": "s", "shipped": "shipped",
                       "merge_sha": "abc"}, keep=True)
    assert L.ledger_rows()[0]["status"] == "iterate"
    assert L._calls["standee_down"] == ["epd-r001"], "--keep leaves the build's stack"
    # shipped, but measure never reported: the bet stays open for `stage measure`
    L.approve("b002", None)
    L.pick_bet()
    st = L.load_state("b002")
    L.finish_loop(st, {"shipped": "shipped", "merge_sha": "0123456789abcdef", "build_verdict": "approve"}, keep=False)
    row = {r["bet_id"]: r for r in L.ledger_rows()}["b002"]
    assert row["status"] == "shipped" and row["outcome"] == "shipped as 0123456789ab; not measured"
    assert L.open_bet() == "b002"
    assert L._calls["release_task"] == ["b001", "b002"]


def test_finish_loop_records_the_owners_no_on_the_pr(L):
    propose(L)
    L.approve("b001", None)
    L.pick_bet()
    st = L.load_state("b001")
    L.finish_loop(st, {"shipped": "changes_requested", "pr": "https://x/pull/3", "build_verdict": "approve"}, keep=False)
    assert L.ledger_rows()[0]["status"] == "changes_requested"
    assert L.open_bet() is None and L._calls["release_task"] == ["b001"]


def test_a_stopped_bet_pushes_its_branch_then_lets_go(L):
    # b047/b052 stopped short of a PR on 09-25 and held a claim, worktree, branch and stack volume until
    # 10-04: release_task ran only after the owner's word on a PR (Systems, epd_leftovers 8fd8530f).
    propose(L)
    L.approve("b001", None)
    L.pick_bet()
    st = L.load_state("b001")
    L.finish_loop(st, {"build_verdict": "request_changes", "env_name": "epd-b001"}, keep=False)
    assert L.load_state("b001")["status"] == "stopped" and "held" not in L.load_state("b001")
    assert L._calls["push_branch"] == ["b001"] and L._calls["release_task"] == ["b001"]
    assert L._calls["standee_down"][-1] == "epd-b001"


def test_a_stopped_bet_whose_push_fails_keeps_everything(L, monkeypatch):
    propose(L)
    L.approve("b001", None)
    L.pick_bet()
    monkeypatch.setattr(L, "push_branch", lambda bet_id: False)
    L.finish_loop(L.load_state("b001"), {"build_verdict": "request_changes"}, keep=False)
    assert L._calls["release_task"] == [], "unpushed commits are never released"


def test_a_stopped_bet_collected_with_keep_is_held_and_says_so(L):
    propose(L)
    L.approve("b001", None)
    L.pick_bet()
    L.finish_loop(L.load_state("b001"), {"build_verdict": "request_changes", "env_name": "epd-b001"}, keep=True)
    st = L.load_state("b001")
    assert st["held"]["why"].startswith("collected with --keep")
    assert L._calls["push_branch"] == [] and L._calls["release_task"] == []
    assert "epd-b001" not in L._calls["standee_down"]


def test_push_branch_pushes_from_the_checkout_and_drops_its_copy(L, monkeypatch):
    ran = []
    monkeypatch.setattr(L, "in_server", lambda cmd: subprocess.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(L, "trust_main_clone", lambda: None)
    monkeypatch.setattr(L, "sh", lambda cmd, cwd=None, check=True: ran.append(cmd)
                        or subprocess.CompletedProcess(cmd, 0, "", ""))
    assert L._real_push_branch("b001") is True
    assert [c[1] for c in ran] == ["fetch", "push", "branch"]
    assert ran[1][-2:] == ["origin", "epd-b001"]
    # the push fails -> False, and the copy in the checkout still goes
    ran.clear()
    monkeypatch.setattr(L, "sh", lambda cmd, cwd=None, check=True: ran.append(cmd)
                        or subprocess.CompletedProcess(cmd, 1 if cmd[1] == "push" else 0, "", ""))
    assert L._real_push_branch("b001") is False and ran[-1][1] == "branch"
    # no branch at all -> nothing to lose
    ran.clear()
    monkeypatch.setattr(L, "in_server", lambda cmd: subprocess.CompletedProcess(cmd, 1, "", ""))
    assert L._real_push_branch("b001") is True and ran == []


def test_standee_down_tells_a_gone_stack_from_a_leftover(L, monkeypatch, capsys):
    # standee exits 1 for an environment that is already gone and for a teardown it could not finish
    # (ops queue #64: those never say "no environment named"). Only the second is a leftover.
    def standee(rc, out="", err=""):
        monkeypatch.setattr(L, "sh", lambda cmd, cwd=None, check=True: subprocess.CompletedProcess(cmd, rc, out, err))
        return L._real_standee_down("rollcall-dev-epd-b001")

    assert standee(0) is True
    assert standee(1, err="no environment named 'rollcall-dev-epd-b001' (see `standee ls`)") is True
    assert "LEFTOVER" not in capsys.readouterr().out
    assert standee(1, err="volume rollcall-dev-epd-b001_rollcall_data is in use") is False
    assert "LEFTOVER" in capsys.readouterr().out


def test_down_by_hand_fails_when_a_stack_stays(L, monkeypatch):
    propose(L)
    st = L.load_state("b001")
    st["stages"]["loop"] = {"env_name": "rollcall-dev-epd-b001"}
    L.save_state(st)
    L.cmd_down("b001")
    assert L._calls["standee_down"][-1] == "rollcall-dev-epd-b001"
    monkeypatch.setattr(L, "standee_down", lambda env: False)
    with pytest.raises(SystemExit):
        L.cmd_down("b001")


def test_finish_loop_says_why_a_blocked_plan_built_nothing(L):
    # epd_loop v8: the plan stage's lead says BLOCKED (the pitch can't be built as written), so build,
    # ship, deploy and measure are skipped. The ledger says why; the plan snapshot is dropped.
    propose(L)
    L.approve("b001", None)
    L.pick_bet()
    st = L.load_state("b001")
    L.finish_loop(st, {"plan_status": "BLOCKED", "blocked_because": "no checker can reach the fill"}, keep=False)
    row = L.ledger_rows()[0]
    assert row["status"] == "stopped" and row["outcome"] == "plan BLOCKED: no checker can reach the fill"
    assert L._calls["drop_plan_snapshot"] == ["b001"]


OPEN = (True, "the market is open; it closes Thu Sep 24 13:00 PDT", None)
HOLDS = "Cash $98,543.60; equity $99,854.60.\nPositions:\n- F: 100 shares long, average $12.10, now $12.34"


def proposals_run_here(L, monkeypatch, market=OPEN) -> dict:
    """The real cmd_propose, with the stack, the clone, the market and temper stubbed; returns what they were asked."""
    seen: dict[str, list] = {"up": [], "runs": [], "preflight": [], "armed": [], "paper": []}
    monkeypatch.setattr(L, "cmd_propose", L._real_cmd_propose)
    monkeypatch.setattr(L, "paper_login_on", lambda env, url, account: seen["paper"].append((env, account)))
    monkeypatch.setattr(L, "refresh_main", lambda: "f52e741")
    monkeypatch.setattr(L, "wait_for_url", lambda url, timeout=240.0: None)
    monkeypatch.setattr(L, "preflight_login", lambda url, emails=(), *a, **k: seen["preflight"].append(emails))
    monkeypatch.setattr(L, "market_window", lambda: market)
    monkeypatch.setattr(L, "paper_account_state", lambda account: seen["paper"].append(("book", account)) or HOLDS)
    monkeypatch.setattr(L, "arm_proposal", lambda at, why, focus, keep, lens="": seen["armed"].append(
        (at, why, focus) + ((lens,) if lens else ())))

    def up(source, as_name, ttl):
        seen["up"].append(as_name)
        return f"rollcall-dev-{as_name}", f"https://{as_name}.example"

    def post(workflow, inputs, workspace):
        seen["runs"].append(inputs)
        return "run-" + inputs["round_id"]

    monkeypatch.setattr(L, "standee_up", up)
    monkeypatch.setattr(L, "post_run", post)
    return seen


def test_rounds_take_turns_on_the_paper_account_each_with_its_own_stack_slots_and_run(L, monkeypatch, capsys):
    seen = proposals_run_here(L, monkeypatch)
    L.cmd_propose_many(None, keep=False)
    run = {"status": "running", "nodes": [{"name": "report", "status": "running"}]}
    monkeypatch.setattr(L, "get_run", lambda rid: run)
    with pytest.raises(SystemExit):
        L.cmd_propose_many(None, keep=False)
    assert "r001's walkers are still on the paper account" in capsys.readouterr().out
    assert L.round_ids() == ["r001"] and seen["up"] == ["epd-r001"], "nothing is made while r001 walks"
    run["nodes"] = [{"name": "report", "status": "completed"}, {"name": "bet", "status": "running"}]
    L.cmd_propose_many(None, keep=False)
    assert L.open_rounds() == ["r001", "r002"], "a round writing its bets no longer holds the next one back"
    assert seen["up"] == ["epd-r001", "epd-r002"]
    slots = [L.load_round(r)["slots"] for r in L.open_rounds()]
    assert slots == [[f"b{i:03d}" for i in range(k, k + L.SLOTS)] for k in (1, 1 + L.SLOTS)], \
        "no slot is handed out twice"
    assert [r["slots"] for r in seen["runs"]] == [" ".join(s) for s in slots]
    assert [r["env_name"] for r in seen["runs"]] == ["rollcall-dev-epd-r001", "rollcall-dev-epd-r002"]
    assert seen["paper"] == [("rollcall-dev-epd-r001", "WALK"), ("book", "WALK"),
                             ("rollcall-dev-epd-r002", "WALK"), ("book", "WALK")], \
        "each round walks on the Walk paper account, not the one every dev stack shares, and reads that book"
    assert all((L.BETS_DIR / b).is_dir() for s in slots for b in s)


def test_the_walkers_sign_in_to_the_paper_login_and_are_told_what_it_holds(L, monkeypatch, capsys):
    seen = proposals_run_here(L, monkeypatch)
    L.cmd_propose_many(None, keep=False, focuses=["The Screener  and\n Browse", " "])
    assert seen["preflight"] == [("alpaca@rollcall.test",)], "the login the walkers use is the one checked"
    run = seen["runs"][0]
    assert run["paper_email"] == "alpaca@rollcall.test" and run["password"] == L.QA_PASSWORD
    assert run["account_state"] == HOLDS and run["market"] == OPEN[1]
    assert run["market_state"] == "open" == L.load_round("r001")["market_state"]
    assert run["focus"] == "The Screener and Browse" == L.load_round("r001")["focus"]
    L.cmd_status()
    assert "focus: The Screener and Browse" in capsys.readouterr().out


def test_a_round_whose_stack_fails_to_stand_up_gives_its_id_and_slots_back(L, monkeypatch):
    # 2026-09-23 21:45 PT: a gateway reload that hung failed `standee up`; r009 and b047-b051 were left
    # empty, and the next round would have been r010 with bets from b052.
    seen = proposals_run_here(L, monkeypatch)
    good_up = L.standee_up

    def hung(source, as_name, ttl):
        raise SystemExit("command failed (1): standee up")

    monkeypatch.setattr(L, "standee_up", hung)
    with pytest.raises(SystemExit):
        L.cmd_propose(keep=False, wait=False)
    assert L.round_ids() == [] and not list(L.BETS_DIR.glob("b[0-9][0-9][0-9]")), "nothing left behind"
    assert seen["runs"] == []

    monkeypatch.setattr(L, "standee_up", good_up)
    L.cmd_propose(keep=False, wait=False)
    assert L.round_ids() == ["r001"] and seen["up"] == ["epd-r001"], "the next round takes the id back"
    assert seen["runs"][0]["slots"].split()[0] == "b001", "and the slots"


def test_a_lens_says_who_walks_and_reaches_the_run_the_record_and_the_armed_round(L, monkeypatch, capsys):
    # The owner, 2026-09-23: "from lens of people that doesn't [know] anything about trading".
    shut = (False, "the market is shut; it opens Thu Sep 24 06:30 PDT", None)
    seen = proposals_run_here(L, monkeypatch, market=shut)
    clock = {"is_open": False, "timestamp": "2026-09-23T21:40:00-07:00",
             "next_open": "2026-09-24T09:30:00-04:00", "next_close": "2026-09-24T16:00:00-04:00"}
    monkeypatch.setattr(L, "market_clock", lambda: clock)
    L.cmd_propose_many(None, keep=False, focuses=["The Glossary"], after_close=True,
                       lens="people who know\n nothing  about trading")
    run = seen["runs"][0]
    assert run["lens"] == "people who know nothing about trading" == L.load_round("r001")["lens"]
    assert run["focus"] == "The Glossary"
    assert "lens: people who know nothing about trading" in capsys.readouterr().out
    L.cmd_status()
    assert "lens: people who know nothing about trading" in capsys.readouterr().out

    L.cmd_propose_many(None, keep=False, after_close=True)
    assert seen["runs"][1]["lens"] == "" == L.load_round("r002")["lens"], "no lens: the profile's user walks"

    at = dt.datetime(2026, 9, 24, 13, 45, tzinfo=dt.UTC)
    monkeypatch.setattr(L, "market_window", lambda: (False, "the market is shut", at))
    L.cmd_propose_many(None, keep=False, focuses=["Settings"], when_open=True, lens="a newcomer")
    assert seen["armed"] == [(at, "the market is shut", "Settings", "a newcomer")], "an armed round keeps it"


def test_more_than_one_round_at_once_is_refused_before_anything_is_made(L, monkeypatch):
    seen = proposals_run_here(L, monkeypatch)
    for count, focuses in ((3, []), (None, ["Analysis", "Screener"]), (1, ["Settings", "Alerts"])):
        with pytest.raises(SystemExit):
            L.cmd_propose_many(count, keep=False, focuses=focuses)
    assert seen["up"] == [] and seen["runs"] == [] and L.round_ids() == []


def test_a_shut_market_starts_nothing_and_when_open_arms_the_round_for_the_open(L, monkeypatch, capsys):
    at = dt.datetime(2026, 9, 24, 13, 45, tzinfo=dt.UTC)
    shut = (False, "the market is shut; it opens Thu Sep 24 06:30 PDT", at)
    seen = proposals_run_here(L, monkeypatch, market=shut)
    with pytest.raises(SystemExit):
        L.cmd_propose_many(None, keep=False)
    assert "`propose --when-open` arms the round for" in capsys.readouterr().out
    L.cmd_propose_many(None, keep=False, focuses=["Settings"], when_open=True)
    assert seen["armed"] == [(at, shut[1], "Settings")]
    assert seen["up"] == [] and seen["runs"] == [] and L.round_ids() == [] and not any(L.BETS_DIR.iterdir()), (
        "no stack, no round, no slot while the market is shut")


def test_an_after_close_round_walks_now_with_the_market_shut_and_every_node_is_told(L, monkeypatch, capsys):
    # The owner, 2026-09-23 evening: walks that night; "theres alot to improve from ux perspective".
    shut = (False, "the market is shut; it opens Thu Sep 24 06:30 PDT", None)
    seen = proposals_run_here(L, monkeypatch, market=shut)
    clock = {"is_open": False, "timestamp": "2026-09-23T21:10:00-07:00",
             "next_open": "2026-09-24T09:30:00-04:00", "next_close": "2026-09-24T16:00:00-04:00"}
    monkeypatch.setattr(L, "market_clock", lambda: clock)
    L.cmd_propose_many(None, keep=False, focuses=["UX after the close"], after_close=True)
    run = seen["runs"][0]
    assert run["market_state"] == "shut" == L.load_round("r001")["market_state"]
    assert run["market"].startswith("shut until ") and "prices are the last close" in run["market"]
    assert seen["paper"][0] == ("rollcall-dev-epd-r001", "WALK") and seen["armed"] == []
    assert "after the close: they place no orders" in capsys.readouterr().out

    clock["is_open"] = True
    with pytest.raises(SystemExit):
        L.cmd_propose_many(None, keep=False, after_close=True)
    assert "the market is open until" in capsys.readouterr().out, "with the market open, walk an ordinary round"
    with pytest.raises(SystemExit):
        L.cmd_propose_many(None, keep=False, when_open=True, after_close=True)
    assert len(seen["runs"]) == 1 and L.round_ids() == ["r001"]


def test_a_round_needs_the_market_open_with_time_for_three_walks(L, monkeypatch):
    clock = {"next_open": "2026-09-25T09:30:00-04:00", "next_close": "2026-09-24T16:00:00-04:00"}
    monkeypatch.setattr(L, "market_clock", lambda: clock)
    tomorrow = L.when(clock["next_open"]) + dt.timedelta(minutes=L.OPEN_DELAY_MIN)

    clock.update(timestamp="2026-09-24T10:00:00-04:00", is_open=True)
    ok, why, at = L._real_market_window()
    assert ok and why.startswith("the market is open; it closes") and at == L.when(clock["timestamp"])

    clock.update(timestamp="2026-09-24T15:30:00-04:00")
    ok, why, at = L._real_market_window()
    assert not ok and "30 min from now" in why and at == tomorrow, "half an hour is too little for three walks in turn"

    clock.update(timestamp="2026-09-24T20:00:00-04:00", is_open=False, next_close="2026-09-25T16:00:00-04:00")
    ok, why, at = L._real_market_window()
    assert not ok and why.startswith("the market is shut; it opens") and at == tomorrow


def test_the_account_state_says_what_it_holds_the_way_a_person_would(L, monkeypatch):
    answers = {
        "/v2/account": {"cash": "98543.6", "equity": "99854.6", "buying_power": "397845.2",
                        "options_buying_power": "99199.1", "options_trading_level": 3},
        "/v2/positions": [
            {"symbol": "F", "qty": "100", "side": "long", "asset_class": "us_equity",
             "avg_entry_price": "12.1", "current_price": "12.34"},
            {"symbol": "F261023C00012500", "qty": "-1", "side": "short", "asset_class": "us_option",
             "avg_entry_price": "0.31", "current_price": "0.28"}],
        "/v2/orders?status=open&nested=true&limit=50": [
            {"symbol": "PLUG", "side": "buy", "qty": "10", "limit_price": "2.5", "status": "new", "legs": None}],
    }
    monkeypatch.setattr(L, "alpaca_paper", lambda path, account: answers[path])
    held = L.paper_account_state().splitlines()
    assert held[0] == ("Cash $98,543.60; equity $99,854.60; buying power $397,845.20; "
                       "options buying power $99,199.10; options level 3.")
    assert "- F: 100 shares long, average $12.10, now $12.34" in held
    assert "- F Oct 23 2026 $12.50 call: 1 contract short, average $0.31, now $0.28" in held
    assert "- buy 10 PLUG, limit $2.50 (new)" in held
    answers.update({"/v2/positions": [], "/v2/orders?status=open&nested=true&limit=50": []})
    assert L.paper_account_state().splitlines()[1:] == ["Positions: none.", "Open orders: none."]


def test_the_paper_keys_come_from_the_file_the_stacks_read_and_a_refusal_says_why(L, monkeypatch, tmp_path, capsys):
    keys = tmp_path / "dev.env"
    monkeypatch.setattr(L, "PAPER_KEYS_FILE", keys)
    with pytest.raises(SystemExit):
        L.paper_keys()
    # The unsuffixed pair is the account every dev stack's seed signs in to: EPD never uses it.
    keys.write_text("# the paper login\nROLLCALL_DEV_ALPACA_API_KEY='id-shared'\n"
                    "ROLLCALL_DEV_ALPACA_SECRET_KEY = \"shared-one\"\n")  # pragma: allowlist secret
    with pytest.raises(SystemExit):
        L.paper_keys()
    assert "ROLLCALL_DEV_ALPACA_API_KEY_WALK and ROLLCALL_DEV_ALPACA_SECRET_KEY_WALK" in capsys.readouterr().out
    keys.write_text(keys.read_text()
                    + "ROLLCALL_DEV_ALPACA_API_KEY_WALK='id-walk'\nROLLCALL_DEV_ALPACA_SECRET_KEY_WALK=not-a-real-one\n"
                    + "ROLLCALL_DEV_ALPACA_API_KEY_QA=id-qa\nROLLCALL_DEV_ALPACA_SECRET_KEY_QA='qa-one'\n")  # pragma: allowlist secret
    assert L.paper_keys() == {"APCA-API-KEY-ID": "id-walk", "APCA-API-SECRET-KEY": "not-a-real-one"}
    assert L.paper_keys("QA") == {"APCA-API-KEY-ID": "id-qa", "APCA-API-SECRET-KEY": "qa-one"}

    def refused(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"message": "unauthorized."}'))

    monkeypatch.setattr(L.urllib.request, "urlopen", refused)
    with pytest.raises(SystemExit):
        L.market_clock()
    out = capsys.readouterr().out
    assert "HTTP 401" in out and "Resetting the paper account makes new ones" in out
    assert "not-a-real-one" not in out, "a key is never printed"


# ------------------------------------------------------------ QA on paper --
# The owner, 2026-09-23: "we have the paper trading account, lets just [use] it for QA instead of
# stale-seed". A bet's QA and measure sign in to EPD's "QA" paper account; walks use "Walk".


def test_a_bet_checked_on_paper_starts_only_when_its_checks_land_in_the_session(L, monkeypatch):
    monkeypatch.setattr(L, "BET_LEAD_MIN", 50)
    monkeypatch.setattr(L, "BET_NEED_MIN", 170)
    monkeypatch.setattr(L, "PLAN_MIN", 120)
    clock = {"next_open": "2026-09-25T09:30:00-04:00", "next_close": "2026-09-24T16:00:00-04:00"}
    monkeypatch.setattr(L, "market_clock", lambda: clock)
    earliest = L.when(clock["next_open"]) - dt.timedelta(minutes=50)

    # A run resumed at `build` or later does not plan: its checks are BET_LEAD_MIN / BET_NEED_MIN away.
    clock.update(timestamp="2026-09-24T10:00:00-04:00", is_open=True)
    ok, why, at = L._real_bet_window(plan=False)
    assert ok and why.startswith("the market is open") and at == L.when(clock["timestamp"])

    clock.update(timestamp="2026-09-24T14:00:00-04:00")
    ok, why, at = L._real_bet_window(plan=False)
    assert not ok and "120 min from now" in why and at == earliest, "its last QA and measure would meet the close"

    clock.update(timestamp="2026-09-24T20:00:00-04:00", is_open=False, next_close="2026-09-25T16:00:00-04:00")
    ok, why, at = L._real_bet_window(plan=False)
    assert not ok and why.startswith("the market is shut; it opens") and at == earliest

    clock.update(timestamp="2026-09-25T08:45:00-04:00")
    ok, why, at = L._real_bet_window(plan=False)
    assert ok and "within 50 min" in why, "its first QA comes after the open"


def test_a_run_that_plans_first_may_start_earlier_and_must_start_earlier(L, monkeypatch):
    # epd_loop v8: the plan stage runs before the build and needs no market, so a new run (or a
    # resume at `tasks`) reaches its first QA PLAN_MIN later: it may start that much before the open,
    # and it needs that much more of the session left.
    monkeypatch.setattr(L, "BET_LEAD_MIN", 50)
    monkeypatch.setattr(L, "BET_NEED_MIN", 170)
    monkeypatch.setattr(L, "PLAN_MIN", 120)
    clock = {"next_open": "2026-09-25T09:30:00-04:00", "next_close": "2026-09-24T16:00:00-04:00"}
    monkeypatch.setattr(L, "market_clock", lambda: clock)

    clock.update(timestamp="2026-09-24T12:00:00-04:00", is_open=True)  # 240 min to the close
    assert L._real_bet_window(plan=False)[0], "a build alone fits"
    ok, why, at = L._real_bet_window()
    assert not ok and "290 min" in why and "EPD_PLAN_MIN=120" in why, "a plan and a build don't"
    assert at == L.when(clock["next_open"]) - dt.timedelta(minutes=170)

    clock.update(timestamp="2026-09-25T07:30:00-04:00", is_open=False, next_close="2026-09-25T16:00:00-04:00")
    ok, why, at = L._real_bet_window()
    assert ok and "within 170 min" in why, "it plans while the market is shut"
    ok, _, at = L._real_bet_window(plan=False)
    assert not ok and at == L.when(clock["next_open"]) - dt.timedelta(minutes=50)


def test_the_plan_stage_gets_a_snapshot_and_the_build_gets_its_plan(L, monkeypatch):
    monkeypatch.setattr(L, "ensure_qa_password", lambda: "pw")
    propose(L, bets=("b001",), empty=())
    (L.BETS_DIR / "b001" / "decision.md").write_text("approved: yes\n")
    (L.LOOP_DIR / "reach.md").write_text("# What the checkers can reach\n")
    new = L.loop_inputs("b001")
    snap = L.cpath(L.PLANS_DIR / "epd-b001")
    assert (new["repo_path"], new["kb_dir"]) == (snap, snap + "/.temper"), "code and knowledge: one commit"
    assert new["plan_dir"] == L.cpath(L.BETS_DIR / "b001" / "plan") and new["build_plan"] is False
    assert (new["approval"], new["reach"]) == ("approved: yes\n", "# What the checkers can reach\n")
    assert ".epd/plan.md in your worktree is the plan" in new["task_description"]

    # A bet the old stage (epd_tasks) planned, resumed at build: its build writes its own plan.
    old = L.loop_inputs("b001", planning=False)
    assert "plan_dir" not in old and old["build_plan"] is True
    assert ".epd/plan.md" not in old["task_description"]

    # One the plan stage planned, resumed at build: the build works to that plan.
    (L.BETS_DIR / "b001" / "plan").mkdir()
    (L.BETS_DIR / "b001" / "plan" / "plan.md").write_text("# Plan\n")
    again = L.loop_inputs("b001", planning=False)
    assert again["plan_dir"] == new["plan_dir"] and again["build_plan"] is False


def test_a_paper_bet_waits_for_the_session_and_a_seed_bet_or_any_time_does_not(L, monkeypatch, capsys):
    shut_until = dt.datetime(2026, 9, 24, 12, 40, tzinfo=dt.UTC)
    monkeypatch.setattr(L, "bet_window", lambda plan=True: (False, "the market is shut; it opens Thu Sep 24 06:30 PDT",
                                                            shut_until))
    with pytest.raises(SystemExit):
        L.require_bet_window("b001")
    out = capsys.readouterr().out
    assert "b001 is checked on the QA paper account, and the market is shut" in out and "EPD_ANY_TIME=1" in out
    (L.BETS_DIR / "b002").mkdir()
    L.save_state({"bet_id": "b002", "status": "approved", "stages": {}, "qa": "seed"})
    L.require_bet_window("b002")  # a bet about the seed is checked on the seed's book, at any hour
    monkeypatch.setattr(L, "ANY_TIME", True)
    L.require_bet_window("b001")


def test_a_bet_is_checked_on_the_qa_paper_account_unless_it_is_about_the_seed(L, monkeypatch):
    monkeypatch.setattr(L, "ensure_qa_password", lambda: "pw")
    propose(L, bets=("b001", "b002"), empty=())
    paper = L.loop_inputs("b001")
    assert (paper["email"], paper["paper_account"], paper["measure_email"]) == (L.PAPER_EMAIL, "QA", L.PAPER_EMAIL)
    assert (paper["login_note"], paper["measure_note"]) == (L.PAPER_QA_NOTE, L.PAPER_MEASURE_NOTE)
    assert "never cancel, replace or close one you did not place" in paper["login_note"], "other checks share it"
    st = L.load_state("b002")
    st["qa"] = "seed"
    L.save_state(st)
    seed = L.loop_inputs("b002")
    assert (seed["email"], seed["paper_account"], seed["measure_email"]) == (L.QA_EMAIL, "", L.QA_EMAIL)
    assert seed["login_note"] == seed["measure_note"] == ""
    monkeypatch.setattr(L, "QA_ON_PAPER", False)
    assert L.loop_inputs("b001")["email"] == L.QA_EMAIL, "EPD_QA_ON_PAPER=0 puts every bet back on the seed"


def test_a_stack_login_goes_on_an_epd_paper_account_from_inside_the_stack(L, monkeypatch, capsys):
    ran, waited = [], []
    answer = {"code": 0}

    def sh(cmd, cwd=None, check=True):
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, answer["code"], "no ROLLCALL_DEV_ALPACA_*_WALK keys\n", "")

    monkeypatch.setattr(L, "sh", sh)
    monkeypatch.setattr(L, "wait_for_url", lambda url, timeout=240.0: waited.append(url))
    L.paper_login_on("rollcall-dev-epd-r009", "https://epd-r009.example", "WALK")
    rekey, restart = ran
    assert rekey[:6] == ["standee", "exec", "rollcall-dev-epd-r009", "rollcall", "sh", "-c"] and len(rekey) == 7
    script = rekey[6]
    assert "printenv ROLLCALL_DEV_ALPACA_API_KEY_WALK" in script and "printenv ROLLCALL_DEV_ALPACA_SECRET_KEY_WALK" in script
    assert f"rollcall tenant set-secret {L.PAPER_EMAIL} alpaca ALPACA_API_KEY \"$k\"" in script, \
        "the keys are read inside the stack: none passes through the driver"
    assert restart == ["standee", "restart", "rollcall-dev-epd-r009", "rollcall"], \
        "RollCall keeps a login's broker for the life of its process"
    assert waited == ["https://epd-r009.example"]
    answer["code"] = 3
    ran.clear()
    with pytest.raises(SystemExit):
        L.paper_login_on("rollcall-dev-epd-r009", "https://epd-r009.example", "WALK")
    assert len(ran) == 1, "no restart when the keys could not be set"
    assert "could not put alpaca@rollcall.test on rollcall-dev-epd-r009 on the WALK paper account (exit 3)" \
        in capsys.readouterr().out


def test_when_open_arms_one_timer_per_open_that_sees_the_same_tree(L, monkeypatch, capsys):
    ran = []

    def systemd_run(cmd, capture_output, text):
        ran.append(cmd)
        if len(ran) == 1:
            return subprocess.CompletedProcess(cmd, 0, "Running timer as unit: epd-propose.timer", "")
        return subprocess.CompletedProcess(cmd, 1, "", "Failed to start transient timer unit: Unit already loaded")

    monkeypatch.setattr(L.subprocess, "run", systemd_run)
    monkeypatch.setenv("TEMPER_API", "http://localhost:8420")
    monkeypatch.setenv("TEMPER_DATABASE_URL", "postgresql://db.invalid/temper")
    at = dt.datetime(2026, 9, 24, 13, 45, tzinfo=dt.UTC)
    L.arm_proposal(at, "the market is shut; it opens Thu Sep 24 06:30 PDT", "Settings", keep=False)
    cmd = ran[0]
    assert cmd[:3] == ["systemd-run", "--user", f"--unit=epd-propose-{at.astimezone():%Y%m%d-%H%M}"]
    assert "--on-calendar=2026-09-24 13:45:00 UTC" in cmd
    assert cmd[-5:] == [str(DRIVER), "propose", "--when-open", "--focus", "Settings"]
    assert f"--setenv=EPD_WORKSPACES={os.environ['EPD_WORKSPACES']}" in cmd, "the timer's run sees the same tree"
    assert "--setenv=TEMPER_API=http://localhost:8420" in cmd
    assert not [a for a in cmd if a.startswith("--setenv=TEMPER_DATABASE_URL")], "only what the driver reads"
    assert "the round is armed for" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        L.arm_proposal(at, "the market is shut", "", keep=False)
    assert "Unit already loaded" in capsys.readouterr().out, "a second round for the same open is refused"
    ran.clear()
    L.arm_proposal(at, "shut", "Settings", keep=False, lens="a newcomer")
    assert ran[0][-7:] == [str(DRIVER), "propose", "--when-open", "--focus", "Settings", "--lens", "a newcomer"]


def test_a_second_proposal_waits_for_the_first_unless_asked_for_alongside(L, monkeypatch):
    proposals_run_here(L, monkeypatch)
    L.cmd_propose(keep=False, wait=False)
    with pytest.raises(SystemExit):
        L.cmd_propose(keep=False, wait=False)
    assert L.open_rounds() == ["r001"], "the refused one made nothing"
    L.cmd_propose(keep=False, wait=False, alongside=True)
    assert L.open_rounds() == ["r001", "r002"]


def test_every_finished_proposal_is_collected_and_a_running_one_holds_the_loop(L, monkeypatch, capsys):
    proposals_run_here(L, monkeypatch)
    for _ in range(3):
        L.cmd_propose(keep=False, wait=False, alongside=True)
    for rnd, bet in (("r001", "b001"), ("r003", "b011")):
        (L.REPORTS_DIR / rnd / "report.md").write_text("# Report\n")
        (L.BETS_DIR / bet / "bet.md").write_text(PITCH.format(bet_id=bet, title=f"Title of {bet}", invariant="I."))
    status = {"run-r001": "completed", "run-r002": "running", "run-r003": "completed"}
    monkeypatch.setattr(L, "get_run", lambda rid: {"status": status[rid], "nodes": [], "workflow_output": {}})
    L.cmd_run(keep=False, wait=False, propose=False, retry=False)
    assert L.open_rounds() == ["r002"]
    assert L.waiting_bets() == ["b001", "b011"]
    assert L._calls["standee_down"] == ["rollcall-dev-epd-r001", "rollcall-dev-epd-r003"]
    assert L._calls["start"] == [] and L._calls["propose"] == [], "a proposal still out holds the loop"
    assert "r002: proposal run run-r002 is still running" in capsys.readouterr().out
    status["run-r002"] = "completed"
    (L.REPORTS_DIR / "r002" / "report.md").write_text("# Report\n")
    L.cmd_collect(keep=False)
    assert L.open_rounds() == [] and L.waiting_bets() == ["b001", "b011"], "a round with no pitch adds none"


def test_collect_round_failure_prunes_and_gives_up_on_the_round(L, monkeypatch):
    rdir = L.REPORTS_DIR / "r001"
    rdir.mkdir()
    for b in ("b001", "b002"):
        (L.BETS_DIR / b).mkdir()
    L.save_round({"round_id": "r001", "env": "epd-r001", "slots": ["b001", "b002"], "_run_id": "run-r001"})
    monkeypatch.setattr(L, "get_run", lambda rid: {"status": "failed", "error_message": "1 node(s) failed: walks"})
    monkeypatch.setattr(L, "rate_limited", lambda rid: False)
    with pytest.raises(SystemExit):
        L.collect_round("r001", keep=False)
    assert not (L.BETS_DIR / "b001").exists() and not (L.BETS_DIR / "b002").exists()
    assert L.load_round("r001")["_failed"]["why"] == "1 node(s) failed: walks"
    assert L.open_round() is None, "a failed round is not collected again; `run --propose` starts a new one"
    assert L._calls["standee_down"] == ["epd-r001"]
    assert L.new_round_id() == "r002"


# ------------------------------------------------------- the pitch stage (epd_bet v6) --

STAGE_PITCH = """# Bet {bet_id}: The chart opens on figures

**Found by 1 walk in round r001:** r001 W1

## Problem

The chart waits 5 seconds
on a blank page.

More detail.

## Appetite

6 hours for one engineer. Cut the tooltip first.

## Invariant

The chart shows figures
within 1 s.

## Success

**Threshold:** (1) qa@'s /analysis shows figures in 1 s; (2) the live check sees the same.

**When and where:** QA on the dev stack.
"""


def pitch_round(L, monkeypatch, status="completed", error=None, pitch=STAGE_PITCH, **b001_out):
    """r001 as the pitch stage leaves it: b001 pitched, b002 no bet, b003's stage failed, b004 empty."""
    (L.REPORTS_DIR / "r001").mkdir()
    (L.REPORTS_DIR / "r001" / "report.md").write_text("# Report\n")
    slots = ["b001", "b002", "b003", "b004"]
    for b in slots:
        (L.BETS_DIR / b).mkdir()
    for b in slots[:3]:
        (L.BETS_DIR / b / "problem.md").write_text(f"# Problem of {b}\n\n## Problem\nIt is slow.\n")
    (L.BETS_DIR / "b001" / "bet.md").write_text(pitch.format(bet_id="b001"))

    def write(b, at, **out):
        return {"agent_name": "epd_pitch_write", "start_time": at, "input_data": {"bet_id": b}, "structured_output": out}

    run = {"status": status, "error_message": error, "nodes": [
        {"name": "report", "status": "completed"},
        {"name": "bet", "status": status, "agents": [
            {"agent_name": "epd_problems", "status": "completed"},
            write("b002", "2026-09-26T10:00:00", status="written"),
            write("b002", "2026-09-26T10:20:00", status="no_bet", why_no_bet="the first draw is already 0.2 s"),
            write("b001", "2026-09-26T10:05:00", status="written", **b001_out),
        ]}],
        "workflow_output": {"candidates": [{"bet_id": b, "title": f"Problem of {b}", "found_by": "r001 W1"}
                                           for b in slots[:3]],
                            "report_summary": "slow", "walk_1": "w1"}}
    monkeypatch.setattr(L, "get_run", lambda rid: run)
    L.save_round({"round_id": "r001", "env": "epd-r001", "slots": slots, "_run_id": "run-r001"})


def test_a_round_from_the_pitch_stage_records_its_pitches_no_bets_and_failed_stages(L, monkeypatch, capsys):
    pitch_round(L, monkeypatch)
    assert L.collect_round("r001", keep=False)
    rows = {r["bet_id"]: r for r in L.ledger_rows()}
    assert set(rows) == {"b001"}, "only a pitch goes on the ledger"
    assert rows["b001"]["title"] == "The chart opens on figures"
    assert rows["b001"]["threshold"] == "(1) qa@'s /analysis shows figures in 1 s; (2) the live check sees the same."
    bet = json.loads((L.BETS_DIR / "b001" / "bet.json").read_text())
    assert bet["invariant"] == "The chart shows figures within 1 s." and bet["appetite_hours"] == 6
    assert bet["problem"] == "The chart waits 5 seconds on a blank page." and bet["found_by"] == "r001 W1"
    no_bet = (L.BETS_DIR / "b002" / "no_bet.md").read_text()
    assert no_bet.startswith("# Problem of b002\n") and "the first draw is already 0.2 s" in no_bet, \
        "the writer's last word counts, not its first draft"
    assert (L.BETS_DIR / "b003" / "problem.md").exists() and not (L.BETS_DIR / "b003" / "no_bet.md").exists()
    assert not (L.BETS_DIR / "b004").exists(), "an empty slot is removed"
    rd = L.load_round("r001")
    assert (rd["candidates"], rd["no_bets"], rd["pitch_failed"]) == (["b001"], ["b002"], ["b003"])
    out = capsys.readouterr().out
    assert "no bet:    b002" in out and "FAILED:    b003" in out and "found by: r001 W1" in out
    assert L.no_bets_on_file() == "- b002: Problem of b002 -- no bet: the first draw is already 0.2 s"
    assert L.new_bet_ids(2) == ["b004", "b005"], "a no-bet's and a failed stage's slots stay taken"


@pytest.mark.parametrize("line", [
    "Threshold: (1) qa@'s /analysis shows figures in 1 s; (2) the live check sees the same.",
    "**Threshold:**\n(1) qa@'s /analysis shows figures in 1 s;\n(2) the live check sees the same.",
    "**Threshold**: (1) qa@'s /analysis shows figures in 1 s; (2) the live check sees the same.",
])
def test_the_threshold_is_read_however_the_writer_marked_it(L, line):
    # The writers put it bold or plain, and some on the next line (r018's trial b084: plain).
    pitch = STAGE_PITCH.replace("**Threshold:** (1) qa@'s /analysis shows figures in 1 s; (2) the live check "
                                "sees the same.", line).format(bet_id="b001")
    (L.BETS_DIR / "b001").mkdir()
    (L.BETS_DIR / "b001" / "bet.md").write_text(pitch)
    assert L.pitch_fields(L.BETS_DIR / "b001" / "bet.md")["threshold"] == \
        "(1) qa@'s /analysis shows figures in 1 s; (2) the live check sees the same."


def test_a_pitch_with_no_threshold_line_gets_its_writers_threshold(L, monkeypatch):
    pitch = STAGE_PITCH.replace("**Threshold:** (1) qa@'s /analysis shows figures in 1 s; (2) the live check "
                                "sees the same.\n\n", "")
    pitch_round(L, monkeypatch, pitch=pitch, threshold="(1) figures in 1 s on qa@")
    assert L.collect_round("r001", keep=False)
    assert json.loads((L.BETS_DIR / "b001" / "bet.json").read_text())["threshold"] == "(1) figures in 1 s on qa@"
    assert L.ledger_rows()[0]["threshold"] == "(1) figures in 1 s on qa@"


def test_a_failed_pitch_stage_does_not_lose_the_rest_of_the_round(L, monkeypatch):
    pitch_round(L, monkeypatch, status="failed", error="1 node(s) failed: pitch_b003")
    assert L.collect_round("r001", keep=False)
    assert [r["bet_id"] for r in L.ledger_rows()] == ["b001"]
    assert L.load_round("r001")["pitch_failed"] == ["b003"] and not L.load_round("r001").get("_failed")


def test_a_proposal_hands_the_pitch_stage_the_code_the_reach_sheet_and_the_no_bets(L, monkeypatch):
    (L.BETS_DIR / "b001").mkdir()
    (L.BETS_DIR / "b001" / "no_bet.md").write_text("# Old problem\n\nRound r000.\n\n## Why no bet\n\nnot real\n")
    seen = proposals_run_here(L, monkeypatch)
    L.cmd_propose(keep=False, wait=False)
    run = seen["runs"][0]
    assert L._calls["code_snapshot"] == ["f52e741"]
    assert run["code_dir"] == L.cpath(L.CODE_DIR / "f52e741")
    assert run["reach"] == "# What the checkers can reach\n"
    assert run["qa_config_path"] == "/app/configs/epd/agents/task_verify.yaml"
    assert run["measure_config_path"] == "/app/configs/epd/agents/epd_measure.yaml"
    assert run["no_bets"] == "- b001: Old problem -- no bet: not real"
    assert run["slots"].split() == [f"b{i:03d}" for i in range(2, 2 + L.SLOTS)]


def test_a_proposal_without_the_reach_sheet_starts_nothing(L, monkeypatch):
    seen = proposals_run_here(L, monkeypatch)
    (L.LOOP_DIR / "reach.md").unlink()
    with pytest.raises(SystemExit):
        L.cmd_propose(keep=False, wait=False)
    assert seen["up"] == [] and L.round_ids() == [] and not list(L.BETS_DIR.iterdir())


# ----------------------------------------------------------------- screenshots --


def shot(L, name: str, size: int = 8) -> Path:
    L.BROWSER_OUTPUT.mkdir(parents=True, exist_ok=True)
    p = L.BROWSER_OUTPUT / name
    p.write_bytes(b"\x89PNG" + bytes(size) if size else b"")
    return p


def test_collect_screenshots_moves_the_prefixed_files_and_captions_them(L):
    bdir = L.BETS_DIR / "b004"
    bdir.mkdir()
    shot(L, "b004-book-actions.png")
    shot(L, "b004-book-position-aapl.png")
    shot(L, "b005-other-overview.png")          # another bet's: stays
    shot(L, "b004-book-empty.png", size=0)      # a zero-byte file: not a picture
    (L.BROWSER_OUTPUT / "page-2026-09-21T04-14-01Z.yml").write_text("x")
    listed = ('[{"page": "Actions", "file": "b004-book-actions.png", "shows": "no roll offered"},'
              ' {"page": "Position AAPL", "file": "b004-book-position-aapl.png", "shows": "roll working"}]')
    out = L.collect_screenshots(bdir, "b004-book", listed)
    assert [s["file"] for s in out] == ["b004-book-actions.png", "b004-book-position-aapl.png"]
    assert out[0]["page"] == "Actions" and out[0]["shows"] == "no roll offered"
    assert out[1]["page"] == "Position AAPL" and out[1]["shows"] == "roll working"
    assert (bdir / "screenshots" / "b004-book-actions.png").exists()
    assert not (L.BROWSER_OUTPUT / "b004-book-actions.png").exists(), "moved, not copied"
    assert (L.BROWSER_OUTPUT / "b005-other-overview.png").exists()
    assert (L.BROWSER_OUTPUT / "b004-book-empty.png").exists(), "the empty file is left where it was"
    # a second ship sees the same set from the bet directory; a name the agent wrote is only ever a
    # basename looked up there, never a path
    again = L.collect_screenshots(bdir, "b004-book", [{"page": "Actions", "file": "../../b004-book-actions.png"},
                                                       {"page": "Position", "file": "/etc/b004-book-position-aapl.png"}])
    assert [s["file"] for s in again] == ["b004-book-actions.png", "b004-book-position-aapl.png"]
    assert [s["page"] for s in again] == ["Actions", "Position"]


def test_collect_screenshots_keeps_an_earlier_rounds_picture_off_the_pr(L):
    """A build sent back and fixed is judged again, and the last round's list is the set the owner
    sees. A file the last round did not list is an earlier round's (b004: the fix round's overview
    replaced the first round's; four files reached the PR with no caption): kept under earlier/
    for the record, not on the PR."""
    bdir = L.BETS_DIR / "b004"
    bdir.mkdir()
    for name in ("b004-book-actions.png", "b004-book-positions.png", "b004-book-overview.png"):
        shot(L, name)
    listed = [{"page": "Overview", "file": "b004-book-overview.png", "shows": "the fixed line"}]
    out = L.collect_screenshots(bdir, "b004-book", listed)
    assert [(s["file"], s["shows"]) for s in out] == [("b004-book-overview.png", "the fixed line")]
    assert sorted(p.name for p in (bdir / "screenshots" / "earlier").iterdir()) == [
        "b004-book-actions.png", "b004-book-positions.png"]
    assert [p.name for p in (bdir / "screenshots").glob("*.png")] == ["b004-book-overview.png"]


def test_collect_screenshots_with_no_list_counts_every_file(L):
    """An older verify, or a reply that lost its list: the files are still the truth, each
    captioned from its name."""
    bdir = L.BETS_DIR / "b004"
    bdir.mkdir()
    shot(L, "b004-book-overview.png")
    shot(L, "b004-book-position-aapl.png")
    out = L.collect_screenshots(bdir, "b004-book", None)
    assert [(s["page"], s["shows"]) for s in out] == [("overview", ""), ("position aapl", "")]
    assert not (bdir / "screenshots" / "earlier").exists()


def test_collect_screenshots_is_empty_without_files_or_prefix(L):
    bdir = L.BETS_DIR / "b004"
    bdir.mkdir()
    assert L.collect_screenshots(bdir, "", '[{"file": "x.png"}]') == []
    assert L.collect_screenshots(bdir, "b004-book", None) == []
    assert L.collect_screenshots(bdir, "b004-book", "not json") == []
    assert not (bdir / "screenshots").exists()


# ----------------------------------------------------------- threshold walk --


def test_threshold_walk_lists_each_clause_with_its_mark_and_evidence(L):
    """QA's clause-by-clause walk goes on the PR, so the owner reads what was proven and what was
    not before he merges."""
    md = L.threshold_walk_md([
        {"clause": "3 of 3 pages say roll working", "status": "met", "evidence": "saw it on all three"},
        {"clause": "after cancel 3 of 3 offer the roll again", "status": "unverified", "evidence": "no cancel on the sim"},
        {"clause": "Scan now adds 0 AAPL recommendations", "status": "UNMET", "evidence": "it added one"},
    ])
    assert md.startswith("## What QA checked\n")
    assert "- ✓ 3 of 3 pages say roll working  \n  saw it on all three\n" in md, "the mark says it once"
    assert ("- ? after cancel 3 of 3 offer the roll again (nothing in the app reached this)  \n"
            "  no cancel on the sim\n") in md, "an unverified clause must not read as a pass"
    assert "- ✗ Scan now adds 0 AAPL recommendations" in md
    assert md.endswith("Nothing in the app reached 1 of these, so QA could not say either way. "
                       "Those are yours to judge.\n")


def test_threshold_walk_is_nothing_when_nothing_was_walked(L):
    assert L.threshold_walk_md(None) == ""
    assert L.threshold_walk_md([]) == ""
    assert L.threshold_walk_md("not json") == ""
    assert L.threshold_walk_md([{"status": "met"}]) == "", "a row with no clause is nothing"
    md = L.threshold_walk_md('[{"clause": "c", "status": "met"}]')     # the list may arrive as its JSON text
    assert "- ✓ c\n" in md and "yours to judge" not in md


def test_publish_screenshots_creates_the_branch_then_builds_on_it(L, monkeypatch):
    bdir = L.BETS_DIR / "b004"
    (bdir / "screenshots").mkdir(parents=True)
    png = bdir / "screenshots" / "b004-book-actions.png"
    png.write_bytes(b"\x89PNGdata")
    shots = [{"page": "Actions", "shows": "no roll offered", "file": png.name, "path": str(png)}]
    calls: list[tuple] = []
    state = {"ref": None, "trees": 0, "commits": 0}

    def fake_github(method, path, body=None, allow=()):
        calls.append((method, path, body))
        if path.endswith("/git/ref/heads/epd-screenshots"):
            return {"_status": 404, "_error": "Not Found"} if state["ref"] is None else {"object": {"sha": state["ref"]}}
        if path.endswith("/git/blobs"):
            return {"sha": "blob1"}
        if path.endswith("/git/commits/c1"):
            return {"tree": {"sha": "tree1"}}
        if path.endswith("/git/trees"):
            state["trees"] += 1
            return {"sha": f"tree{state['trees']}"}
        if path.endswith("/git/commits"):
            state["commits"] += 1
            return {"sha": f"c{state['commits']}"}
        if path.endswith("/git/refs"):
            state["ref"] = body["sha"]
            return {}
        if "/git/refs/heads/" in path:
            state["ref"] = body["sha"]
            return {}
        raise AssertionError(path)

    monkeypatch.setattr(L, "github", fake_github)
    md = L.publish_screenshots("b004", shots)
    first = [(m, p.rsplit("/", 1)[-1]) for m, p, _ in calls]
    assert first == [("GET", "epd-screenshots"), ("POST", "blobs"), ("POST", "trees"), ("POST", "commits"), ("POST", "refs")]
    blob = calls[1][2]
    assert blob["encoding"] == "base64" and blob["content"] == "iVBOR2RhdGE="
    tree = calls[2][2]
    assert "base_tree" not in tree and tree["tree"][0]["path"] == "b004/b004-book-actions.png"
    assert calls[3][2]["parents"] == [] and calls[4][2]["ref"] == "refs/heads/epd-screenshots"
    assert "## Screenshots" in md
    assert "![Actions](https://github.com/shine2lay/rollcall/blob/c1/b004/b004-book-actions.png?raw=true)" in md
    assert "**Actions — no roll offered**" in md

    calls.clear()
    L.publish_screenshots("b005", shots)
    second = [(m, p.rsplit("/", 1)[-1]) for m, p, _ in calls]
    assert second == [("GET", "epd-screenshots"), ("POST", "blobs"), ("GET", "c1"), ("POST", "trees"), ("POST", "commits"), ("PATCH", "epd-screenshots")]
    assert calls[3][2]["base_tree"] == "tree1" and calls[4][2]["parents"] == ["c1"]
    assert calls[5][2] == {"sha": "c2", "force": False}


def test_publish_screenshots_without_any_is_silent(L, monkeypatch):
    monkeypatch.setattr(L, "github", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no call")))
    assert L.publish_screenshots("b004", []) == ""


# Criteria that need the market shut (queue task 5, the owner's rule): a criterion marked "(after the
# close)" waits while the market is open, and the driver measures the bet again after the close.

OPEN_CLOCK = {"is_open": True, "timestamp": "2026-09-28T10:00:00-04:00",
              "next_open": "2026-09-29T09:30:00-04:00", "next_close": "2026-09-28T16:00:00-04:00"}
SHUT_CLOCK = {"is_open": False, "timestamp": "2026-09-28T17:00:00-04:00",
              "next_open": "2026-09-29T09:30:00-04:00", "next_close": "2026-09-29T16:00:00-04:00"}
WAITING = ["5. the header reads 'The market is shut' (after the close)"]


def _shipped_by_the_loop(L, monkeypatch, bet_id="b001") -> list:
    """A bet the composed loop shipped and measured in market hours, as collect leaves it, with the
    measure's outside world stubbed. Returns the list the after-close measure is armed into."""
    propose(L, bets=(bet_id,), empty=())
    st = L.load_state(bet_id)
    st["status"] = "iterate"
    st["stages"]["loop"] = {"shipped": "shipped", "env_name": f"rollcall-dev-epd-{bet_id}"}
    L.save_state(st)
    (L.BETS_DIR / bet_id / "outcome.md").write_text("# Outcome: market hours\n")
    monkeypatch.setattr(L, "wait_for_url", lambda *a, **k: None)
    monkeypatch.setattr(L, "preflight_login", lambda *a, **k: None)
    monkeypatch.setattr(L, "ensure_qa_password", lambda: "pw")
    monkeypatch.setattr(L, "standee_down", lambda env: None)
    armed: list = []
    monkeypatch.setattr(L, "arm_after_close", lambda at: armed.append(at))
    return armed


def test_a_measure_that_leaves_criteria_for_the_close_flags_the_bet_and_arms_the_next(L, monkeypatch):
    armed = _shipped_by_the_loop(L, monkeypatch)
    st = L.load_state("b001")
    st["stages"]["ship"] = {"prod_url": "https://prod.example.com", "prod_qa": True}
    L.save_state(st)
    seen: dict = {}

    def fake_run_workflow(name, inputs, **kw):
        seen["inputs"] = inputs
        (L.BETS_DIR / "b001" / "outcome.md").write_text("# outcome\n")
        return {"verdict": "iterate", "summary": "4 of 5 met; 1 waits for the close", "threshold_met": False,
                "waits_for_close": WAITING}

    monkeypatch.setattr(L, "run_workflow", fake_run_workflow)
    monkeypatch.setattr(L, "market_clock", lambda: OPEN_CLOCK)
    out = L.stage_measure(L.load_state("b001"), keep=False, market=L.market_now())

    assert seen["inputs"]["market"] == "open", "the measure is told the market is open"
    assert out["waits_for_close"] == WAITING
    st = L.load_state("b001")
    assert st["after_close"]["due"] is True and st["after_close"]["criteria"] == WAITING
    assert armed == [dt.datetime(2026, 9, 28, 20, 5, tzinfo=dt.UTC)], "five minutes after the close"
    row = {r["bet_id"]: r for r in L.ledger_rows()}["b001"]
    assert "[1 wait for the close]" in row["outcome"]


def test_collect_flags_a_bet_whose_criteria_wait_for_the_close(L, monkeypatch):
    propose(L)
    L.approve("b001", None)
    L.pick_bet()
    armed: list = []
    monkeypatch.setattr(L, "arm_after_close", lambda at: armed.append(at))
    monkeypatch.setattr(L, "after_close_time", lambda: dt.datetime(2026, 9, 28, 20, 5, tzinfo=dt.UTC))
    L.finish_loop(L.load_state("b001"), {
        "verdict": "iterate", "vacuous_criteria": 0, "threshold_met": False, "shipped": "shipped",
        "merge_sha": "abc", "outcome_summary": "4 of 5; 1 waits for the close", "waits_for_close": WAITING,
    }, keep=False)
    assert L.bets_waiting_for_close() == ["b001"]
    assert armed == [dt.datetime(2026, 9, 28, 20, 5, tzinfo=dt.UTC)]
    assert "[1 wait for the close]" in {r["bet_id"]: r for r in L.ledger_rows()}["b001"]["outcome"]


def test_a_measure_with_nothing_waiting_flags_nothing(L, monkeypatch):
    propose(L)
    L.approve("b001", None)
    L.pick_bet()
    monkeypatch.setattr(L, "arm_after_close", lambda at: (_ for _ in ()).throw(AssertionError("armed")))
    L.finish_loop(L.load_state("b001"), {"verdict": "kept", "vacuous_criteria": 0, "threshold_met": True,
                                          "shipped": "shipped", "merge_sha": "abc", "outcome_summary": "s",
                                          "waits_for_close": []}, keep=False)
    assert L.bets_waiting_for_close() == []
    assert "wait for the close" not in L.ledger_rows()[0]["outcome"]


def test_after_close_measures_again_once_the_market_is_shut(L, monkeypatch):
    armed = _shipped_by_the_loop(L, monkeypatch)
    st = L.load_state("b001")
    st["after_close"] = {"due": True, "criteria": WAITING, "since": "2026-09-28T17:30:00+00:00"}
    L.save_state(st)
    measured = []

    def fake_stage_measure(st, keep, market="", open_outcome="", waited=None):
        measured.append((st["bet_id"], market, st["stages"]["ship"].get("prod_url")))
        return {"verdict": "kept", "waits_for_close": []}

    monkeypatch.setattr(L, "stage_measure", fake_stage_measure)
    monkeypatch.setattr(L, "market_clock", lambda: OPEN_CLOCK)
    monkeypatch.setattr(L, "after_close_window",
                        lambda: (False, "the market is open until Mon Sep 28 13:00 PDT: run an ordinary round"))
    L.cmd_after_close(keep=False)
    assert measured == [] and len(armed) == 1, "not while the market is open: armed again for the close"
    assert L.bets_waiting_for_close() == ["b001"]

    monkeypatch.setattr(L, "after_close_window", lambda: (True, "shut until Tue Sep 29 06:30 PDT"))
    L.cmd_after_close(keep=False)
    assert measured == [("b001", "shut", L.PROD_URL)], "the composed loop measured on prod; so does this"
    assert (L.BETS_DIR / "b001" / "outcome-open.md").read_text() == "# Outcome: market hours\n", (
        "the market-hours measure is kept beside the new one")
    st = L.load_state("b001")
    assert st["after_close"]["due"] is False and st["after_close"]["measured"]
    L.cmd_after_close(keep=False)
    assert len(measured) == 1, "measured once"


def test_arm_after_close_arms_one_timer_per_minute(L, monkeypatch, capsys):
    ran = []

    def systemd_run(cmd, capture_output, text):
        ran.append(cmd)
        if len(ran) == 1:
            return subprocess.CompletedProcess(cmd, 0, "Running timer as unit: epd-after-close.timer", "")
        return subprocess.CompletedProcess(cmd, 1, "", "Failed to start transient timer unit: Unit "
                                           "epd-after-close.timer was already loaded or has a fragment file.")

    monkeypatch.setattr(L.subprocess, "run", systemd_run)
    at = dt.datetime(2026, 9, 28, 20, 5, tzinfo=dt.UTC)
    L.arm_after_close(at)
    assert ran[0][:3] == ["systemd-run", "--user", f"--unit=epd-after-close-{at.astimezone():%Y%m%d-%H%M}"]
    assert "--on-calendar=2026-09-28 20:05:00 UTC" in ran[0]
    assert ran[0][-2:] == [str(DRIVER), "after-close"]
    L.arm_after_close(at)  # a second bet flagged the same day: the measure is armed already
    assert capsys.readouterr().out.count("the after-close measure is armed for") == 2


def test_after_close_time_is_just_after_the_close(L, monkeypatch):
    monkeypatch.setattr(L, "market_clock", lambda: OPEN_CLOCK)
    assert L.after_close_time() == dt.datetime(2026, 9, 28, 20, 5, tzinfo=dt.UTC)
    monkeypatch.setattr(L, "market_clock", lambda: SHUT_CLOCK)
    soon = L.after_close_time() - dt.datetime.now(dt.UTC)
    assert dt.timedelta(minutes=1) < soon <= dt.timedelta(minutes=2), "shut already: in two minutes"
    monkeypatch.setattr(L, "market_clock", lambda: L.die("Alpaca paper /v2/clock: HTTP 401"))
    at = L.after_close_time()
    assert (at.hour, at.minute) == (13, 5) and at > dt.datetime.now().astimezone(), "no clock: 13:05 here"


def test_market_now_says_open_or_shut_and_nothing_without_a_clock(L, monkeypatch):
    monkeypatch.setattr(L, "market_clock", lambda: OPEN_CLOCK)
    assert L.market_now() == "open"
    monkeypatch.setattr(L, "market_clock", lambda: SHUT_CLOCK)
    assert L.market_now() == "shut"
    monkeypatch.setattr(L, "market_clock", lambda: L.die("Alpaca paper /v2/clock: HTTP 401"))
    assert L.market_now() == "", "the measure then reads the app's session line"


def test_threshold_walk_marks_a_clause_that_waits_for_the_close(L):
    md = L.threshold_walk_md([{"clause": "the header reads 'The market is shut' (after the close)",
                               "status": "waits_for_close", "evidence": "the session line said the market is open"}])
    assert ("- ⏳ the header reads 'The market is shut' (after the close) (needs the market shut: measured on "
            "the live build after the close)  \n  the session line said the market is open\n") in md
    assert "Nothing in the app reached" not in md, "waiting for the close is not unverified"
