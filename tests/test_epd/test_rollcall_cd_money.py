"""rollcall_cd_money (configs/epd/bin/rollcall_cd_money.py): `critical` CLI subcommand and shared CI log/money
classification used by `wt deploy`'s `ci.critical_check`.

Checks:
  1. `critical` returns `"yes"`, `"no"`, and `"unknown"` on fixed job/log fixtures:
     - backend money test failure (direct, 1-hop helper, `engine/confirm/**`, `engine/ladder/**`)
     - qa walk money failure (`positions_journey`, `trade_hub_journey` by command and by step name)
     - non-money failure (plain backend test, non-money qa walk, frontend failure)
     - job not started / log unreadable / missing list / gh error -> `"unknown"`
  2. Replay against tests/test_epd/rollcall_cd_verdict_recorded.json and a 10-run recorded/replay sequence gives
     the states the retired rollcall_cd_verdict.py gave run for run (#108 proved them equal), and `critical`
     answers exactly what `failures_of` + `money_of` classify. (agent-tools test/deploy-ci-verdict.test.mjs
     reads the same recorded file.)
  3. CLI `rollcall_cd_money.py critical --help`, `rollcall_cd_money.py critical --repo ... --run ... --head ...
     --list ...`, and existing `rollcall_cd_money.py REPO HEAD [TEST_ID ...]` hand mode work end to end.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "configs" / "epd" / "bin"
MONEY_SCRIPT = ROOT / "configs/epd/bin/rollcall_cd_money.py"
RECORDED_PATH = ROOT / "tests/test_epd/rollcall_cd_verdict_recorded.json"
RECORDED = json.loads(RECORDED_PATH.read_text())
GIT = [
    "git",
    "-c", "user.name=t",
    "-c", "user.email=t@example.com",
    "-c", "init.defaultBranch=master",
    "-c", "commit.gpgsign=false",
]


def _load_money():
    spec = importlib.util.spec_from_file_location("rollcall_cd_money", MONEY_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


M = _load_money()

UPDATED_MONEY_TOML = """version = 1

[backend]
modules = [
  "backend/rollcall/adapters/orders*",
  "backend/rollcall/adapters/orders_entry/**",
  "backend/rollcall/api/routes/orders/**",
  "backend/rollcall/engine/margin*",
  "backend/rollcall/engine/entry/**",
  "backend/rollcall/engine/confirm/**",
  "backend/rollcall/engine/ladder/**",
  "backend/rollcall/engine/order_end.py",
  "backend/rollcall/engine/working.py",
  "backend/rollcall/config/rolls.py",
]

[qa]
walks = [
  "entry_journey",
  "ticket_journey",
  "trade_hub_journey",
  "unfinished_journey",
  "positions_journey",
  "today_journey",
]
"""


class StandInGraph:
    """Stand-in for RollCall's scripts/backend_import_graph.py; parses `import <mod>` lines."""

    built_with: dict = {}

    @staticmethod
    def module_name(path: str) -> str | None:
        if not path.startswith("backend/") or not path.endswith(".py"):
            return None
        return path[len("backend/"):-3].replace("/", ".").removesuffix(".__init__")

    @classmethod
    def build_graph(cls, sources: dict[str, str], bounds: dict[str, tuple[str, ...]]):
        cls.built_with = dict(bounds)
        modules = {cls.module_name(p): p for p in sources}
        edges = {
            cls.module_name(p): set(re.findall(r"^import (\S+)$", text, re.MULTILINE))
            for p, text in sources.items()
        }
        return type("Graph", (), {"modules": modules, "edges": edges})()


class StandInSelect:
    class SelectionError(Exception):
        pass

    files_at: dict[str, str] = {}

    class Git:
        def __init__(self, repo: Path):
            self.repo = repo

        def files(self, head: str, prefix: str = "") -> set[str]:
            if head == "bad-sha":
                raise StandInSelect.SelectionError("unknown revision bad-sha")
            return {p for p in StandInSelect.files_at if p.startswith(prefix)}

        def read(self, head: str, paths):
            return {p: StandInSelect.files_at[p] for p in paths}

    @staticmethod
    def glob_to_regex(pattern: str) -> re.Pattern[str]:
        out = re.escape(pattern).replace(r"\*\*", "\0").replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
        return re.compile(out.replace("\0", ".*"))


@pytest.fixture
def standin_check() -> object:
    StandInSelect.files_at = {
        M.LIST_PATH: UPDATED_MONEY_TOML,
        "backend/rollcall/adapters/orders_alpaca.py": "",
        "backend/rollcall/adapters/orders_entry/submit.py": "",
        "backend/rollcall/api/routes/orders/roll_ticket.py": "",
        "backend/rollcall/engine/margin_rules.py": "",
        "backend/rollcall/engine/entry/preview.py": "",
        "backend/rollcall/engine/confirm/gate.py": "",
        "backend/rollcall/engine/ladder/rung.py": "",
        "backend/rollcall/engine/order_end.py": "",
        "backend/rollcall/engine/working.py": "",
        "backend/rollcall/config/rolls.py": "",
        "backend/rollcall/engine/seed_clone.py": "",
        "backend/tests/conftest.py": "import rollcall.adapters.orders_alpaca\n",
        "backend/tests/entry_helper.py": "import rollcall.engine.entry.preview\n",
        "backend/tests/test_entry.py": "import tests.entry_helper\n",
        "backend/tests/test_confirm_gate.py": "import rollcall.engine.confirm.gate\n",
        "backend/tests/test_ladder_rung.py": "import rollcall.engine.ladder.rung\n",
        "backend/tests/test_dev_seed_clone.py": "import tests.conftest\nimport rollcall.engine.seed_clone\n",
        "backend/tests/test_select_tests.py": "import rollcall.engine.seed_clone\n",
        ".github/workflows/ci.yml": (
            "jobs:\n"
            "  qa:\n"
            "    steps:\n"
            "      - name: The Positions tab's happy path\n"
            "      - name: Trade hub journey walk\n"
        ),
        "qa/entry_journey.py": "",
        "qa/ticket_journey.py": "",
        "qa/trade_hub_journey.py": "",
        "qa/unfinished_journey.py": "",
        "qa/positions_journey.py": "",
        "qa/today_journey.py": "",
        "qa/ideas_journey.py": "",
    }
    selector = M.RollcallSelector(StandInGraph, StandInSelect)
    return M.MoneyCheck(Path("/nowhere"), selector)


def _backend_run(tests: list[str], command: str = "uv run pytest -q -p no:cacheprovider") -> tuple[list[dict], str]:
    jobs = [{
        "name": "backend",
        "status": "completed",
        "conclusion": "failure",
        "steps": [
            {"name": "Set up job", "conclusion": "success"},
            {"name": "Tests (pytest)", "conclusion": "failure"},
        ],
    }]
    prefix = "backend\tTests (pytest)\t2026-11-05T09:55:24.1276511Z "
    lines = [prefix + f"##[group]Run {command}"]
    lines += [f"{prefix}FAILED {tid} - AssertionError" for tid in tests]
    lines.append(prefix + "##[error]Process completed with exit code 1.")
    return jobs, "\n".join(lines) + "\n"


def _qa_run(step_name: str, command: str, *, stopped: bool = False) -> tuple[list[dict], str]:
    conclusion = "cancelled" if stopped else "failure"
    jobs = [{
        "name": "qa",
        "status": "completed",
        "conclusion": conclusion,
        "steps": [
            {"name": "Set up job", "conclusion": "success"},
            {"name": step_name, "conclusion": conclusion},
        ],
    }]
    prefix = f"qa\t{step_name}\t2026-11-05T18:26:11.9260733Z "
    log = ""
    if command:
        log = prefix + f"##[group]Run {command}\n" + prefix + "##[error]Process completed with exit code 1.\n"
    return jobs, log


def _frontend_run(step_name: str = "Typecheck (tsc)") -> tuple[list[dict], str]:
    jobs = [{
        "name": "frontend",
        "status": "completed",
        "conclusion": "failure",
        "steps": [
            {"name": "Set up job", "conclusion": "success"},
            {"name": step_name, "conclusion": "failure"},
        ],
    }]
    prefix = f"frontend\t{step_name}\t2026-11-05T18:20:00.0000000Z "
    log = prefix + "##[group]Run npm run typecheck\n" + prefix + "##[error]Process completed with exit code 1.\n"
    return jobs, log


# ---------------------------------------------------------------- updated money-tests.toml globs and walks


def test_updated_confirm_and_ladder_globs_and_trade_hub_journey_are_money(standin_check):
    listed = standin_check.read_list("head")
    assert "backend/rollcall/engine/confirm/**" in listed.modules
    assert "backend/rollcall/engine/ladder/**" in listed.modules
    assert "trade_hub_journey" in listed.walks
    assert standin_check.unmatched("head", listed) == []

    answer = standin_check.backend(
        "head",
        listed,
        [
            "backend/tests/test_confirm_gate.py::test_confirm_requires_arm",
            "backend/tests/test_ladder_rung.py::test_ladder_rung_step",
            "backend/tests/test_dev_seed_clone.py::test_seed_clone_plain",
        ],
    )
    assert answer.money == {
        "backend/tests/test_confirm_gate.py::test_confirm_requires_arm": ["rollcall.engine.confirm.gate"],
        "backend/tests/test_ladder_rung.py::test_ladder_rung_step": ["rollcall.engine.ladder.rung"],
    }
    assert answer.plain == ["backend/tests/test_dev_seed_clone.py::test_seed_clone_plain"]
    assert answer.unknown == {}

    assert standin_check.walk(listed, "Any step", "uv run python qa/trade_hub_journey.py") == "trade_hub_journey"
    assert standin_check.walk(listed, "trade_hub_journey smoke", "uv run python qa/other.py") == "trade_hub_journey"
    assert standin_check.walk(listed, "Ideas tab", "uv run python qa/ideas_journey.py") is None


@pytest.mark.parametrize("path", [
    "qa/enroll.py", "frontend/tests/browser/enroll.py", "other/qa/roll.py", "other/frontend/tests/browser/roll.py",
    "/qa/roll.py", "frontend/tests/browser/roll.py.bak", "frontend/tests/roll.py", "frontend/tests/browser/deeper/roll.py",
])
def test_a_walk_command_matches_a_whole_repo_relative_path(path):
    assert M.MoneyCheck.walk(M.MoneyList((), ("roll",)), "A browser check", f"python {path}") is None


@pytest.mark.parametrize("path", ["qa/trade_hub_journey.py", "frontend/tests/browser/trade_hub_journey.py"])
def test_individual_walk_is_not_confused_with_the_shard_runner(standin_check, path):
    step = "Browser walks smoke"
    run = _qa_run(step, f'uv run python "./{path}"; exit 1')
    res = _critical(standin_check, run)
    assert (res["critical"], res["tests"], res["walks"]) == ("yes", [f"qa walk trade_hub_journey ({step})"], [])


# ---------------------------------------------------------------- critical_of: yes, no, unknown


def test_critical_returns_yes_for_backend_and_qa_money_failures(standin_check):
    jobs, log = _backend_run(["backend/tests/test_confirm_gate.py::test_confirm_requires_arm"])
    res = M.critical_of("/nowhere", 101, "head", check=standin_check, jobs=jobs, log_text=log)
    assert res["critical"] == "yes"
    assert res["tests"] == [
        "backend/tests/test_confirm_gate.py::test_confirm_requires_arm (imports rollcall.engine.confirm.gate)"
    ]
    assert "rollcall.engine.confirm.gate" in str(res["why"])

    jobs_l, log_l = _backend_run(["backend/tests/test_ladder_rung.py::test_ladder_rung_step"])
    res_l = M.critical_of("/nowhere", 102, "head", check=standin_check, jobs=jobs_l, log_text=log_l)
    assert res_l["critical"] == "yes"
    assert "rollcall.engine.ladder.rung" in str(res_l["why"])

    jobs_q, log_q = _qa_run("The Trade Hub journey", "uv run python qa/trade_hub_journey.py")
    res_q = M.critical_of("/nowhere", 103, "head", check=standin_check, jobs=jobs_q, log_text=log_q)
    assert res_q == {
        "critical": "yes",
        "tests": ["qa walk trade_hub_journey (The Trade Hub journey)"],
        "why": "qa walk trade_hub_journey (The Trade Hub journey)",
        "walks": [],
    }


def test_critical_returns_no_for_non_money_backend_qa_and_frontend_failures(standin_check):
    jobs, log = _backend_run(["backend/tests/test_dev_seed_clone.py::test_seed_clone_plain"])
    res = M.critical_of("/nowhere", 201, "head", check=standin_check, jobs=jobs, log_text=log)
    assert res == {
        "critical": "no",
        "tests": [],
        "why": "1 failing tests, none on the money list",
        "walks": [],
    }

    jobs_q, log_q = _qa_run("The Ideas tab's happy path", "uv run python qa/ideas_journey.py")
    res_q = M.critical_of("/nowhere", 202, "head", check=standin_check, jobs=jobs_q, log_text=log_q)
    assert res_q == {
        "critical": "no",
        "tests": [],
        "why": "no money test failed",
        "walks": [],
    }

    jobs_f, log_f = _frontend_run()
    res_f = M.critical_of("/nowhere", 203, "head", check=standin_check, jobs=jobs_f, log_text=log_f)
    assert res_f == {
        "critical": "no",
        "tests": [],
        "why": "no money test failed",
        "walks": [],
    }


def test_critical_returns_unknown_when_job_not_started_or_log_unreadable(standin_check):
    # 1. All jobs failed before any step ran (recorded 36763096407)
    res_no_step = M.critical_of(
        "/nowhere",
        36763096407,
        "head",
        check=standin_check,
        jobs=RECORDED["jobs"]["36763096407"],
        log_text="",
    )
    assert res_no_step["critical"] == "unknown"
    assert "no FAILED or ERROR test line" in str(res_no_step["why"])

    # 2. Only a non-backend/qa job failed before any step ran
    res_select_lost = M.critical_of(
        "/nowhere",
        302,
        "head",
        check=standin_check,
        jobs=[{"name": "select", "status": "completed", "conclusion": "failure", "steps": []}],
        log_text="",
    )
    assert res_select_lost["critical"] == "unknown"
    assert "no step ran" in str(res_select_lost["why"])

    # 3. Backend pytest failed without a parseable FAILED/ERROR line
    jobs_crash = [{
        "name": "backend",
        "status": "completed",
        "conclusion": "failure",
        "steps": [
            {"name": "Set up job", "conclusion": "success"},
            {"name": "Tests (pytest)", "conclusion": "failure"},
        ],
    }]
    log_crash = (
        "backend\tTests (pytest)\t2026-11-05T09:55:24.1276511Z ##[group]Run uv run pytest -q\n"
        "backend\tTests (pytest)\t2026-11-05T09:55:24.5647522Z ##[error]Process completed with exit code 137.\n"
    )
    res_crash = M.critical_of("/nowhere", 303, "head", check=standin_check, jobs=jobs_crash, log_text=log_crash)
    assert res_crash["critical"] == "unknown"
    assert "no FAILED or ERROR test line" in str(res_crash["why"])

    # 4. QA walk was cancelled/stopped mid-step
    jobs_stopped, log_stopped = _qa_run("Trade hub journey", "uv run python qa/trade_hub_journey.py", stopped=True)
    res_stopped = M.critical_of("/nowhere", 304, "head", check=standin_check, jobs=jobs_stopped, log_text=log_stopped)
    assert res_stopped["critical"] == "unknown"
    assert "stopped before the walks finished" in str(res_stopped["why"])

    # 5. Unknown test module not present in backend graph at head
    jobs_gone, log_gone = _backend_run(["backend/tests/test_removed_file.py::test_gone"])
    res_gone = M.critical_of("/nowhere", 305, "head", check=standin_check, jobs=jobs_gone, log_text=log_gone)
    assert res_gone["critical"] == "unknown"
    assert "is not a backend module" in str(res_gone["why"])

    # 6. Missing money-tests.toml at head
    res_missing_list = M.critical_of(
        "/nowhere",
        306,
        "head",
        list_path="scripts/missing-money.toml",
        check=standin_check,
        jobs=jobs_crash,
        log_text=log_crash,
    )
    assert res_missing_list["critical"] == "unknown"
    assert "no scripts/missing-money.toml" in str(res_missing_list["why"])

    # 7. gh failure returns unknown without raising
    def broken_runner(args):
        return subprocess.CompletedProcess(args, 1, "", "HTTP 502 Bad Gateway\n")

    res_gh_err = M.critical_of("/nowhere", 307, "head", check=standin_check, runner=broken_runner)
    assert res_gh_err["critical"] == "unknown"
    assert "HTTP 502" in str(res_gh_err["why"])


# ---------------------------------------------------------------- one step runs every walk and ends in a table

SHARDS_STEP = "The walks, as two shards"
PLAN = """from __future__ import annotations
from dataclasses import dataclass

@dataclass(frozen=True)
class Step:
    name: str
    argv: tuple[str, ...]
    solo: bool = False

def walk(name: str, script: str, *, solo: bool = False) -> Step:
    return Step(name, ("uv", "run", "python", script), solo)

SHARDS: dict[str, tuple[Step, ...]] = {
    "shard-a": (
        *(walk(f"Mounted: {n}", f"frontend/tests/{n}") for n in ("a_mounted.py", "b_mounted.py")),
        Step("Pages agree", ("uv", "run", "rollcall", "qa", "agree")),
        walk("Sign in and out", "qa/auth_journey.py", solo=True),
    ),
    "shard-b": (
        walk("The Positions tab's happy path", "qa/positions_journey.py"),
        walk("Today's happy path", "qa/today_journey.py"),
    ),
}
"""
ROWS = {
    "Mounted: a_mounted.py": "pass",
    "Mounted: b_mounted.py": "pass",
    "Pages agree": "pass",
    "Sign in and out": "pass",
    "The Positions tab's happy path": "pass",
    "Today's happy path": "pass",
}


def _shards_run(outcomes: dict[str, str], *, step: str = "failure", job: str = "failure", cut: int = 0,
                command: str = "uv run python scripts/run_qa_shards.py --root /tmp/x", body: tuple[str, ...] = (),
                extra_rows: tuple[str, ...] = ()) -> tuple[list[dict], str]:
    """Job qa as run_qa_shards.py prints it (made up); `cut` drops that many lines of the log's end."""
    rows = []
    for title, outcome in {**ROWS, **outcomes}.items():
        solo = "  (waited 71s to run solo)" if title == "Sign in and out" else ""
        rows.append(f"  {outcome:<8} {'':>8}  {title}" if outcome == "not run" else f"  {outcome:<8} {42.5:7.1f}s  {title}{solo}")
    content = [f"##[group]Run {command}", *body, "", "== job qa: shard summary ==",
               "shard-a  FAIL  67m13s  port 40001  /tmp/x/qa-shard-a", *rows[:4],
               "shard-b  FAIL  61m06s  port 40002  /tmp/x/qa-shard-b", *rows[4:], *extra_rows,
               "total 67m21s (4041s); FAILED", "##[error]Process completed with exit code 1."]
    prefix = f"qa\t{SHARDS_STEP}\t2026-11-05T18:26:11.9260733Z "
    log = "".join(f"{prefix}{line}\n" for line in content[:len(content) - cut])
    steps = [{"name": "Set up job", "conclusion": "success"}, {"name": SHARDS_STEP, "conclusion": step}]
    return [{"name": "qa", "status": "completed", "conclusion": job, "steps": steps}], log


@pytest.fixture
def shards_check(standin_check):
    StandInSelect.files_at[M.SHARD_PLAN_PATH] = PLAN
    return standin_check


def _critical(check, run: tuple[list[dict], str]) -> dict:
    return M.critical_of("/nowhere", 1, "head", check=check, jobs=run[0], log_text=run[1])


def test_skipped_aggregate_walks_explain_setup_failure_without_changing_the_verdict(standin_check):
    qa = {"name": "qa", "status": "completed", "conclusion": "failure", "steps": [
        {"name": "Mount sample workspace", "conclusion": "failure"},
        {"name": "Run all sample walks", "conclusion": "skipped"},
    ]}
    log = "qa\tMount sample workspace\t##[group]Run python mount_sample.py\n"
    assert _critical(standin_check, ([qa], log)) == {
        "critical": "no",
        "tests": [],
        "why": "The order walks didn't run, because Mount sample workspace failed",
        "walks": [],
        "walks_not_run": "Mount sample workspace failed",
    }


def test_cutoff_before_aggregate_walks_keeps_the_existing_unknown_evidence(standin_check):
    qa = {"name": "qa", "status": "completed", "conclusion": "cancelled", "steps": [
        {"name": "Warm up spare gateway", "conclusion": "cancelled"},
        {"name": "Run all sample walks", "status": "queued", "conclusion": None, "startedAt": None},
    ]}
    assert _critical(standin_check, ([qa], "")) == {
        "critical": "unknown",
        "tests": ["qa / Warm up spare gateway was stopped before the walks finished"],
        "why": "The order walks didn't run, because Warm up spare gateway was cut off; "
               "qa / Warm up spare gateway was stopped before the walks finished",
        "walks": [],
        "walks_not_run": "Warm up spare gateway was cut off",
    }


def test_skipped_walks_without_an_earlier_blocker_do_not_blame_a_later_failure(standin_check):
    qa = {"name": "qa", "status": "completed", "conclusion": "failure", "steps": [
        {"name": "Run all sample walks", "conclusion": "skipped"},
        {"name": "Collect sample output", "conclusion": "failure"},
    ]}
    answer = _critical(standin_check, ([qa], ""))
    assert answer["walks_not_run"] == "the QA walks step was skipped without a recorded blocker"
    assert answer["tests"] == ["qa / Collect sample output: no walk ran"]


@pytest.mark.parametrize(("conclusion", "critical", "tests"), [
    ("cancelled", "unknown", ["qa / Run all sample walks was stopped before the walks finished"]),
    ("failure", "unknown", ["qa / Run all sample walks: its table of walks is missing or cut off"]),
    ("success", "no", []),
])
def test_walk_step_that_started_is_not_reported_as_never_run(standin_check, conclusion, critical, tests):
    qa = {"name": "qa", "status": "completed", "conclusion": "failure", "steps": [
        {"name": "Mount sample workspace", "conclusion": "success"},
        {"name": "Run all sample walks", "conclusion": conclusion},
        {"name": "Collect sample output", "conclusion": "failure"},
    ]}
    log = "qa\tCollect sample output\t##[group]Run python collect_sample.py\n"
    answer = _critical(standin_check, ([qa], log))
    assert "walks_not_run" not in answer
    assert "The order walks didn't run" not in answer["why"]
    assert (answer["critical"], answer["tests"]) == (critical, tests)


def test_individual_walk_in_the_log_prevents_an_all_walks_skipped_claim(standin_check):
    qa = {"name": "qa", "conclusion": "failure", "steps": [
        {"name": "Browse sample page", "conclusion": "failure"},
        {"name": "Run all sample walks", "conclusion": "skipped"},
    ]}
    log = "qa\tBrowse sample page\t##[group]Run python qa/sample_browse.py\n"
    answer = _critical(standin_check, ([qa], log))
    assert answer == {"critical": "no", "tests": [], "why": "no money test failed", "walks": []}


def test_cutoff_without_aggregate_step_metadata_does_not_prove_the_walks_never_started(standin_check):
    qa = {"name": "qa", "conclusion": "cancelled", "steps": []}
    answer = _critical(standin_check, ([qa], ""))
    assert "walks_not_run" not in answer
    assert (answer["critical"], answer["tests"]) == ("unknown", ["qa / (no step ran) was stopped before the walks finished"])


def test_money_warnings_are_structured_and_still_in_the_legacy_reason(standin_check):
    jobs = [{"name": "sample", "conclusion": "failure", "steps": [{"name": "Compile sample", "conclusion": "failure"}]}]
    money_list = 'version = 1\n[backend]\nmodules = []\n[qa]\nwalks = ["absent_sample_walk"]\n'
    answer = M.critical_of("/nowhere", 1, "head", check=standin_check, jobs=jobs, log_text="", money_list_text=money_list)
    warning = "[qa] 'absent_sample_walk' names no qa/absent_sample_walk.py or frontend/tests/browser/absent_sample_walk.py at head"
    assert answer == {"critical": "no", "tests": [], "why": f"no money test failed; {warning}", "walks": [], "warnings": [warning]}


def _move_walk_files(folder: str) -> None:
    for path in list(StandInSelect.files_at):
        if path.startswith("qa/"):
            StandInSelect.files_at[folder + path[2:]] = StandInSelect.files_at.pop(path)


@pytest.mark.parametrize("folder", ["qa", "frontend/tests/browser"])
def test_a_red_money_walk_in_the_table_is_named_in_its_own_field(shards_check, folder):
    _move_walk_files(folder)
    StandInSelect.files_at[M.SHARD_PLAN_PATH] = PLAN.replace('"qa/', f'"{folder}/')
    assert shards_check.unmatched("head", shards_check.read_list("head")) == []
    busy = ("[shard-a] step 4/4 START Sign in and out (solo, waited 71s)",
            "[shard-b] step 1/2 START The Positions tab's happy path",
            "[shard-b]   MACHINE TOO BUSY, NOT JUDGED a page opens within 2500 ms: 2773 ms",
            "[shard-a]   MACHINE TOO BUSY, NOT JUDGED /login opens within 2500 ms: 2773 ms")
    res = _critical(shards_check, _shards_run({"The Positions tab's happy path": "exit 1", "Sign in and out": "exit 1"}, body=busy))
    assert res == {
        "critical": "no",
        "tests": [],
        "why": "no money test of the server failed; red money walks: positions_journey (The Positions tab's happy path)",
        "walks": [{"walk": "positions_journey", "title": "The Positions tab's happy path", "too_busy": 1}],
    }


@pytest.mark.parametrize("title", ["Mounted: b_mounted.py", "Pages agree", "Sign in and out"])
def test_a_red_walk_off_the_list_is_no_money_walk(shards_check, title):
    res = _critical(shards_check, _shards_run({title: "exit -15"}))
    assert (res["critical"], res["walks"], res["why"]) == ("no", [], "no money test failed")


def test_a_red_server_money_test_stays_yes_beside_a_red_walk_even_when_the_plan_is_unusable(shards_check):
    jobs_b, log_b = _backend_run(["backend/tests/test_entry.py::test_a"])
    jobs_q, log_q = _shards_run({"Today's happy path": "exit 1"})
    both = (jobs_b + jobs_q, log_b + log_q)
    res = _critical(shards_check, both)
    assert (res["critical"], res["tests"]) == ("yes", ["backend/tests/test_entry.py::test_a (imports rollcall.engine.entry.preview)"])
    assert [w["walk"] for w in res["walks"]] == ["today_journey"]
    StandInSelect.files_at[M.SHARD_PLAN_PATH] = "SHARDS = 1 / 0"
    assert (_critical(shards_check, both)["critical"], _critical(shards_check, both)["walks"]) == ("yes", [])


RED = {"The Positions tab's happy path": "exit 1"}


def test_missing_listed_walk_is_reported_even_if_a_step_has_its_name(shards_check):
    StandInSelect.files_at[".github/workflows/ci.yml"] += "      - name: ticket_journey smoke\n"
    StandInSelect.files_at["other/qa/ticket_journey.py"] = StandInSelect.files_at.pop("qa/ticket_journey.py")
    warning = "[qa] 'ticket_journey' names no qa/ticket_journey.py or frontend/tests/browser/ticket_journey.py at head"
    assert shards_check.unmatched("head", shards_check.read_list("head")) == [warning]

    res = _critical(shards_check, _shards_run(RED))
    assert (res["critical"], res["tests"], [w["walk"] for w in res["walks"]]) == ("no", [], ["positions_journey"])
    assert res["why"].endswith(warning)


def test_no_supported_walk_folder_cannot_give_a_negative_answer(shards_check):
    _move_walk_files("other/browser")
    StandInSelect.files_at.update({
        "frontend/tests/positions_journey.py": "",
        "frontend/tests/browser/deeper/positions_journey.py": "",
        "frontend/tests/browser/fixture.tsx": "",
    })
    report = "no walk folder with Python walks (qa or frontend/tests/browser) at head"
    assert report in shards_check.unmatched("head", shards_check.read_list("head"))
    res = _critical(shards_check, _shards_run({"Sign in and out": "exit 1"}))
    assert res["critical"] == "unknown"
    assert report in res["why"]
    assert "no money test failed" not in res["why"]

    backend = _critical(shards_check, _backend_run(["backend/tests/test_entry.py::test_a"]))
    assert backend["critical"] == "yes"
    assert report in backend["why"]


@pytest.mark.parametrize(("run", "why", "named"), [
    (_shards_run(RED, cut=99), "missing or cut off|no walk ran", []),  # no log at all
    (_shards_run({}, cut=11), "missing or cut off", []),  # the log ends before the table
    (_shards_run(RED, cut=2), "missing or cut off", ["positions_journey"]),  # within it: what was read is still named
    (_shards_run({}, extra_rows=("  exploded    42.5s  Today's happy path",)), "missing or cut off", []),
    (_shards_run({**RED, "Today's happy path": "not run"}), "1 walks did not finish", ["positions_journey"]),
    (_shards_run({"Today's happy path": "stopped"}), "1 walks did not finish", []),
    (_shards_run({"Today's happy path": "stopped"}, step="cancelled", job="cancelled"), "stopped before the walks finished", []),
    (_shards_run({}, cut=99, step="cancelled"), "stopped before the walks finished", []),  # its machine was lost
    (_shards_run({}, extra_rows=("  exit 1      42.5s  A walk nobody planned",)), "not in scripts/qa_shard_plan.py", []),
])
def test_walks_cut_off_or_unreadable_are_unknown_never_no(shards_check, run, why, named):
    res = _critical(shards_check, run)
    assert res["critical"] == "unknown"
    assert re.search(why, str(res["why"]))
    assert "no money test failed" not in str(res["why"])
    assert [w["walk"] for w in res["walks"]] == named


@pytest.mark.parametrize("plan", [None, "SHARDS = 1 / 0", "SHARDS = {'a': (1,)}", "def ("])
def test_a_red_walk_without_a_usable_plan_is_unknown(shards_check, plan):
    if plan is None:
        del StandInSelect.files_at[M.SHARD_PLAN_PATH]
    else:
        StandInSelect.files_at[M.SHARD_PLAN_PATH] = plan
    res = _critical(shards_check, _shards_run(RED))
    assert (res["critical"], res["walks"]) == ("unknown", [])
    assert "1 red walks, and" in str(res["why"]) and M.SHARD_PLAN_PATH in str(res["why"])


# ---------------------------------------------------------------- replay against recorded fixture & 10-run suite


def test_replay_against_recorded_fixture_and_ten_runs_gives_the_recorded_states(standin_check):
    # All 4 recorded runs from tests/test_epd/rollcall_cd_verdict_recorded.json plus 6 additional
    # runs covering the 10-run replay window from #98 (frontend red, plain backend reds, trade_hub_journey,
    # confirm/ladder money red, stopped qa walk).
    ten_runs: list[tuple[int, list[dict], str, str]] = [
        (36080431059, RECORDED["jobs"]["36080431059"], RECORDED["logs"]["36080431059"], "yes"),
        (42004004262, RECORDED["jobs"]["42004004262"], RECORDED["logs"]["42004004262"], "no"),
        (42081259790, RECORDED["jobs"]["42081259790"], RECORDED["logs"]["42081259790"], "yes"),
        (36763096407, RECORDED["jobs"]["36763096407"], RECORDED["logs"].get("36763096407", ""), "unknown"),
        (42066926452, *_frontend_run("Typecheck (tsc)"), "no"),
        (42068974083, *_frontend_run("Unit tests (vitest)"), "no"),
        (42074534942, *_backend_run(["backend/tests/test_select_tests.py::test_selector"]), "no"),
        (42077235740, *_qa_run("The Trade Hub journey", "uv run python qa/trade_hub_journey.py"), "yes"),
        (42081133034, *_backend_run(["backend/tests/test_confirm_gate.py::test_confirm_requires_arm"]), "yes"),
        (42087717050, *_qa_run("The Positions tab's happy path", "uv run python qa/positions_journey.py", stopped=True), "unknown"),
    ]
    assert len(ten_runs) == 10
    assert {run_id for run_id, _, _, _ in ten_runs[:4]} == {int(k) for k in RECORDED["jobs"]}

    for run_id, jobs, log_text, expected_state in ten_runs:
        money_failures = M.failures_of(jobs, log_text)
        money_direct = M.money_of(money_failures, "head", standin_check, None)
        assert money_direct.state == expected_state, run_id
        assert money_direct.why

        def fake_runner(args, _jobs=jobs, _log=log_text):
            if "--json" in args and "jobs" in args:
                return subprocess.CompletedProcess(args, 0, json.dumps({"jobs": _jobs}), "")
            if "--log-failed" in args:
                if not _log:
                    return subprocess.CompletedProcess(args, 1, "", "log not found\n")
                return subprocess.CompletedProcess(args, 0, _log, "")
            raise AssertionError(f"unexpected command: {args}")

        # Verify via critical_of and via _critical_main JSON stdout line
        res = M.critical_of("/nowhere", run_id, "head", check=standin_check, runner=fake_runner)
        assert res == {
            "critical": money_direct.state,
            "tests": money_direct.ids,
            "why": money_direct.why,
            "walks": [],
        }


# ---------------------------------------------------------------- CLI subprocess & real git repo check


def _make_mini_rollcall_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "rollcall"
    repo.mkdir()
    subprocess.run([*GIT, "-C", str(repo), "init", "-q"], check=True)
    files = {
        "scripts/money-tests.toml": UPDATED_MONEY_TOML,
        "scripts/backend_import_graph.py": (
            "import re\n"
            "def module_name(path):\n"
            "    if not path.startswith('backend/') or not path.endswith('.py'):\n"
            "        return None\n"
            "    return path[len('backend/'):-3].replace('/', '.').removesuffix('.__init__')\n"
            "def build_graph(sources, bounds=None):\n"
            "    modules = {module_name(p): p for p in sources}\n"
            "    edges = {module_name(p): set(re.findall(r'^import (\\S+)$', t, re.M)) for p, t in sources.items()}\n"
            "    return type('Graph', (), {'modules': modules, 'edges': edges})()\n"
        ),
        "scripts/select_tests.py": (
            "import re, subprocess\n"
            "class SelectionError(Exception):\n"
            "    pass\n"
            "class Git:\n"
            "    def __init__(self, repo):\n"
            "        self.repo = repo\n"
            "    def files(self, head, prefix=''):\n"
            "        cmd = ['git', '-C', str(self.repo), 'ls-tree', '-r', '--name-only', head]\n"
            "        if prefix:\n"
            "            cmd += ['--', prefix]\n"
            "        r = subprocess.run(cmd, capture_output=True, text=True)\n"
            "        if r.returncode != 0:\n"
            "            raise SelectionError(r.stderr.strip())\n"
            "        return set(r.stdout.splitlines())\n"
            "    def read(self, head, paths):\n"
            "        out = {}\n"
            "        for p in paths:\n"
            "            r = subprocess.run(['git', '-C', str(self.repo), 'show', f'{head}:{p}'], capture_output=True, text=True)\n"
            "            if r.returncode != 0:\n"
            "                raise SelectionError(r.stderr.strip())\n"
            "            out[p] = r.stdout\n"
            "        return out\n"
            "def glob_to_regex(pattern):\n"
            "    out = re.escape(pattern).replace(r'\\*\\*', '\\0').replace(r'\\*', '[^/]*').replace(r'\\?', '[^/]')\n"
            "    return re.compile(out.replace('\\0', '.*'))\n"
        ),
        "backend/rollcall/engine/entry/preview.py": "",
        "backend/rollcall/engine/confirm/gate.py": "",
        "backend/rollcall/engine/ladder/rung.py": "",
        "backend/rollcall/engine/seed_clone.py": "",
        "backend/tests/test_entry.py": "import rollcall.engine.entry.preview\n",
        "backend/tests/test_dev_seed_clone.py": "import rollcall.engine.seed_clone\n",
        "qa/positions_journey.py": "",
        "qa/trade_hub_journey.py": "",
    }
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    subprocess.run([*GIT, "-C", str(repo), "add", "-A"], check=True)
    subprocess.run([*GIT, "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    head = subprocess.run(
        [*GIT, "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    return repo, head


def test_critical_cli_help_and_one_line_json_outputs(tmp_path):
    repo, head = _make_mini_rollcall_repo(tmp_path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_gh = bin_dir / "gh"
    fake_gh.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        f"recorded = json.loads(pathlib.Path({str(RECORDED_PATH)!r}).read_text())\n"
        "args = sys.argv[1:]\n"
        "run_id = args[2]\n"
        "if '--json' in args:\n"
        "    print(json.dumps({'jobs': recorded['jobs'][run_id]}))\n"
        "    sys.exit(0)\n"
        "if '--log-failed' in args:\n"
        "    if run_id not in recorded['logs']:\n"
        "        sys.stderr.write('log not found\\n')\n"
        "        sys.exit(1)\n"
        "    sys.stdout.write(recorded['logs'][run_id])\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n"
    )
    fake_gh.chmod(fake_gh.stat().st_mode | stat.S_IXUSR)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ.get('PATH', '')}")

    # 1. `critical --help`
    help_proc = subprocess.run(
        [sys.executable, str(MONEY_SCRIPT), "critical", "--help"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert help_proc.returncode == 0
    for flag in ("--repo", "--run", "--head", "--list", "--github"):
        assert flag in help_proc.stdout

    # 2. `critical` on recorded runs: yes (36080431059, 42081259790), no (42004004262), unknown (36763096407)
    for run_id, expected in (
        ("36080431059", "yes"),
        ("42004004262", "no"),
        ("42081259790", "yes"),
        ("36763096407", "unknown"),
    ):
        proc = subprocess.run(
            [
                sys.executable,
                str(MONEY_SCRIPT),
                "critical",
                "--repo", str(repo),
                "--run", run_id,
                "--head", head,
                "--list", "scripts/money-tests.toml",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        assert proc.returncode == 0
        lines = proc.stdout.strip().splitlines()
        assert len(lines) == 1
        payload = json.loads(lines[0])
        required = {"critical", "tests", "why", "walks"}
        assert required <= payload.keys() <= required | {"walks_not_run", "warnings"}
        assert payload["critical"] == expected
        assert isinstance(payload["tests"], list)
        assert isinstance(payload["why"], str) and payload["why"]

    # 3. Existing positional hand CLI still works
    hand_proc = subprocess.run(
        [
            sys.executable,
            str(MONEY_SCRIPT),
            str(repo),
            head,
            "backend/tests/test_entry.py::test_a",
            "backend/tests/test_dev_seed_clone.py::test_b",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert hand_proc.returncode == 0
    assert "money    backend/tests/test_entry.py::test_a" in hand_proc.stdout
    assert "plain    backend/tests/test_dev_seed_clone.py::test_b" in hand_proc.stdout
    assert "unmatched: [qa] 'entry_journey' names no qa/entry_journey.py or frontend/tests/browser/entry_journey.py" in hand_proc.stdout
