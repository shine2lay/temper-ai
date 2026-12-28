#!/usr/bin/env python3
"""The EPD loop: propose (report → bets) → [owner picks, on disk] → tasks → build → ship → [owner] → deploy → measure.

The product, design and engineering departments as one loop. Every stage is a
function from files to files; this script is only the wiring, and the keeper
of the state on disk under

    <workspaces>/epd/<repo>/
        goals.md            the owner writes this; read fresh every proposal
        profile.md          what the product is and how the code is laid out
        bets.tsv            the ledger: one row per bet, status and outcome
        backlog.md          the owner's queue and declines, and the loop's record of acting on
                            them (lines are annotated, never removed)
        reports/<round>/    one per proposal: report.md  walk_N.md  round.json
        bets/<bet_id>/      bet.md  bet.json  decision.md  tasks.json
                            build.json  pr.md  outcome.md  state.json

    The agents' files (report.md, bet.md, tasks.json, outcome.md) are written
    by the temper container's user; the owner's decision goes in its own file
    (decision.md) because this script cannot append to theirs.

Two temper runs make one turn of the loop:

    epd_propose  three browser walks, taking turns on the Alpaca paper account
                 through a dev stack of main while the market is open →
                 report.md; then
                 one to five candidate bets, each a pitch with a falsifiable
                 invariant and a pre-registered threshold → bets/<id>/bet.md
    epd_loop     for one bet off the top of backlog.md: tasks → build (the
                 engineering pipeline) → ship (PR) → [owner: merge?] → deploy
                 → measure → outcome.md

Between them the owner reads the candidates, edits the ones worth building
and lists them in backlog.md in order. `run` does the right thing: a bet in
the backlog is started; none, and candidates waiting for the owner's word,
is reported; none at all, and a proposal is run. The report is walked only
when there is nothing planned -- or on `run --propose`, for more.

Usage:
    epd_loop.py status
    epd_loop.py run [--propose] [--keep] [--wait]   # one temper run: the top bet, or a proposal
    epd_loop.py propose [--focus TEXT] [--when-open] # a proposal now (market hours), or armed for the open
    epd_loop.py propose --after-close [--focus TEXT] # a proposal with the market shut: no orders
    epd_loop.py propose ... --lens TEXT              # who walks, instead of the profile's user
    epd_loop.py collect [--keep]                    # record what the last run produced
    epd_loop.py after-close [--keep]                # measure again, with the market shut, the bets
                                                    # whose "(after the close)" criteria waited for it
    epd_loop.py resume [--at STAGE]                 # fork a failed loop run at its last good stage
    epd_loop.py approve BET [--note TEXT]           # put a candidate at the end of backlog.md
    epd_loop.py reject BET --why TEXT               # turn a candidate down, for the record
    epd_loop.py next [--until STAGE] [--keep]       # the loop's stages one by one, from here
    epd_loop.py stage STAGE --bet BET               # run one stage alone, on its files
    epd_loop.py down BET                            # tear down the bet's stacks
    epd_loop.py scorecard

STAGE is one of: tasks build ship deploy measure.
The places a human is required: backlog.md (which bets, in what order) and
the PR (merge, request changes, close -- in temper's UI or on GitHub).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

API = os.environ.get("TEMPER_API", "http://localhost:8420")
WORKSPACES = Path(os.environ.get("EPD_WORKSPACES", "/home/shinelay/temper-ai/workspaces"))
# Where this loop's own configs live, so a run can record which version of each
# stage produced it.
CONFIG_DIR = Path(os.environ.get("EPD_CONFIG_DIR", str(Path(__file__).resolve().parent.parent)))
# The same directory as the temper containers see it. Every path handed to
# temper (a run's workspace, a file an agent should write) is a container
# path; every path this script touches itself is a host path. The sandbox
# compares the run's workspace with each tool call's directory as strings,
# so mixing the two refuses every call: the pipeline's agents work in
# /app/workspaces/repos/..., and a run whose workspace was given as
# /home/shinelay/... refused all of them (b001's first build, $1.41 of
# refusals).
CONTAINER_WORKSPACES = os.environ.get("EPD_CONTAINER_WORKSPACES", "/app/workspaces")


def cpath(p: Path | str) -> str:
    """A host path under WORKSPACES as the container sees it."""
    s = str(p)
    if not s.startswith(str(WORKSPACES)):
        raise ValueError(f"{s} is not under {WORKSPACES}")
    return CONTAINER_WORKSPACES + s[len(str(WORKSPACES)):]


def hpath(p: str) -> Path:
    """A container path under /app/workspaces as a host path."""
    if p.startswith(CONTAINER_WORKSPACES):
        return WORKSPACES / p[len(CONTAINER_WORKSPACES):].lstrip("/")
    return Path(p)
REPO_NAME = os.environ.get("EPD_REPO", "rollcall")
REPO_URL = os.environ.get("EPD_REPO_URL", "git@github.com:shine2lay/rollcall.git")
# The checkout on the host: pushes the branch and opens the PR (the container's
# deploy key is read-only), and deploy_prod builds the live product from it
# (`standee up` this tree), so a release needs it clean and at the commit being
# shipped. EPD_REPO_CHECKOUT points a deployer at a checkout of its own.
REPO_CHECKOUT = Path(os.environ.get("EPD_REPO_CHECKOUT", "/home/shinelay/rollcall"))
GH_REPO = os.environ.get("EPD_GH_REPO", "shine2lay/rollcall")
BASE_BRANCH = os.environ.get("EPD_BASE_BRANCH", "master")
# The live product: the standee environment, its URL, and the host port its
# front door is pinned to. `ship` merges, backs this up, and stands it up
# again from the merge commit.
PROD_ENV = os.environ.get("EPD_PROD_ENV", "rollcall-prod")
PROD_CONTAINER = os.environ.get("EPD_PROD_CONTAINER", "rollcall-prod-rollcall-1")
# Where the live product's data lives: var/ (the database, every order ever placed), .env, fixtures/,
# data/. Not the checkout it is built from: rollcall's deploy/compose.live.yaml (tier prod) mounts
# ${ROLLCALL_HOME}/var at /data by absolute path, so a release may be built from any clean checkout
# (REPO_CHECKOUT; the continuous deployer's is ~/rollcall-deploy) and still open the owner's database.
# Which of its two places it is in is looked up when a live action starts (use_live_home), never here:
# the folder may move between two releases, and tests and CI have neither place. EPD_PROD_HOME names one
# instead. Until then PROD_HOME is None, and so are the two paths under it.
PROD_HOME: Path | None = None
# The live server's env file: its compose reads it (PROD_HOME/.env, deploy/compose.live.yaml), so a
# secret put here reaches the container without ever appearing in a command line.
PROD_ENV_FILE: Path | None = None
#: The live database on the host: deploy/compose.live.yaml mounts PROD_HOME/var at /data.
PROD_DB: Path | None = None


def _live_paths(home: Path) -> None:
    """The live data is in `home`: for this driver, and as ROLLCALL_HOME for every standee call it makes
    (`standee rollback` reads it again when it recreates the container)."""
    global PROD_HOME, PROD_ENV_FILE, PROD_DB
    PROD_HOME = home
    PROD_ENV_FILE = Path(os.environ.get("EPD_PROD_ENV_FILE") or home / ".env")
    PROD_DB = Path(os.environ.get("EPD_PROD_DB") or home / "var" / "rollcall.db")
    os.environ["ROLLCALL_HOME"] = str(home)


if os.environ.get("EPD_PROD_HOME"):
    _live_paths(Path(os.environ["EPD_PROD_HOME"]))


def use_live_home() -> Path:
    """Look up where the live data is now (rollcall_home: the one place that holds the database) and use it for
    everything that follows. Dies, nothing changed, when it is in both places or in neither."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import rollcall_home

    try:
        home = rollcall_home.find(os.environ)
    except rollcall_home.HomeRefused as e:
        die(f"{e}; nothing was changed", DEPLOY_STOPPED)
    _live_paths(home)
    return home


# One production deploy at a time on this machine: the loop's own deploy after a merge and `wt deploy`'s
# release hook (configs/epd/bin/rollcall_cd_deploy.py deploy) both go through deploy_prod, which
# holds this lock for the whole release, undo included, and refuses to start while another holds it.
DEPLOY_LOCK = Path(os.environ.get("EPD_DEPLOY_LOCK", str(Path.home() / ".local" / "state" / "rollcall-cd" / "deploy.lock")))
#: deploy_prod's exit code when another deploy holds DEPLOY_LOCK, or another standee command held standee's
#: lock for STANDEE_LOCK_LIMIT: nothing was changed, try again later.
DEPLOY_BUSY = 75
#: deploy_prod's exit code when the order guard refuses: the commit live now is not an ancestor of the one
#: asked for (older over newer, or a commit this checkout cannot place), and it is no undo. Nothing changed.
DEPLOY_REFUSED = 76
#: deploy_prod's exit code when the commit asked for is the one live now: nothing to release, nothing changed.
DEPLOY_ALREADY_LIVE = 77
#: deploy_prod's exit code when a release with a candidate gate stopped before prod: its one candidate image
#: did not build, could not be shown to be the commit, or its gate blocked or could not judge; or when the live
#: data was not found in exactly one place (use_live_home) or has no settings file. Nothing changed.
DEPLOY_STOPPED = 78
#: Where the release tags go: origin of REPO_CHECKOUT (shine2lay/rollcall), as prod/<UTC yyyymmdd-hhmm>.
RELEASE_TAG_PREFIX = "prod/"
#: Who hears when a healthy release could not be tagged (rollcall_cd_notify.role).
RELEASE_NOTIFY_ROLE = "rollcall"
#: deploy_prod's kinds: forward (the order guard applies) or undo (an older commit may go back live).
RELEASE_KINDS = ("forward", "undo")
PROD_URL = os.environ.get("EPD_PROD_URL", "https://rollcall.wai2shine.com")
PROD_HOST_PORT = os.environ.get("EPD_PROD_HOST_PORT", "8020")
# The pipeline's clone of the repository (task_worktree keeps it): the report
# stands its stack up from here and the tasks stage reads it, so the loop
# never depends on the state of the owner's checkout.
MAIN_CLONE = WORKSPACES / "repos" / REPO_NAME / "main"
# What the plan stage reads (epd_loop v8): a detached worktree of origin/<base> per bet, made when its
# run starts (plan_snapshot), so a bet plans against the commit its build starts from, with the
# knowledge folder (.temper/) of that commit, and not against MAIN_CLONE, which anything may move.
PLANS_DIR = WORKSPACES / "repos" / REPO_NAME / "plans"
SERVER_CONTAINER = os.environ.get("EPD_TEMPER_CONTAINER", "temper-ai-server-1")

# The seed's test accounts (backend/rollcall/tenancy/seed.py). The dev tier's
# seed hook creates them on a stack's first `up`.
QA_EMAIL = os.environ.get("EPD_QA_EMAIL", "qa@rollcall.test")
QA_EMPTY_EMAIL = os.environ.get("EPD_QA_EMPTY_EMAIL", "qa-empty@rollcall.test")
QA_PASSWORD = os.environ.get("EPD_QA_PASSWORD", "rollcall-qa")

# A proposal's walkers use the seed's Alpaca paper login instead (seed_alpaca_paper in seed.py: made
# on a stack's first `up` when the host has the keys). Every walk before it ran on the mock broker,
# most with the market shut, and five walks in three rounds reported an entry that could not fill as
# the product's friction (b017): the practice broker fills rolls but not entries, and a real broker
# takes no entry while the market is shut. The paper account behaves like the owner's broker -- real
# prices, real fills, a market that is open or not -- so a round walks it only while the market is
# open, its three walkers take turns, and rounds run one at a time: every walker in every stack
# trades the same paper book.
PAPER_EMAIL = os.environ.get("EPD_PAPER_EMAIL", "alpaca@rollcall.test")
# The paper keys. The dev stacks read the same file when they are stood up (deploy/compose.dev.yaml).
PAPER_KEYS_FILE = Path(os.environ.get("EPD_PAPER_KEYS_FILE", str(Path.home() / ".config" / "rollcall" / "dev.env")))
ALPACA_PAPER_API = os.environ.get("EPD_ALPACA_PAPER_API", "https://paper-api.alpaca.markets")
# The walkers take turns, and a walk may run to its 20-minute limit: this much of the session must be
# left when a round starts, or the last walker reaches an order ticket after the close.
MARKET_MIN_LEFT_MIN = int(os.environ.get("EPD_MARKET_MIN_LEFT_MIN", "60"))
# `propose --when-open` starts the round this long after the open: the first minutes quote the widest.
OPEN_DELAY_MIN = int(os.environ.get("EPD_OPEN_DELAY_MIN", "15"))

# EPD's own paper accounts (the owner made them 2026-09-23, named "Walk" and "QA"): the walkers trade
# WALK, and a bet's checks -- the build's QA and the live measure -- use QA. Their keys are in
# PAPER_KEYS_FILE as ROLLCALL_DEV_ALPACA_API_KEY_<ACCOUNT> / ROLLCALL_DEV_ALPACA_SECRET_KEY_<ACCOUNT>. The
# unsuffixed pair stays every dev stack's default, because the RollCall chat's spikes share it; EPD moves
# its own stacks' alpaca@ login onto its own account after the seed (paper_login_on, task_deploy).
WALK_ACCOUNT = "WALK"
QA_ACCOUNT = "QA"
# The owner, 2026-09-23 (m15736): "we have the paper trading account, lets just [use] it for QA instead of
# stale-seed". A bet about the seed itself keeps the seed's qa@: its state says "qa": "seed".
QA_ON_PAPER = os.environ.get("EPD_QA_ON_PAPER", "1") != "0"
# A bet checked on paper starts only when its checks land in the session: its first QA comes about
# BET_LEAD_MIN into the build, and its last QA, deploy and measure about BET_NEED_MIN.
BET_LEAD_MIN = int(os.environ.get("EPD_BET_LEAD_MIN", "50"))
BET_NEED_MIN = int(os.environ.get("EPD_BET_NEED_MIN", "170"))
# The plan stage runs first and needs no market: 1 h 48 min on b019 (2026-09-25), before its last
# pass was added. A run that plans starts that much earlier; one resumed at `build` does not plan.
PLAN_MIN = int(os.environ.get("EPD_PLAN_MIN", "120"))
# EPD_ANY_TIME=1 starts or resumes such a bet anyway (its checks may meet a shut market).
ANY_TIME = os.environ.get("EPD_ANY_TIME", "0") == "1"
# Run inside a stack's rollcall container: alpaca@'s keys from the stack's own environment, so a key
# never passes through this driver, temper, or a log.
PAPER_REKEY_SCRIPT = (
    'set -eu; k=$(printenv ROLLCALL_DEV_ALPACA_API_KEY_{account} || true); '
    's=$(printenv ROLLCALL_DEV_ALPACA_SECRET_KEY_{account} || true); '
    '[ -n "$k" ] && [ -n "$s" ] || {{ echo "this stack has no ROLLCALL_DEV_ALPACA_*_{account} keys: they go in '
    '~/.config/rollcall/dev.env, and a stack reads that file when it is stood up"; exit 3; }}; '
    'rollcall tenant set-secret {email} alpaca ALPACA_API_KEY "$k"; '
    'rollcall tenant set-secret {email} alpaca ALPACA_SECRET_KEY "$s"')
# What the checkers are told about the paper login (verify on the branch's stack, measure on prod).
PAPER_QA_NOTE = (
    "That login is a real Alpaca PAPER account (EPD's \"QA\" account), not a seeded book: real quotes, real "
    "fills, and a market that is open or shut. Other checks use it too, so expect positions and orders you did "
    "not make, and never cancel, replace or close one you did not place. Place an order only when a clause "
    "needs one, the smallest that shows it (1 contract, or 100 shares), and cancel what you placed before you "
    "finish unless the clause needs it working. Check every clause on this login first. The seed's accounts are "
    "still on this stack (qa@rollcall.test, same password: a generated book on the practice broker): use them "
    "only for a clause that needs a state a paper book cannot have (history from before the account existed, "
    "an assignment, an expiry), and name the login in that clause's evidence. A clause that needs the market "
    "open while it is shut is `unverified`, with \"market shut\" in its evidence.")
PAPER_MEASURE_NOTE = (
    "That login is a real Alpaca PAPER account (EPD's \"QA\" account) on the live server: real quotes, real "
    "fills, and a market that is open or shut. The builds' checks share it, so expect positions and orders "
    "you did not make, and never cancel, replace or close one you did not place. Place an order only when the "
    "bet needs one, the smallest that shows it, and cancel it before you finish. The seed's QA login is on this "
    "server too (qa@rollcall.test, same password: its own generated book on the practice broker): use it only "
    "for what a paper book cannot show (history from before the account existed, an assignment, an expiry), "
    "and say which login each finding came from.")

LOOP_DIR = WORKSPACES / "epd" / REPO_NAME
BETS_DIR = LOOP_DIR / "bets"
# What QA and measure can reach on the stacks and on prod, for the plan stage (its criteria and
# proof name only what a checker can get to). Kept by hand when logins or pages change.
REACH_PATH = LOOP_DIR / "reach.md"
LEDGER = LOOP_DIR / "bets.tsv"
LEDGER_COLUMNS = ["bet_id", "date", "title", "threshold", "status", "outcome"]
# The owner's list. One bet id per line, top first; anything else on the line is for the owner.
BACKLOG = LOOP_DIR / "backlog.md"
BACKLOG_HEADER = """# Backlog

Your decisions on the candidate bets, and the loop's record of acting on them. Lines are never
removed: the loop appends "→ what it did, when" to a line instead, and skips lines it has acted on.

## Queue

One bet id per line, top first; anything after the id is a note, kept with the decision. The loop
takes the first bet here that is still waiting (`proposed` in bets.tsv). A line here is your
signature on the invariant as it stands in bets/<id>/bet.md when the loop picks it up -- edit the
pitch first if it is not quite right. Reorder lines to change the loop's mind. A line here for a
bet you declined earlier reopens it.

## Declined

One bet id per line, then why. The loop records each as your decision, with the reason, the next
time it runs (`epd_loop.py reject <id> --why '...'` writes the line for you). Candidates in
neither list wait.
"""
BACKLOG_MARK = "  \u2192 "  # what the loop did with a line, and when; a line with one is done with
# One proposal = one round: a report and the candidates it produced.
REPORTS_DIR = LOOP_DIR / "reports"
# Bet directories made before a proposal. epd_bet v6 sends every problem not on file through the pitch
# stage, one slot each (the owner, 2026-09-25: every non-duplicate problem is pitched); rounds r014-r018
# listed 9-14 items each, duplicates included. More problems than slots go to left_out as "no slot
# left". (Before v6 one agent filled one to five.)
SLOTS = 12
# The product's code at a round's commit, one read-only copy per commit, for the pitch stage's readers.
CODE_DIR = LOOP_DIR / "code"

STAGES = ["plan", "build", "ship", "deploy", "measure"]
# The plan stage's box was called `tasks` until epd_loop v13 (queue task 15, 2026-09-27: each part of
# the run in its own box, named for what it does). Runs, checkpoints, state files and commands from
# before still say `tasks`; they are read as `plan`.
OLD_STAGE_NAMES = {"tasks": "plan"}


def stage_named(name: str | None) -> str | None:
    """A stage's name as it is now, whatever it was called when it was recorded."""
    return OLD_STAGE_NAMES.get(name, name) if name else name


def old_names(stage: str) -> set[str]:
    """Every name a stage's box has had, its current one first among them."""
    return {stage} | {old for old, new in OLD_STAGE_NAMES.items() if new == stage}

TERMINAL = {"rejected", "kept", "iterate", "killed", "closed", "changes_requested"}
# On file, waiting for the owner's word: not open, not finished.
WAITING = {"proposed"}
# PRs parked at the loop's gate at once. The loop builds the next bet while one waits for the
# owner's word -- a candidate is cheap next to the owner's time -- but not past this: every
# undecided PR is a build the owner has not looked at and a branch the next one may conflict with.
PARKED_LIMIT = 2
# status after each stage completes; what `next` does is read off the status
AFTER = {
    "plan": "tasked",
    "build": "built",
    "ship": "pr_opened",
    "deploy": "shipped",
}
NEXT_STAGE = {
    "proposed": None,  # waiting in the backlog (or not yet in it)
    "approved": "plan",
    "tasked": "build",
    "built": "ship",
    "build_failed": None,
    "pr_opened": None,  # the second gate: waits for the owner's word on the PR
    "shipped": "measure",
}

# The owner's word on a PR, as the gate offers it. The labels are what the dashboard shows and
# what comes back selected, so they are matched exactly and not paraphrased anywhere.
PR_MERGE, PR_CHANGES, PR_CLOSE = "Merge", "Request changes", "Close"
PR_DECISIONS = {PR_MERGE: "merge", PR_CHANGES: "request_changes", PR_CLOSE: "close"}


# ----------------------------------------------------------------- helpers --

def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def die(msg: str, code: int = 1) -> None:
    log(f"ERROR: {msg}")
    sys.exit(code)


def read(path: Path) -> str:
    return path.read_text() if path.exists() else ""


def write(path: Path, text: str) -> None:
    """Write the file whole, replacing one the container's user left there if need be.

    A file the container wrote is not this user's to open for writing; the directory is shared,
    so a new file put in its place is. That is how the owner's edits to a pitch land, too.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    # the container user (uid 999) has to be able to write next to it
    os.chmod(tmp, 0o666)
    os.replace(tmp, path)


def mkdir_shared(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o777)


def share_bet_dir(bdir: Path) -> None:
    """Open a bet's directory, and this user's files in it, to the container's user.

    A run's stages write there as uid 999: tasks.json and build.json new, bet.json rewritten where it
    lies. Anything made here other than by write() and mkdir_shared shuts them out. On 2026-09-23
    b010's tasks node could not save its list, and its ship node died on build.json, then on bet.json.
    The container's own files are its already, and not this user's to change.
    """
    mkdir_shared(bdir)
    for p in bdir.iterdir():
        if p.is_file() and p.stat().st_uid == os.getuid() and p.stat().st_mode & 0o777 != 0o666:
            os.chmod(p, 0o666)


# The loop is started by systemd as often as by a shell, and a user unit gets a
# minimal environment: no ~/.local/bin, so no `standee`. That has now cost two
# runs (b002 on the first stage, b003 on the first line), each time discovered
# only after the stack-up had already begun. The PATH a program needs is part of
# the program, not of whoever happens to launch it, so state it here -- and say
# so at the start of a run, rather than at the first use, hours in.

EXTRA_PATH = [str(Path.home() / ".local" / "bin"), "/usr/local/bin", "/usr/bin", "/bin"]
os.environ["PATH"] = os.pathsep.join(
    dict.fromkeys([p for p in os.environ.get("PATH", "").split(os.pathsep) if p] + EXTRA_PATH)
)


def require_tools(*names: str) -> None:
    """Refuse to start when something the run will need is not there."""
    missing = [n for n in names if not shutil.which(n)]
    if missing:
        die(f"not on PATH: {', '.join(missing)}\n"
            f"PATH is {os.environ['PATH']}\n"
            f"(a systemd user unit does not inherit a login PATH; "
            f"EXTRA_PATH in this file is what should have covered it)")


def sh(cmd: list[str], cwd: Path | None = None, check: bool = True,
       env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run `cmd`, showing it and its output; `env` (optional) is the whole environment it gets."""
    # a multi-line argument (a script) is shown by its first line only
    log("$ " + " ".join(a.split("\n", 1)[0] + (" …" if "\n" in a else "") for a in cmd))
    r = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, env=env)
    if r.stdout.strip():
        print(r.stdout.rstrip(), flush=True)
    if r.returncode != 0:
        print(r.stderr.rstrip(), flush=True)
        if check:
            die(f"command failed ({r.returncode}): {' '.join(cmd)}")
    return r


def unstr(v):
    """workflow_output values arrive stringified: 'None', 'True', "['a']"."""
    if v is None or v == "None":
        return None
    if v in ("True", "False"):
        return v == "True"
    if isinstance(v, str) and v[:1] in "[{":
        try:
            return json.loads(v)
        except ValueError:
            try:
                import ast
                return ast.literal_eval(v)
            except (ValueError, SyntaxError):
                return v
    return v


# ------------------------------------------------------------------ temper --
#
# temper names whoever writes to its API (docs/api-access.md): the host scripts send the autopilot's
# key on every write, read from its file each time and never printed, logged or passed on. The file
# is on the host only; inside a box (`turn`, `stage ship`) it isn't there, and nothing there writes.

API_KEY_FILE = Path.home() / ".config" / "temper" / "api-keys" / "autopilot.key"


def api_headers(request_id: str = "") -> dict:
    """Headers for a write to temper: JSON, the autopilot's key when this host holds it, and an
    X-Request-ID that ties the write to the caller's own log line when there is one."""
    headers = {"Content-Type": "application/json"}
    try:
        key = Path(os.environ.get("TEMPER_API_KEY_FILE") or API_KEY_FILE).read_text().strip()
    except OSError:
        key = ""
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if request_id:
        headers["X-Request-ID"] = request_id
    return headers


def post_run(workflow: str, inputs: dict, workspace: str) -> str:
    body = json.dumps({"workflow": workflow, "workspace_path": workspace, "inputs": inputs}).encode()
    req = urllib.request.Request(f"{API}/api/runs", data=body, headers=api_headers())
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)["execution_id"]


def get_run(execution_id: str) -> dict:
    with urllib.request.urlopen(f"{API}/api/workflows/{execution_id}", timeout=60) as resp:
        return json.load(resp)


def wait_for(execution_id: str, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    delay, last = 5.0, ""
    while time.monotonic() < deadline:
        time.sleep(delay)
        delay = min(delay * 1.3, 30.0)
        try:
            info = get_run(execution_id)
        except (urllib.error.URLError, TimeoutError):
            continue
        running = [n["name"] for n in info.get("nodes") or [] if n.get("status") == "running"]
        line = f"{info.get('status')} running={running} cost=${info.get('total_cost_usd') or 0:.2f}"
        if line != last:
            log(f"  run {execution_id[:8]}: {line}")
            last = line
        if info.get("status") not in ("running", "pending"):
            return info
    return {"status": "timeout", "id": execution_id}


def config_versions(workflow: str) -> dict[str, int]:
    """The `version:` of the workflow and of every agent it names.

    Read from the YAML rather than parsed with a YAML library: a two-line grep
    has no dependency, and a wrong answer here costs a wrong label on a
    recorded outcome, not a wrong action. Caveat worth knowing: temper imports
    these files at startup, so if one was edited without a restart, the number
    recorded is the file's, not the server's.
    """
    versions: dict[str, int] = {}

    def read(path: Path) -> tuple[int | None, list[str]]:
        if not path.exists():
            return None, []
        text = path.read_text()
        m = re.search(r"^\s{2}version:\s*(\d+)\s*$", text, re.M)
        agents = re.findall(r"^\s+agent:\s*(\S+)\s*$", text, re.M)
        return (int(m.group(1)) if m else None), agents

    # Keys carry the kind: a stage's workflow and its agent usually share a
    # name (epd_measure the workflow drives epd_measure the agent), and an
    # untyped key silently kept only the second one.
    wf_version, agents = read(CONFIG_DIR / "workflows" / f"{workflow}.yaml")
    if wf_version is not None:
        versions[f"workflow:{workflow}"] = wf_version
    for agent in dict.fromkeys(agents):
        agent_version, _ = read(CONFIG_DIR / "agents" / f"{agent}.yaml")
        if agent_version is not None:
            versions[f"agent:{agent}"] = agent_version
    return versions


def rate_limited(run_id: str) -> bool:
    """Did this run fail because the account was rate limited?

    The 429 is only in the run's event log, which lives inside the server
    container; the API's node error_message is empty. A quota wall is not a
    failure of the work, so the loop waits it out rather than dying.
    """
    r = subprocess.run(["docker", "exec", SERVER_CONTAINER, "sh", "-c",
                        f"grep -c -e RateLimitError -e rate_limit_error /app/data/logs/{run_id}/events.jsonl || true"],
                       text=True, capture_output=True)
    return (r.stdout.strip().splitlines() or ["0"])[-1] not in ("0", "")


def run_workflow(workflow: str, inputs: dict, workspace: str, timeout: float,
                 quota_waits: int = 12, quota_wait_s: float = 900.0) -> dict:
    for attempt in range(quota_waits + 1):
        rid = post_run(workflow, inputs, workspace)
        log(f"{workflow} → run {rid}" + (f" (attempt {attempt + 1})" if attempt else ""))
        info = wait_for(rid, timeout)
        if info.get("status") == "completed":
            break
        if attempt < quota_waits and rate_limited(rid):
            log(f"rate limited; the work is fine, the account is not. "
                f"Waiting {quota_wait_s / 60:.0f} min, then running {workflow} again.")
            time.sleep(quota_wait_s)
            continue
        die(f"{workflow} run {rid} ended {info.get('status')}: {info.get('error_message')}")
    out = {k: unstr(v) for k, v in (info.get("workflow_output") or {}).items()}
    out["_versions"] = config_versions(workflow)
    out["_run_id"] = rid
    out["_cost_usd"] = info.get("total_cost_usd")
    out["_duration_s"] = info.get("duration_seconds")
    return out


# ------------------------------------------------------------------ standee --

def standee_up(source: Path, as_name: str, ttl: str) -> tuple[str, str]:
    """Stand a dev stack up from `source`; returns (env_name, url)."""
    r = sh(["standee", "up", str(source), "--project", REPO_NAME, "--as", as_name,
            "--tier", "dev", "--gateway", "--ttl", ttl])
    out = r.stdout + r.stderr
    m = re.search(r"^url\s+(https?://\S+)", out, re.M)
    url = m.group(1) if m else ""
    m = re.search(r"^(?:name|env|environment)\s+(\S+)", out, re.M)
    env = m.group(1) if m else f"{REPO_NAME}-dev-{as_name}"[:62]
    if not url:
        r = sh(["standee", "url", env], check=False)
        url = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    if not url:
        die(f"standee up gave no URL for {env}")
    return env, url


# A 502/503/504, or no answer at all, is the app behind the proxy restarting, not a login that
# fails: b061's start on 2026-09-25 met b044's prod deploy and died on one 502. Tried again
# every PREFLIGHT_RESTART_WAIT seconds, PREFLIGHT_RESTART_TRIES times: about a minute.
PREFLIGHT_RESTART_WAIT = 10
PREFLIGHT_RESTART_TRIES = 6


def preflight_login(url: str, emails: tuple[str, ...] = (QA_EMAIL, QA_EMPTY_EMAIL), password: str = "",
                    likely: str = "") -> None:
    """Refuse to spend anything on a stack nobody can sign in to.

    A walker that cannot get past the login page produces a walk about the login page: three of them ran
    on b002 against an environment whose database was empty, cost $0.77, and would have fed a report and
    a bet built on nothing. The credentials are the first thing the walkers use, so they are the first
    thing we check -- one POST, no model, before a run exists. An environment that is up but unusable is
    a harness failure, and a harness failure must look like one.
    """
    endpoint = url.rstrip("/") + "/api/auth/login"
    for email in emails:
        body = json.dumps({"email": email, "password": password or QA_PASSWORD}).encode()
        req = urllib.request.Request(endpoint, data=body, headers={"Content-Type": "application/json"})
        limited = restarting = 0
        while True:
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    if resp.status < 400:
                        break
                    detail = f"HTTP {resp.status}"
            except urllib.error.HTTPError as e:
                # 429 is the endpoint working and rate-limiting us; 502-504 is the app restarting
                # behind the proxy; anything else is a real answer.
                if e.code == 429 and limited < 2:
                    limited += 1
                    time.sleep(20)
                    continue
                if e.code in (502, 503, 504) and restarting < PREFLIGHT_RESTART_TRIES:
                    restarting += 1
                    log(f"preflight: {endpoint} answered HTTP {e.code} (restarting?); again in {PREFLIGHT_RESTART_WAIT} s")
                    time.sleep(PREFLIGHT_RESTART_WAIT)
                    continue
                detail = f"HTTP {e.code}: {(e.read().decode(errors='replace') or '').strip()[:200]}"
            except urllib.error.URLError as e:
                if restarting < PREFLIGHT_RESTART_TRIES:
                    restarting += 1
                    log(f"preflight: no answer from {endpoint} ({e.reason}); again in {PREFLIGHT_RESTART_WAIT} s")
                    time.sleep(PREFLIGHT_RESTART_WAIT)
                    continue
                detail = str(e.reason)
            die(f"{email} cannot sign in at {endpoint} ({detail}). The stack is up but unusable — "
                f"{likely or 'most likely unseeded. Check `standee status` and run `standee seed <env>`'}; "
                f"nothing was dispatched and nothing was spent.")
    log(f"preflight: {', '.join(emails)} can sign in")


def wait_for_url(url: str, timeout: float = 240.0) -> None:
    """Block until the URL answers over https. The gateway issues the
    certificate on the first request, which can take half a minute; the
    first walk of the first run hit that window and reported the product
    unreachable."""
    deadline = time.monotonic() + timeout
    probe = url.rstrip("/") + "/api/health"
    last = ""
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(probe, timeout=10) as resp:
                if resp.status < 500:
                    log(f"{url} is serving ({resp.status})")
                    return
                last = f"HTTP {resp.status}"
        except urllib.error.HTTPError as e:
            if e.code < 500:
                log(f"{url} is serving ({e.code})")
                return
            last = f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = str(getattr(e, "reason", e))
        time.sleep(5)
    die(f"{url} did not come up in {timeout:.0f}s (last: {last})")


# ------------------------------------------------------- the paper account --
#
# A proposal's walkers sign in to the seed's Alpaca paper login (PAPER_EMAIL), so what they meet is a
# real broker: real prices and fills, and a market that is open or shut. The driver reads the same
# account directly -- the market clock, to walk only while it is open; the book, so the personas are
# designed for what the account holds -- with the keys the dev stacks are given. Read-only: nothing
# here places or changes anything, and the keys are never printed.

def paper_keys(account: str = WALK_ACCOUNT) -> dict[str, str]:
    """One of EPD's paper accounts' API headers, from PAPER_KEYS_FILE (the file the dev stacks read)."""
    found: dict[str, str] = {}
    for line in read(PAPER_KEYS_FILE).splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            found[k.strip()] = v.strip().strip("'\"")
    key = found.get(f"ROLLCALL_DEV_ALPACA_API_KEY_{account}", "")
    secret = found.get(f"ROLLCALL_DEV_ALPACA_SECRET_KEY_{account}", "")
    if not (key and secret):
        die(f"no keys for EPD's {account} paper account in {PAPER_KEYS_FILE}: ROLLCALL_DEV_ALPACA_API_KEY_{account} "
            f"and ROLLCALL_DEV_ALPACA_SECRET_KEY_{account}. The walkers trade the {WALK_ACCOUNT} account and a "
            f"bet's checks use the {QA_ACCOUNT} one; the dev stacks read the same file when they are stood up")
    return {"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret}


def alpaca_paper(path: str, account: str = WALK_ACCOUNT):
    """GET `path` from one of EPD's paper accounts' trading API; dies on anything but an answer."""
    req = urllib.request.Request(ALPACA_PAPER_API.rstrip("/") + path, headers=paper_keys(account))
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        refused = (f" -- the keys in {PAPER_KEYS_FILE} were refused. Resetting the paper account makes new "
                   f"ones: they go in that file, and stacks stood up before it still have the old ones"
                   if e.code in (401, 403) else "")
        die(f"Alpaca paper {path}: HTTP {e.code}: {(e.read().decode(errors='replace') or '').strip()[:200]}{refused}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        die(f"Alpaca paper {path}: {getattr(e, 'reason', e)}")


def market_clock() -> dict:
    """Alpaca's clock: is_open, and timestamp / next_open / next_close as ISO times with an offset."""
    return alpaca_paper("/v2/clock")


def when(iso: str) -> dt.datetime:
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))


def local_time(t: dt.datetime) -> str:
    return t.astimezone().strftime("%a %b %d %H:%M %Z")


def market_window() -> tuple[bool, str, dt.datetime]:
    """Whether a round can walk now; why, or why not; and when it next can.

    The paper account takes orders only while the market is open, and a walker who reaches an order
    ticket after the close meets a broker that refuses it -- which is how b017 came to be proposed.
    So a round starts only with MARKET_MIN_LEFT_MIN of the session left. When it cannot start now,
    the next time it can is the next open plus OPEN_DELAY_MIN: the first minutes quote the widest.
    """
    c = market_clock()
    now, opens, closes = when(c["timestamp"]), when(c["next_open"]), when(c["next_close"])
    later = opens + dt.timedelta(minutes=OPEN_DELAY_MIN)
    if not c.get("is_open"):
        return False, f"the market is shut; it opens {local_time(opens)}", later
    left = (closes - now).total_seconds() / 60
    if left < MARKET_MIN_LEFT_MIN:
        return (False, f"the market closes {local_time(closes)}, {left:.0f} min from now: too little for three "
                       f"walks in turn (EPD_MARKET_MIN_LEFT_MIN={MARKET_MIN_LEFT_MIN})", later)
    return True, f"the market is open; it closes {local_time(closes)}", now


def after_close_window() -> tuple[bool, str]:
    """Whether an after-the-close round may walk now, and what its walkers are told about the market.

    The owner, 2026-09-23 evening, asked for walks that night: "theres alot to improve from ux
    perspective". A walker after the close meets last-close prices and a broker that fills nothing,
    which is how b017 came to be proposed; so this round's walkers are told the market is shut and
    place no orders, and its jobs are the ones a person does with the market shut. With the market
    open it is refused: an ordinary round, whose walkers can trade, is the one to run then.
    """
    c = market_clock()
    if c.get("is_open"):
        return False, f"the market is open until {local_time(when(c['next_close']))}: run an ordinary round"
    return True, (f"shut until {local_time(when(c['next_open']))}: prices are the last close, and nothing "
                  f"would fill before then")


# The owner's rule (queue task 5, 2026-09-26): a criterion that can only be read with the market shut
# is marked "(after the close)" in the pitch. QA and the measure leave it while the market is open
# (`waits_for_close`), and the driver measures the bet again after the close, instead of the clause
# coming back unverified (b049's one close seen while shut, b050's shut session line, 2026-09-25).
AFTER_CLOSE_DELAY_MIN = int(os.environ.get("EPD_AFTER_CLOSE_DELAY_MIN", "5"))
AFTER_CLOSE_LOG = LOOP_DIR / "after-close.log"


def market_now() -> str:
    """"open" or "shut" by the broker's clock, which the measure is told; "" when the clock cannot be
    read, and the measure then reads the app's own session line."""
    try:
        return "open" if market_clock().get("is_open") else "shut"
    except SystemExit:  # alpaca_paper dies on a refused or unreachable clock; the measure need not
        return ""


def waits_for_close(out: dict) -> list[str]:
    """The criteria marked "(after the close)" that a measure left because the market was open."""
    return [str(c).strip() for c in as_list(out.get("waits_for_close")) if str(c).strip()]


def after_close_time() -> dt.datetime:
    """When to measure again: AFTER_CLOSE_DELAY_MIN after the session's close (13:05 PT on a full day;
    the clock's next_close covers the early closes), or in two minutes when the market is shut already.
    Without a clock, 13:05 here, today or tomorrow: `after-close` checks the market itself anyway."""
    try:
        c = market_clock()
    except SystemExit:
        c = {}
    if c.get("is_open") and c.get("next_close"):
        return when(c["next_close"]) + dt.timedelta(minutes=AFTER_CLOSE_DELAY_MIN)
    if c:
        return dt.datetime.now(dt.UTC) + dt.timedelta(minutes=2)
    now = dt.datetime.now().astimezone()
    at = now.replace(hour=13, minute=AFTER_CLOSE_DELAY_MIN, second=0, microsecond=0)
    return at if at > now else at + dt.timedelta(days=1)


def arm_after_close(at: dt.datetime) -> None:
    """Run `after-close` at `at` from a transient systemd timer, as arm_proposal arms a round. The unit
    is named for the minute, so a second bet flagged the same day finds the measure armed already.
    Failing to arm is logged, not fatal: the first measure is recorded, and `after-close` can be run
    by hand."""
    unit = f"epd-after-close-{at.astimezone():%Y%m%d-%H%M}"
    argv = [sys.executable, str(Path(__file__).resolve()), "after-close"]
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "AGENT_TOOLS_HOME", "TEMPER_API") or k.startswith("EPD_")}
    cmd = ["systemd-run", "--user", f"--unit={unit}",
           f"--on-calendar={at.astimezone(dt.UTC):%Y-%m-%d %H:%M:%S} UTC", "--timer-property=AccuracySec=1s",
           f"--working-directory={Path.cwd()}",
           f"--property=StandardOutput=append:{AFTER_CLOSE_LOG}", f"--property=StandardError=append:{AFTER_CLOSE_LOG}"]
    cmd += [f"--setenv={k}={v}" for k, v in sorted(env.items())]
    r = subprocess.run(cmd + argv, capture_output=True, text=True)
    err = (r.stderr or r.stdout).strip()
    if r.returncode != 0 and "already" not in err:
        log(f"could not arm the after-close measure for {local_time(at)}: {err[:300]}; "
            f"run `epd_loop.py after-close` after the close")
        return
    log(f"the after-close measure is armed for {local_time(at)} ({unit}.timer; its output goes to {AFTER_CLOSE_LOG})")


def note_waits_for_close(st: dict, out: dict) -> None:
    """Flag a bet whose measure left criteria for the close, and arm the measure after it."""
    waiting = waits_for_close(out)
    if not waiting:
        return
    st["after_close"] = {"due": True, "criteria": waiting,
                         "since": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
    save_state(st)
    log(f"{st['bet_id']}: {len(waiting)} criteria wait for the close; `after-close` measures it again then")
    arm_after_close(after_close_time())


def bets_waiting_for_close() -> list[str]:
    return [d.name for d in sorted(BETS_DIR.glob("b[0-9][0-9][0-9]"))
            if (load_state(d.name).get("after_close") or {}).get("due")]


def bet_window(plan: bool = True) -> tuple[bool, str, dt.datetime]:
    """Whether a bet checked on paper may start now; why, or why not; and when it next can.

    Its first QA comes about BET_LEAD_MIN into the build and its last QA, deploy and measure about
    BET_NEED_MIN, and every one of them wants the market open: the open may be at most BET_LEAD_MIN
    away, and the close must be at least BET_NEED_MIN away. A run that starts with the plan stage
    (``plan``) reaches the build PLAN_MIN later, so both are PLAN_MIN longer.
    """
    lead = BET_LEAD_MIN + (PLAN_MIN if plan else 0)
    need = BET_NEED_MIN + (PLAN_MIN if plan else 0)
    c = market_clock()
    now, opens, closes = when(c["timestamp"]), when(c["next_open"]), when(c["next_close"])
    earliest = opens - dt.timedelta(minutes=lead)
    if c.get("is_open"):
        left = (closes - now).total_seconds() / 60
        if left >= need:
            return True, f"the market is open; it closes {local_time(closes)}", now
        return (False, f"the market closes {local_time(closes)}, {left:.0f} min from now: too little for a "
                       f"{'plan and a ' if plan else ''}build's checks ({need} min: EPD_BET_NEED_MIN={BET_NEED_MIN}"
                       f"{f' + EPD_PLAN_MIN={PLAN_MIN}' if plan else ''})", earliest)
    if now >= earliest:
        return True, f"the market opens {local_time(opens)}, within {lead} min", now
    return False, f"the market is shut; it opens {local_time(opens)}", earliest


# Every EPD agent runs on an opus model, so its slots decide whether a run can start.
MODEL_FAMILY = "opus"


def require_models(what: str) -> None:
    """Die when the server knows every pooled slot for the loop's model is cooled.

    A run started then stops at its first model call: b009 started with every opus slot rate
    limited on 2026-09-24, and its plan step died on "token pool exhausted" (gap 17). The server
    is where the pool learns of each refusal, so it is asked (GET /api/pools); an older server
    that cannot say is not held against the start.
    """
    try:
        with urllib.request.urlopen(f"{API}/api/pools", timeout=30) as resp:
            pools = json.load(resp).get("pools") or []
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        log("the server does not report its token pool (no /api/pools); starting without that check")
        return
    for pool in pools:
        fam = (pool.get("families") or {}).get(MODEL_FAMILY)
        if not fam or fam.get("available") or not fam.get("soonest_reset"):
            continue
        when = lambda iso: local_time(dt.datetime.fromisoformat(iso))  # noqa: E731
        slots = "; ".join(f"{s['label']} until {when(s['cooling_until'])}"
                          for s in fam.get("slots") or [] if s.get("cooling_until"))
        die(f"every {MODEL_FAMILY} slot of {pool.get('provider')} is rate limited ({slots}), so {what} would "
            f"stop at its first model call; nothing was started. The first slot is back at "
            f"{when(fam['soonest_reset'])}")


def ready_to_start(bet_id: str) -> None:
    """Every check a bet's run must pass before anything is changed for it: its window, prod's paper
    login and the model pool. Before pick_bet, so a start refused here keeps its place in the Queue
    (gap 19: b061's preflight met a 502 after pick_bet had already taken its line)."""
    require_bet_window(bet_id)
    require_prod_paper_login(bet_id)
    require_models(f"{bet_id}'s run")


def require_bet_window(bet_id: str, plan: bool = True) -> None:
    """Die unless a bet checked on paper may start now (EPD_ANY_TIME=1 skips this). ``plan``: the run
    starts with the plan stage (a new run, or a resume at `tasks`)."""
    if ANY_TIME or not qa_on_paper(bet_id):
        return
    ok, why, at = bet_window(plan)
    if not ok:
        die(f"{bet_id} is checked on the {QA_ACCOUNT} paper account, and {why}: start it from "
            f"{local_time(at)} (EPD_ANY_TIME=1 starts it now anyway)")


def paper_login_on(env: str, url: str, account: str) -> None:
    """Put a dev stack's alpaca@ login on one of EPD's paper accounts. The seed signs it in to the
    machine's shared account (the unsuffixed pair); the stack also has EPD's pairs, from the same file,
    so the keys are set from inside it. RollCall keeps a login's broker for the life of its process,
    so the server restarts after."""
    r = sh(["standee", "exec", env, "rollcall", "sh", "-c",
            PAPER_REKEY_SCRIPT.format(account=account, email=PAPER_EMAIL)], check=False)
    if r.returncode != 0:
        die(f"could not put {PAPER_EMAIL} on {env} on the {account} paper account (exit {r.returncode}): "
            f"{((r.stdout or '') + (r.stderr or '')).strip()[-300:]}")
    sh(["standee", "restart", env, "rollcall"])
    wait_for_url(url)


def contract_name(symbol: str) -> str:
    """An OCC option symbol as a person says it (F261023C00012500: 'F Oct 23 2026 $12.50 call');
    anything else as it is."""
    m = re.fullmatch(r"([A-Z.]{1,6})(\d{2})(\d{2})(\d{2})([CP])(\d{8})", symbol or "")
    if not m:
        return symbol
    root, yy, mm, dd, cp, strike = m.groups()
    day = dt.date(2000 + int(yy), int(mm), int(dd))
    return f"{root} {day:%b} {day.day} {day.year} ${int(strike) / 1000:.2f} {'call' if cp == 'C' else 'put'}"


def paper_account_state(account: str = WALK_ACCOUNT) -> str:
    """What the paper account holds as the round starts, in a few lines. The personas design jobs for
    this book (a covered call needs a position the account has), and the report writer can tell a
    figure a walker read from the one the account had."""
    def money(v) -> str:
        return f"${float(v or 0):,.2f}"

    a = alpaca_paper("/v2/account", account)
    lines = [f"Cash {money(a.get('cash'))}; equity {money(a.get('equity'))}; buying power "
             f"{money(a.get('buying_power'))}; options buying power {money(a.get('options_buying_power'))}; "
             f"options level {a.get('options_trading_level', '?')}."]
    positions = alpaca_paper("/v2/positions", account) or []
    lines.append("Positions:" if positions else "Positions: none.")
    for p in positions:
        qty = abs(float(p.get("qty") or 0))
        if p.get("asset_class") == "us_option":
            unit = "contract" if qty == 1 else "contracts"
        else:
            unit = "share" if qty == 1 else "shares"
        lines.append(f"- {contract_name(p.get('symbol', ''))}: {qty:g} {unit} {p.get('side', '')}, "
                     f"average {money(p.get('avg_entry_price'))}, now {money(p.get('current_price'))}")
    orders = alpaca_paper("/v2/orders?status=open&nested=true&limit=50", account) or []
    lines.append("Open orders:" if orders else "Open orders: none.")
    for o in orders:
        legs = o.get("legs") or [o]
        what = " / ".join(" ".join(str(x) for x in (leg.get("side"), leg.get("ratio_qty") or leg.get("qty"),
                                                    contract_name(leg.get("symbol", ""))) if x)
                          for leg in legs)
        price = f", limit {money(o['limit_price'])}" if o.get("limit_price") else ""
        lines.append(f"- {what}{price} ({o.get('status', '')})")
    return "\n".join(lines)


def standee_down(env: str) -> bool:
    """Take a stack down with its volumes and built images. True when it is gone: taken down now, or
    there was no such environment. False, said in the log, when standee left some of it.

    standee exits 1 both for "no environment named ..." (already gone, fine) and for a teardown it
    could not finish: a volume still attached, a refusal, a partial cleanup (ops queue #64's contract
    keeps that phrase out of every such failure). Only the second is a leftover. The callers carry on
    (what they record does not depend on the stack), so this says it loudly instead of stopping them.
    """
    r = sh(["standee", "down", env, "--volumes", "--images"], check=False)
    if r.returncode == 0 or "no environment named" in f"{r.stdout}\n{r.stderr}".lower():
        return True
    log(f"note: LEFTOVER: `standee down {env} --volumes --images` exited {r.returncode}, so some of the "
        f"stack or its volumes may still be there; see `standee doctor`, then run it again")
    return False


def ensure_qa_password() -> str:
    """The live QA account's password: generated once, kept in prod's env file.

    The dev password is public knowledge — it is written in the seed module —
    and the live server is on the open internet, so the seed refuses the default
    there. The loop makes one secret instead, stores it where only the owner and
    the container can read it, and never prints it.

    The file holds the live server's keys, so it is only ever added to, never made here: a
    missing one means the live data is not where this looks, and a new one would hide that.
    """
    if not os.environ.get("EPD_PROD_ENV_FILE"):
        use_live_home()
    try:
        text = PROD_ENV_FILE.read_text()
    except (FileNotFoundError, NotADirectoryError):
        die(f"RollCall's live settings file {PROD_ENV_FILE} is missing; it is never made here, nothing was changed",
            DEPLOY_STOPPED)
    for line in text.splitlines():
        if line.startswith("ROLLCALL_QA_PASSWORD="):
            return line.split("=", 1)[1].strip()
    import secrets
    pw = secrets.token_urlsafe(24)
    # no O_CREAT: gone since it was read is an error here, not a new file
    with os.fdopen(os.open(PROD_ENV_FILE, os.O_WRONLY | os.O_APPEND), "a") as f:
        if text and not text.endswith("\n"):
            f.write("\n")
        f.write("# The QA tenant's login on the live server (paper adapters only; see tenancy/seed.py).\n")
        f.write(f"ROLLCALL_QA_PASSWORD={pw}\n")
    os.chmod(PROD_ENV_FILE, 0o600)
    log(f"generated the live QA password into {PROD_ENV_FILE} (not shown)")
    return pw


def ensure_qa_on_prod() -> bool:
    """Create or refresh the QA tenant on the live server.

    Paper by construction: the seed refuses any config that could reach a
    broker, on every server. The password comes from the container's own
    environment, so it never appears in a command line.
    """
    r = sh(["docker", "exec", PROD_CONTAINER, "rollcall", "qa", "ensure", "--live"], check=False)
    if r.returncode != 0:
        msg = (f"ensure_qa_on_prod: could not seed the QA tenant on {PROD_ENV} "
               f"(exit {r.returncode}): {_last_line(r.stderr or r.stdout)}")
        log(f"could not seed the QA tenant on prod — measure will do signed-in checks on the branch stack ({msg})")
        tell_rollcall(msg)
        return False
    return True


# --------------------------------------------------------------------- github --
#
# The GitHub side of shipping is four HTTP calls, so it is four HTTP calls: no
# `gh` binary on the PATH, no login state on this host, nothing to break when
# systemd hands the unit a minimal environment (which it did, on the first
# run). The credential is the one the github MCP server uses, resolved by the
# same contract it publishes (agent-tools lib/github-mcp.mjs): identity to
# token, first hit wins. `gh auth token` is the one source deliberately left
# out -- borrowing gh's login would be the same dependency wearing a hat.

GH_IDENTITY = os.environ.get("EPD_GH_IDENTITY", "epd-loop")
AGENT_TOOLS_HOME = Path(os.environ.get("AGENT_TOOLS_HOME", Path.home() / ".config" / "agent-tools"))


def github_token() -> str:
    ident = GH_IDENTITY
    env_key = "GITHUB_TOKEN_" + re.sub(r"[^A-Z0-9]", "_", ident.upper())
    if os.environ.get(env_key, "").strip():
        return os.environ[env_key].strip()
    token_file = AGENT_TOOLS_HOME / "github" / "identities" / ident / "token"
    if token_file.exists():
        return token_file.read_text().strip()
    die(f"no GitHub credential for identity {ident!r}. Put a token in {token_file} "
        f"(chmod 600) or set {env_key}. This is the same identity the github MCP server "
        f"resolves, so one file serves both.")
    raise AssertionError("unreachable")


def github(method: str, path: str, body: dict | None = None, allow: tuple[int, ...] = ()):
    """One GitHub REST call. Returns the parsed body (a dict, or a list for the
    list endpoints). A status in `allow` comes back as {"_status", "_error"}
    instead of killing the run -- that is how "the PR already exists" is a
    fact to act on rather than a failure."""
    req = urllib.request.Request(
        f"https://api.github.com{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {github_token()}",
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "Content-Type": "application/json",
                 "User-Agent": "epd-loop"},
    )
    log(f"$ github {method} {path}")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:600]
        if e.code in allow:
            return {"_status": e.code, "_error": detail}
        die(f"github {method} {path} → {e.code}: {detail}")
        raise AssertionError("unreachable") from e


def open_or_find_pr(branch: str, title: str, body: str) -> dict:
    """The PR for this branch, creating it if it is not there yet. A re-run of
    ship must not fail because the first attempt already got this far."""
    owner, repo = GH_REPO.split("/", 1)
    pr = github("POST", f"/repos/{owner}/{repo}/pulls",
                {"title": title, "body": body, "head": branch, "base": BASE_BRANCH},
                allow=(422,))
    if "_error" not in pr:
        return pr
    log(f"a PR for {branch} exists already; using it")
    existing = github("GET", f"/repos/{owner}/{repo}/pulls?head={owner}:{branch}&state=open")
    if isinstance(existing, list) and existing:
        return existing[0]
    die(f"POST /pulls refused ({pr['_error'][:200]}) and no open PR for {branch} was found")
    raise AssertionError("unreachable")


# ----------------------------------------------------------------- screenshots --
#
# A change the QA browser could see is shown on the pull request, not only
# described. The verify agent screenshots each page the change is on, into the
# browser's output directory (docker-compose.yml bind-mounts it under the
# workspaces tree, so the files are on this side of the wall); ship moves them
# into the bet directory, puts them on an orphan branch of the product repo and
# embeds them in the PR body. An orphan branch rather than the PR branch, so the
# product's history never carries the pipeline's pictures; the links pin the
# commit sha, so a later bet's upload cannot move an older PR's images.

BROWSER_OUTPUT = WORKSPACES / "browser-output"
SHOTS_BRANCH = os.environ.get("EPD_SHOTS_BRANCH", "epd-screenshots")
SHOT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.png$")


def as_list(value) -> list:
    """A list an agent produced, whether it arrived as one or as its JSON text; anything else is []."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return value if isinstance(value, list) else []


def collect_screenshots(bdir: Path, prefix: str, listed) -> list[dict]:
    """The verify run's screenshots, moved into ``<bet>/screenshots/``: [{page, shows, file, path}].

    The files are the truth -- whatever the browser wrote under the prefix the agent was told to use
    -- and the agent's own list adds a caption to each. A model-written name is only ever a basename
    looked up in the output directory, never a path. Moving (not copying) makes a re-run of ship see
    the same set: the bet directory is the durable record, the output directory is scratch.

    The list is the last verify round's, and so is the set that goes on the PR: a build sent back
    and fixed is judged again on the new commit, and the pictures of the commit being shipped are
    the ones the owner should see. A file on disk the last round did not list is an earlier round's
    (the browser names a page's picture the same way each round, so a page the later round shot
    again is already replaced) and is kept under ``earlier/`` for the record, off the PR. With no
    list at all -- an older verify, or one whose reply lost it -- every file counts, captioned by
    its name.
    """
    dest = bdir / "screenshots"
    if prefix and BROWSER_OUTPUT.is_dir():
        for src in sorted(BROWSER_OUTPUT.glob(f"{prefix}-*.png")):
            if src.is_file() and src.stat().st_size > 0 and SHOT_NAME.match(src.name):
                dest.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dest / src.name))
    if not dest.is_dir():
        return []
    captions: dict[str, dict] = {}
    for item in as_list(listed):
        if isinstance(item, dict) and item.get("file"):
            captions[Path(str(item["file"])).name] = item
    out = []
    for p in sorted(dest.glob("*.png")):
        if captions and p.name not in captions:
            earlier = dest / "earlier"
            earlier.mkdir(exist_ok=True)
            shutil.move(str(p), str(earlier / p.name))
            log(f"   screenshot {p.name} is from an earlier round; kept under earlier/, not on the PR")
            continue
        cap = captions.get(p.name, {})
        stem = p.name[len(prefix) + 1:-4] if prefix and p.name.startswith(prefix + "-") else p.stem
        out.append({"page": str(cap.get("page") or stem.replace("-", " ")).strip(),
                    "shows": str(cap.get("shows") or "").strip(), "file": p.name, "path": str(p)})
    return out


def same_value_of(bdir: Path) -> list:
    """The plan's figures that show on more than one screen (tasks.json `same_value`, queue task 7):
    each figure or verdict the bet changes, with every screen that shows it. QA compares those
    screens on the build, and the measure on prod. [] for a plan without the list."""
    try:
        got = json.loads(read(bdir / "tasks.json") or "{}").get("same_value")
    except (ValueError, AttributeError):
        return []
    return [f for f in got if isinstance(f, dict)] if isinstance(got, list) else []


def same_value_inputs(bdir: Path) -> dict:
    """The build's same-value inputs: the plan's list, and production as the before side (qa@, read
    only), where QA reads the same screens when the build's disagree. Nothing when the list is empty."""
    listed = same_value_of(bdir)
    if not listed:
        return {}
    return {"same_value": listed, "before_url": PROD_URL, "before_email": QA_EMAIL,
            "before_password": ensure_qa_password()}


# How each criterion's state is reached (queue task 11, "why most bets ship as iterate"). On 33 of the
# 37 bets that came back iterate, the live check could not reach a criterion's state, so it was vacuous
# (~/epd-autopilot/iterate/buckets.md, cause 2): a failure nobody can make happen on production, a book
# no login held, a market open while the check ran shut. The plan now names each criterion's route on
# the build's dev stack and on production (plan v8, `criteria_reach`), or says "build only" where
# production cannot show the state at all; QA walks the build routes and the measure the live ones. A
# build-only criterion QA met counts as covered instead of vacuous, and the driver holds the measure to
# the plan: build_covered_ok.
def criteria_reach_of(bdir: Path) -> list:
    """The plan's route to each numbered criterion's state (tasks.json `criteria_reach`):
    [{criterion, state, build, live}], `live` reading "build only: <why>" where production cannot show
    the state. [] for a plan without the list."""
    try:
        got = json.loads(read(bdir / "tasks.json") or "{}").get("criteria_reach")
    except (ValueError, AttributeError):
        return []
    return [r for r in got if isinstance(r, dict)] if isinstance(got, list) else []


def criterion_no(raw) -> int | None:
    """A criterion's number from 3, "3" or "criterion 3"; None when there is none."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    m = re.search(r"\d+", str(raw or ""))
    return int(m.group()) if m else None


def build_only(reach: list) -> set[int]:
    """The criteria whose state the plan says production cannot show (`live` starts "build only")."""
    out = set()
    for r in as_list(reach):
        n = criterion_no(r.get("criterion")) if isinstance(r, dict) else None
        if n is not None and str(r.get("live") or "").strip().lower().startswith("build only"):
            out.add(n)
    return out


def build_covered_ok(out: dict, reach: list, unproven=None, walked=None) -> tuple[list, list]:
    """Split the measure's `build_covered` into what the loop accepts and what it refuses.

    A criterion counts as covered by the build's QA, rather than vacuous on production, only when the
    plan said production cannot show its state (build only), QA's walk of the build was there to read
    (`walked`), the build shipped no clause unproven (`unproven`: the gate's accepted_unreachable), and
    the measure quoted QA's evidence. Anything else it called covered was not seen anywhere, so it is
    vacuous: the measure's own rule, held here because the ledger is what the next bet inherits.
    """
    shipped_unproven = [u for u in as_list(unproven) if str(u).strip()]
    allowed = build_only(reach) if as_list(walked) and not shipped_unproven else set()
    ok, refused = [], []
    for c in as_list(out.get("build_covered")):
        n = criterion_no(c.get("criterion")) if isinstance(c, dict) else criterion_no(c)
        quoted = isinstance(c, dict) and bool(str(c.get("qa_evidence") or "").strip())
        (ok if n is not None and n in allowed and quoted else refused).append(c)
    return ok, refused


def criteria_reach_inputs(bdir: Path) -> dict:
    """The build's input: the plan's route to each criterion's state; nothing when the plan has none."""
    listed = criteria_reach_of(bdir)
    return {"criteria_reach": listed} if listed else {}


def same_value_md(noted) -> str:
    """The PR-body section for figures that read differently on two screens without this build having
    caused it (the gate's `same_value_noted`); "" when there are none."""
    rows = [str(n).strip() for n in as_list(noted) if str(n).strip()]
    if not rows:
        return ""
    return "\n".join(["## Same figure, different screens", "",
                      "QA found these figures reading differently on two screens. This change did not "
                      "cause them, so they did not stop it; they are yours to judge:", ""]
                     + [f"- {r}" for r in rows]) + "\n"


def threshold_walk_md(checks) -> str:
    """The PR-body section for QA's clause-by-clause walk of the threshold ("" when there is none)."""
    rows = [c for c in as_list(checks) if isinstance(c, dict) and c.get("clause")]
    if not rows:
        return ""
    mark = {"met": "✓", "unmet": "✗", "unverified": "?", "waits_for_close": "⏳"}
    lines = ["## What QA checked", "", "Each promise this bet made, and whether QA saw it happen:", ""]
    for c in rows:
        status = str(c.get("status") or "").strip().lower()
        evidence = str(c.get("evidence") or "").strip()
        # The mark says it; repeating the word after it ("✓ **met** — …") is the same thing twice.
        # "unverified" is the exception: it is not a worse ✓ but a different thing, and it reads as
        # a pass to anyone skimming the column of marks.
        tail = (" (nothing in the app reached this)" if status == "unverified" else
                " (needs the market shut: measured on the live build after the close)"
                if status == "waits_for_close" else "")
        lines.append(f"- {mark.get(status, '?')} {str(c['clause']).strip()}{tail}"
                     + (f"  \n  {evidence}" if evidence else ""))
    unverified = [c for c in rows if str(c.get("status") or "").strip().lower() == "unverified"]
    if unverified:
        lines += ["", f"Nothing in the app reached {len(unverified)} of these, so QA could not say either "
                      "way. Those are yours to judge."]
    return "\n".join(lines) + "\n"


def publish_screenshots(bet_id: str, shots: list[dict]) -> str:
    """Commit the screenshots to the repo's screenshot branch; return the PR-body section ("" if none).

    Four to six REST calls through the Git Data API: blobs, a tree on top of the branch's tree (or a
    fresh one), a commit, the ref. The first upload creates the branch as a root commit -- nothing of
    the product's history behind it. Image links are ``blob/<sha>/...?raw=true``, which GitHub serves
    to anyone who can see the repository, private or not.
    """
    if not shots:
        return ""
    owner, repo = GH_REPO.split("/", 1)
    base = f"/repos/{owner}/{repo}"
    ref = github("GET", f"{base}/git/ref/heads/{SHOTS_BRANCH}", allow=(404,))
    parent = None if "_error" in ref else ref["object"]["sha"]
    entries = []
    for s in shots:
        blob = github("POST", f"{base}/git/blobs",
                      {"content": base64.b64encode(Path(s["path"]).read_bytes()).decode(), "encoding": "base64"})
        entries.append({"path": f"{bet_id}/{s['file']}", "mode": "100644", "type": "blob", "sha": blob["sha"]})
    tree_body: dict = {"tree": entries}
    if parent:
        tree_body["base_tree"] = github("GET", f"{base}/git/commits/{parent}")["tree"]["sha"]
    tree = github("POST", f"{base}/git/trees", tree_body)
    commit = github("POST", f"{base}/git/commits",
                    {"message": f"{bet_id}: {len(shots)} screenshot(s) from the QA browser",
                     "tree": tree["sha"], "parents": [parent] if parent else []})
    sha = commit["sha"]
    if parent:
        github("PATCH", f"{base}/git/refs/heads/{SHOTS_BRANCH}", {"sha": sha, "force": False})
    else:
        github("POST", f"{base}/git/refs", {"ref": f"refs/heads/{SHOTS_BRANCH}", "sha": sha})
    lines = ["## Screenshots", "",
             f"What the QA browser saw on this branch's dev stack (`{SHOTS_BRANCH}` @ {sha[:7]}).", ""]
    for s in shots:
        url = f"https://github.com/{owner}/{repo}/blob/{sha}/{bet_id}/{s['file']}?raw=true"
        caption = s["page"] + (f" — {s['shows']}" if s.get("shows") else "")
        lines += [f"**{caption}**", "", f"![{s['page']}]({url})", ""]
    log(f"screenshots: {len(shots)} on {SHOTS_BRANCH} @ {sha[:7]}")
    return "\n".join(lines)


def trust_main_clone() -> None:
    """Let this user's git read the pipeline's clone, which the container owns.

    `safe.directory` is *protected* configuration: git reads it from the
    system and global files only, and ignores it from `-c` on the command
    line and from the repository's own config -- silently, which is how the
    first ship died with "detected dubious ownership" despite passing
    `-c safe.directory=*`. So the entry goes in the global file, once, for
    this one path: our own clone, written by our own container.
    """
    have = subprocess.run(["git", "config", "--global", "--get-all", "safe.directory"],
                          text=True, capture_output=True).stdout.split("\n")
    # Both: the working tree for ordinary commands, and the gitdir itself,
    # which is what git resolves to when the clone is used as a remote.
    for want in (str(MAIN_CLONE), str(MAIN_CLONE / ".git")):
        if want in have:
            continue
        sh(["git", "config", "--global", "--add", "safe.directory", want])
        log(f"trusted {want} in ~/.gitconfig (the pipeline's clone, owned by the container's user)")


# ---------------------------------------------------------------- releases --
#
# deploy_prod() is the one way a commit goes live, and it undoes itself. In order: refuse an
# older commit over a newer one (the order guard; an undo may go back) and the commit already
# live; back the database up; `standee up` the checkout with GIT_SHA set (again, after a pause,
# when the image pull or build failed on the registry or the network, or another standee
# command held standee's lock); check the live database is still the one mounted; check the
# code that started is the commit shipped (the live-code check: labels, /api/health's commit);
# wait for the URL; migrate the database (`alembic upgrade head` inside the new container,
# which until 2026-10-29 somebody had to remember to run by hand); check the release is
# healthy; tag it prod/<UTC yyyymmdd-hhmm> on origin, the durable record of what ran when.
#
# A forward release given a candidate gate (rollcall_cd_deploy's, Shine e645366 Fix 3) builds the
# image once instead, before anything is changed: after the order guard, the tier-prod compose
# model builds it at the commit under a tag of its own (CANDIDATE_TAG), its id is read and checked
# to say it was built at the commit, and the gate runs on that id. A build failure, a mismatch, a
# block or a cannot-judge stops with DEPLOY_STOPPED, prod untouched. Past the gate the backup is
# taken, standee_put_image.py keeps what runs as standee's rollback and points the environment's
# tag at that id, and `standee up --no-build` starts it: the live container must then run exactly
# that id (not a rebuild), or the release is undone like any other failed step.
# When a step after the first change fails, it puts the release before back by itself: the
# database put back from the attempt's pre-start copy when the new code started and the write
# fence holds (ops #827), the previous images back with `standee rollback`, the result checked, and the run
# dies saying what failed and what state prod is in. A put-back is not tagged: no new
# release went live.

#: Seconds to wait before each new try of a `standee up` that failed on the registry or the network:
#: the same three waits as a bet's deploy (configs/epd/agents/task_deploy.yaml, version 4).
UP_RETRY_WAITS = (20, 40, 80)

#: What a failed pull or build says when the registry or the network was at fault: the same list as
#: a bet's deploy (task_deploy.yaml's TRANSIENT). 2026-10-26: Docker Hub's TLS handshake timed out
#: on node:22-alpine's metadata during a release; standee put the running images back by itself,
#: and the same `standee up` passed when it was run again by hand. Any other failure (a broken
#: build, a stack that never got healthy) is not tried again: the same commit would fail the same way.
TRANSIENT_UP_ERRORS = re.compile(
    r"TLS handshake timeout|i/o timeout|connection reset by peer|connection refused|no such host|"
    r"temporary failure in name resolution|toomanyrequests|too many requests|service unavailable|"
    r"bad gateway|gateway time-?out|unexpected EOF|request canceled|failed to resolve source metadata|"
    r"failed to do request|context deadline exceeded", re.IGNORECASE)

#: What a standee command says when it gave up waiting (60 s, standee's lock.py) for standee's host lock,
#: held by another standee command: the nightly `standee backup --all` holds it for minutes, `standee up`
#: for a whole build. Nothing was changed by that command. The pre-up backup and `standee up` are tried
#: again after STANDEE_LOCK_PAUSE seconds, until STANDEE_LOCK_LIMIT seconds have gone by since the first
#: try; then the release is called off with DEPLOY_BUSY, prod as it was. No other step waits for it: the
#: backup before a migration runs while the new code already serves the old database.
STANDEE_LOCK_BUSY = "another standee command holds the lock"
STANDEE_LOCK_PAUSE, STANDEE_LOCK_LIMIT = 30, 20 * 60

#: /api/health is asked up to HEALTH_TRIES times, HEALTH_PAUSE seconds apart, before a release (or
#: the release put back after an undo) is called unhealthy: a proxy can blink once.
HEALTH_TRIES, HEALTH_PAUSE = 18, 5


class ReleaseFailed(RuntimeError):
    """One step of a production release failed; deploy_prod undoes the release and says why."""


class StandeeLockBusy(RuntimeError):
    """standee's lock stayed taken for STANDEE_LOCK_LIMIT: the step that wanted it changed nothing."""


def clock_seconds() -> float:
    """A clock for the standee lock's waits (time.monotonic; a fake one in the tests)."""
    return time.monotonic()


def release_time() -> dt.datetime:
    """Now, in UTC: when a release went live, for its tag (a fixed time in the tests)."""
    return dt.datetime.now(dt.UTC)


def standee_lock_busy(r: subprocess.CompletedProcess) -> bool:
    """Whether a failed standee command failed only because another standee command held the lock."""
    return r.returncode != 0 and STANDEE_LOCK_BUSY in f"{r.stdout}\n{r.stderr}"


def wait_for_standee_lock(what: str, deadline: float, r: subprocess.CompletedProcess) -> None:
    """Pause STANDEE_LOCK_PAUSE before `what` is tried again; StandeeLockBusy once that would pass `deadline`."""
    if clock_seconds() + STANDEE_LOCK_PAUSE > deadline:
        raise StandeeLockBusy(f"{what}: standee's lock stayed taken by another standee command for "
                              f"{STANDEE_LOCK_LIMIT // 60} min ({_last_line(r.stderr or r.stdout)})")
    log(f"{what}: another standee command holds standee's lock; trying again in {STANDEE_LOCK_PAUSE}s")
    time.sleep(STANDEE_LOCK_PAUSE)


def _last_line(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:300] if lines else "(no output)"


def _short_image(image: str) -> str:
    return image.split(":")[-1][:12]


def prod_image() -> str:
    """The image the live container runs now ('' when there is no such container)."""
    r = sh(["docker", "inspect", PROD_CONTAINER, "--format", "{{.Image}}"], check=False)
    return r.stdout.strip() if r.returncode == 0 else ""


def transient_up_error(output: str) -> str:
    """The registry or network failure a failed `standee up` reports ('' when it reports none): the
    last one named, because a Go error chain ends with its root cause ("...: failed to do request:
    ...: net/http: TLS handshake timeout")."""
    found = TRANSIENT_UP_ERRORS.findall(output)
    return found[-1] if found else ""


def up_prod(ref: str) -> None:
    """`standee up` the checkout as the live product, built with GIT_SHA=`ref` (deploy/Dockerfile puts it
    in the image as ROLLCALL_COMMIT and the org.opencontainers.image.revision label); tried again after
    a pause when the pull or the build failed on the registry or the network. Raises ReleaseFailed when
    it did not go up, StandeeLockBusy when standee's lock stayed taken (then it never started).

    When compose fails, `standee up --wait` puts the images that ran before back by itself, so a
    new try starts from the release before. When that put-back failed too ("rollback failed
    too"), there is nothing sound to build on: the release is undone instead.
    """
    tries = len(UP_RETRY_WAITS) + 1
    cmd = ["standee", "up", str(REPO_CHECKOUT), "--tier", "prod", "--host-port", PROD_HOST_PORT, "--wait"]
    # Any other PROD_ENV (a rehearsal) gets its own environment by name. Never `--name` for the live
    # one: a named environment's gateway hostname is its name (rollcall-prod.<zone>), not rollcall.<zone>.
    if PROD_ENV != f"{REPO_NAME}-prod":
        cmd += ["--name", PROD_ENV]
    # standee hands its own environment to compose, which fills deploy/compose.yaml's ${GIT_SHA:-unknown}
    env = {**os.environ, "GIT_SHA": ref}
    lock_deadline = clock_seconds() + STANDEE_LOCK_LIMIT
    n = 1
    while True:
        r = sh(cmd, check=False, env=env)
        if r.returncode == 0:
            return
        if standee_lock_busy(r):  # standee never started: not one of the tries below
            wait_for_standee_lock("`standee up`", lock_deadline, r)
            continue
        out = f"{r.stdout}\n{r.stderr}"
        cause = transient_up_error(out)
        if not cause or n == tries or "rollback failed too" in out.lower():
            raise ReleaseFailed(f"`standee up` exited {r.returncode}"
                                + (f" on try {n} of {tries} (registry or network: {cause})" if cause else "")
                                + f": {_last_line(r.stderr or r.stdout)}")
        pause = UP_RETRY_WAITS[n - 1]
        log(f"`standee up` failed on a registry or network error ({cause}); "
            f"trying again in {pause}s (try {n + 1} of {tries})")
        time.sleep(pause)
        n += 1


def backup_before_release() -> None:
    """The release's restore point, `standee backup --label deploy`, before anything is changed: kept by
    count apart from the nightly rotation. Waits out another standee command's lock (StandeeLockBusy
    after STANDEE_LOCK_LIMIT); any other failure dies here, nothing changed."""
    deadline = clock_seconds() + STANDEE_LOCK_LIMIT
    cmd = ["standee", "backup", PROD_ENV, "--label", "deploy"]
    while True:
        r = sh(cmd, check=False)
        if r.returncode == 0:
            return
        if not standee_lock_busy(r):
            die(f"command failed ({r.returncode}): {' '.join(cmd)}")
        wait_for_standee_lock("the backup before the release", deadline, r)


# ---- one candidate image: built once, gated, then put up as it is (Shine e645366 Fix 3) ---------------

#: The tag a release's candidate image is built under: each build moves it, so old candidates do not pile up;
#: everything after the build goes by the image's id, which no later build or tag can change.
CANDIDATE_TAG = os.environ.get("EPD_CANDIDATE_TAG", f"{REPO_NAME}:{PROD_ENV}-candidate")
#: Run by standee's own interpreter: keeps what runs as standee's rollback, then points the env's tag at an id.
PUT_IMAGE_SCRIPT = Path(__file__).resolve().parent / "standee_put_image.py"
#: standee_put_image.py's exit code when standee's record does not say the live container runs what it runs.
PUT_IMAGE_REFUSED = 3
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")


class CandidateStopped(RuntimeError):
    """The candidate did not build, is not the commit, or its gate did not pass: stopped before prod."""


def prod_compose_spec() -> tuple[list[str], str]:
    """(the compose files REPO_CHECKOUT's standee.yaml names for tier prod, its front-door service, the one
    built). ValueError saying what is missing."""
    import yaml  # the host's python3 has it; only a release needs it

    try:
        spec = yaml.safe_load((REPO_CHECKOUT / "standee.yaml").read_text()) or {}
    except (OSError, yaml.YAMLError) as e:
        raise ValueError(f"could not read {REPO_CHECKOUT / 'standee.yaml'}: {e}") from e
    tier = ((spec.get("tiers") or {}).get("prod") or {})
    files = tier.get("compose") or spec.get("compose") or []
    if isinstance(files, str):
        files = [files]
    if not files:
        raise ValueError(f"{REPO_CHECKOUT / 'standee.yaml'} names no compose file for tier prod")
    service = str(((spec.get("expose") or {}).get("service")) or "")
    return [str(f) for f in files], service


def candidate_identity(ref: str) -> str:
    """The id of the image CANDIDATE_TAG names now, which must say it was built at `ref` (its revision label
    and ROLLCALL_COMMIT, both from GIT_SHA in deploy/Dockerfile). CandidateStopped otherwise."""
    r = sh(["docker", "image", "inspect", CANDIDATE_TAG, "--format",
            "{{.Id}}\n{{json .Config.Labels}}\n{{json .Config.Env}}"], check=False)  # JSON holds no raw newline
    if r.returncode != 0:
        raise CandidateStopped(f"the candidate {CANDIDATE_TAG} is not there after its build: {_last_line(r.stderr)}")
    try:
        image_id, labels_json, env_json = r.stdout.strip().split("\n")
        labels = json.loads(labels_json) or {}
        env = dict(e.split("=", 1) for e in (json.loads(env_json) or []) if "=" in e)
    except ValueError as e:
        raise CandidateStopped(f"could not read the candidate {CANDIDATE_TAG}: {e}") from e
    if not IMAGE_ID.fullmatch(image_id):
        raise CandidateStopped(f"the candidate {CANDIDATE_TAG} has no image id ({image_id[:80]!r})")
    said = {REVISION_LABEL: labels.get(REVISION_LABEL, ""), "ROLLCALL_COMMIT": env.get("ROLLCALL_COMMIT", "")}
    wrong = [f"{k} {v or 'missing'}" for k, v in said.items() if v != ref]
    if wrong:
        raise CandidateStopped(f"the candidate {image_id[:19]} says {', '.join(wrong)}, not {ref}")
    return image_id


def build_candidate(ref: str) -> str:
    """Build the image for `ref` once, from REPO_CHECKOUT with tier prod's compose model (the build standee's
    `up` would run: same files, same project, GIT_SHA=`ref`), under CANDIDATE_TAG: nothing that runs, and no
    tag standee starts or rolls back to, is touched. Tried again after a pause on a registry or network error,
    like `standee up`. Its id, checked by candidate_identity; CandidateStopped when it did not build."""
    try:
        files, service = prod_compose_spec()
    except ValueError as e:
        raise CandidateStopped(str(e)) from e
    if not service:
        raise CandidateStopped(f"{REPO_CHECKOUT / 'standee.yaml'} names no front-door service to build")
    with tempfile.TemporaryDirectory(prefix="epd-candidate-") as tmp:
        override = Path(tmp) / "candidate.yaml"  # outside the checkout, which stays clean; JSON is YAML
        override.write_text(json.dumps({"services": {service: {"image": CANDIDATE_TAG}}}) + "\n")
        cmd = ["docker", "compose", "--project-directory", str(REPO_CHECKOUT), "-p", PROD_ENV]
        for f in files:
            cmd += ["-f", str(REPO_CHECKOUT / f)]
        cmd += ["-f", str(override), "build", service]
        env = {**os.environ, "GIT_SHA": ref}
        tries, n = len(UP_RETRY_WAITS) + 1, 1
        while True:
            r = sh(cmd, check=False, env=env)
            if r.returncode == 0:
                break
            cause = transient_up_error(f"{r.stdout}\n{r.stderr}")
            if not cause or n == tries:
                raise CandidateStopped(f"building the candidate exited {r.returncode}"
                                       + (f" on try {n} of {tries} (registry or network: {cause})" if cause else "")
                                       + f": {_last_line(r.stderr or r.stdout)}")
            pause = UP_RETRY_WAITS[n - 1]
            log(f"building the candidate failed on a registry or network error ({cause}); "
                f"trying again in {pause}s (try {n + 1} of {tries})")
            time.sleep(pause)
            n += 1
    return candidate_identity(ref)


def prepare_candidate(ref: str, gate) -> str:
    """The one candidate for `ref`: built, proved to be `ref`, and passed by `gate(ref, image_id)` (None when it
    passed, else why not). Its id. Dies DEPLOY_STOPPED, nothing changed, on any failure."""
    t0 = time.monotonic()
    try:
        if not prod_image():
            raise CandidateStopped(f"no live container {PROD_CONTAINER}: there is nothing to keep as the rollback")
        candidate = build_candidate(ref)
        built_s = time.monotonic() - t0
        log(f"candidate {candidate} built at {ref[:12]} in {built_s:.0f}s ({CANDIDATE_TAG})")
        try:
            stop = gate(ref, candidate)
        except Exception as e:  # a gate that cannot run cannot pass
            stop = f"the gate could not run: {type(e).__name__}: {e}"
        if stop:
            raise CandidateStopped(stop)
        log(f"candidate {candidate[:19]} passed its gate in {time.monotonic() - t0 - built_s:.0f}s")
        return candidate
    except CandidateStopped as e:
        die(f"release of {ref[:12]} stopped before prod: {e}; nothing was changed", DEPLOY_STOPPED)
        raise  # die exits; for type checkers


def standee_python() -> str:
    """The interpreter of the installed standee (the `standee` script's #! line): its own modules, record
    and lock, never a copy of them. EPD_STANDEE_PYTHON overrides."""
    if override := os.environ.get("EPD_STANDEE_PYTHON"):
        return override
    exe = shutil.which("standee")
    if not exe:
        raise ReleaseFailed("standee is not on PATH")
    first = Path(exe).read_text(errors="replace").split("\n", 1)[0]
    if not first.startswith("#!") or not first[2:].strip():
        raise ReleaseFailed(f"{exe} does not start with a #! line naming standee's interpreter")
    return first[2:].strip().split()[0]


def put_candidate(candidate: str, was_running: str, deadline: float) -> str:
    """standee_put_image.py: what runs (`was_running`) kept as standee's rollback, then the environment's tag
    pointed at `candidate`; the tag it moved. Waits out standee's lock until `deadline` (StandeeLockBusy, the
    tag unmoved); ReleaseFailed on anything else (a refusal changes nothing; the caller undoes the rest)."""
    try:
        _files, service = prod_compose_spec()
    except ValueError as e:
        raise ReleaseFailed(str(e)) from e
    cmd = [standee_python(), "-I", str(PUT_IMAGE_SCRIPT), PROD_ENV, service, candidate, was_running]
    while True:
        r = sh(cmd, check=False)
        if r.returncode == 0:
            break
        if standee_lock_busy(r):
            wait_for_standee_lock("keeping the running images as the rollback", deadline, r)
            continue
        what = "refused" if r.returncode == PUT_IMAGE_REFUSED else "failed"
        raise ReleaseFailed(f"putting the candidate up {what} (exit {r.returncode}): {_last_line(r.stderr or r.stdout)}")
    try:
        target = str(json.loads(r.stdout.strip().splitlines()[-1])["target"])
    except (ValueError, KeyError, IndexError) as e:
        raise ReleaseFailed(f"putting the candidate up said nothing readable: {_last_line(r.stdout)}") from e
    log(f"kept {_short_image(was_running)} as {PROD_ENV}'s rollback; {target} is now {_short_image(candidate)}")
    return target


def up_candidate(ref: str, candidate: str, was_running: str) -> None:
    """Put the gated `candidate` (an image id) live without building: put_candidate, then `standee up
    --no-build --wait` of the checkout at `ref`, whose own failure path returns to `was_running`. The live
    container must then run exactly `candidate` (ReleaseFailed otherwise). StandeeLockBusy when standee's lock
    stayed taken: then the tag is pointed back at `was_running`, which still runs."""
    deadline = clock_seconds() + STANDEE_LOCK_LIMIT
    target = put_candidate(candidate, was_running, deadline)
    cmd = ["standee", "up", str(REPO_CHECKOUT), "--tier", "prod", "--host-port", PROD_HOST_PORT, "--no-build", "--wait"]
    if PROD_ENV != f"{REPO_NAME}-prod":  # as up_prod: never --name for the live one
        cmd += ["--name", PROD_ENV]
    t0 = time.monotonic()
    while True:
        r = sh(cmd, check=False, env={**os.environ, "GIT_SHA": ref})
        if r.returncode == 0:
            break
        if standee_lock_busy(r):
            try:
                wait_for_standee_lock("`standee up --no-build`", deadline, r)
            except StandeeLockBusy:
                sh(["docker", "tag", was_running, target], check=False)  # standee never started: back as it was
                raise
            continue
        raise ReleaseFailed(f"`standee up --no-build` exited {r.returncode}: {_last_line(r.stderr or r.stdout)}")
    now = prod_image()
    if now != candidate:
        if now == was_running:  # the container was not recreated: the tag names what runs again
            sh(["docker", "tag", was_running, target], check=False)
        raise ReleaseFailed(f"the live container runs {now or 'nothing'}, not the gated candidate {candidate}")
    log(f"the live container runs the gated candidate {candidate} (swapped in {time.monotonic() - t0:.0f}s)")


def prod_alembic(args: str) -> subprocess.CompletedProcess:
    """`alembic <args>` inside the live container, against the database the app itself uses."""
    return sh(["docker", "exec", PROD_CONTAINER, "sh", "-c", f"cd /app && alembic {args}"], check=False)


def alembic_revisions(out: str) -> tuple[str, ...]:
    """The revisions `alembic current` / `alembic heads` print: "d2e4f6a8b1c3 (head)" -> ("d2e4f6a8b1c3",).
    Its log lines go to stderr; a database with no version prints nothing."""
    revs = set()
    for line in out.splitlines():
        words = line.split()
        word = words[0] if words else ""
        if re.fullmatch(r"\w+", word) and word not in ("INFO", "WARNING", "WARN", "ERROR", "DEBUG", "CRITICAL"):
            revs.add(word)
    return tuple(sorted(revs))


def prod_alembic_state() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(the live database's revisions, the head revisions of the code that runs). ReleaseFailed when unreadable."""
    current, heads = prod_alembic("current"), prod_alembic("heads")
    for name, r in (("current", current), ("heads", heads)):
        if r.returncode != 0:
            raise ReleaseFailed(f"could not read the database version: `alembic {name}` exited {r.returncode}: "
                                f"{_last_line(r.stderr or r.stdout)}")
    head_revs = alembic_revisions(heads.stdout)
    if not head_revs:
        raise ReleaseFailed("could not read the database version: `alembic heads` named no revision")
    return alembic_revisions(current.stdout), head_revs


def prod_api_health() -> str | None:
    """None when the live product's /api/health says ok (its database answers), else what was wrong."""
    try:
        with urllib.request.urlopen(PROD_URL.rstrip("/") + "/api/health", timeout=15) as resp:
            body = json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return f"/api/health answered HTTP {e.code}"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return f"/api/health did not answer ({getattr(e, 'reason', e)})"
    if not isinstance(body, dict):
        return f"/api/health answered {str(body)[:100]!r}, not an object"
    if body.get("ok") is not True:
        return f"/api/health says ok={body.get('ok')}, db_ok={body.get('db_ok')}"
    return None


def prod_health_problems() -> list[str]:
    """What is wrong with the live product now; [] when /api/health says ok and the database is at
    the head of the code that runs."""
    problems: list[str] = []
    problem: str | None = None
    for n in range(1, HEALTH_TRIES + 1):
        problem = prod_api_health()
        if problem is None:
            break
        if n < HEALTH_TRIES:
            time.sleep(HEALTH_PAUSE)
    else:
        problems.append(f"{problem} ({HEALTH_TRIES} tries)")
    try:
        current, heads = prod_alembic_state()
        if current != heads:
            problems.append(f"the database is at {', '.join(current) or 'no version'} "
                            f"but the code's head is {', '.join(heads)}")
    except ReleaseFailed as e:
        problems.append(str(e))
    return problems


# ---- which commit runs: labels, /api/health ---------------------------------------------------------

#: Set by standee on every service it starts: the commit of the tree it built, sha[:12].
COMMIT_LABEL = "standee.commit"
#: Set by rollcall's deploy/Dockerfile from its GIT_SHA build arg ("unknown" when the build had none);
#: absent from images of commits before that Dockerfile change.
REVISION_LABEL = "org.opencontainers.image.revision"
#: What a label or /api/health's "commit" holds when it cannot say which commit runs.
NOT_AVAILABLE = ("", "unknown")


def prod_labels() -> dict[str, str]:
    """The live container's labels (its image's included); {} when there is no such container."""
    r = sh(["docker", "inspect", PROD_CONTAINER, "--format", "{{json .Config.Labels}}"], check=False)
    if r.returncode != 0:
        return {}
    try:
        labels = json.loads(r.stdout or "null")
    except ValueError:
        return {}
    return {k: str(v) for k, v in labels.items()} if isinstance(labels, dict) else {}


def running_commit(labels: dict[str, str]) -> str:
    """The commit the live container runs: its image's revision label (a full sha), else standee's
    commit label (sha[:12]); '' when neither says."""
    for name in (REVISION_LABEL, COMMIT_LABEL):
        value = labels.get(name, "").strip().lower()
        if value not in NOT_AVAILABLE and re.fullmatch(r"[0-9a-f]{7,40}", value):
            return value
    return ""


def release_order_problem(ref: str, kind: str, running: str) -> tuple[str, int] | None:
    """None when `ref` may go live over `running`, else (why not, deploy_prod's exit code).

    The same commit is refused as already live. Otherwise a forward release needs `running` to be an
    ancestor of `ref` (git merge-base --is-ancestor in REPO_CHECKOUT): an older commit never goes back
    over a newer one by accident. An undo may go back, which is what it is for.
    """
    if not running:
        log("order guard: no running commit known (no live container, or one without labels): not checked")
        return None
    if ref.startswith(running):
        return f"{ref[:12]} is already live", DEPLOY_ALREADY_LIVE
    if kind == "undo":
        log(f"order guard: an undo, so {ref[:12]} may go back over {running[:12]}")
        return None
    r = sh(["git", "merge-base", "--is-ancestor", running, ref], cwd=REPO_CHECKOUT, check=False)
    if r.returncode == 0:
        log(f"order guard: {running[:12]} (live) is an ancestor of {ref[:12]}")
        return None
    if r.returncode == 1:
        return (f"{running[:12]}, live now, is not an ancestor of {ref[:12]}: an older or unrelated commit "
                f"would replace a newer one (release it with kind undo if that is meant)"), DEPLOY_REFUSED
    return (f"could not tell whether {running[:12]}, live now, is an ancestor of {ref[:12]} "
            f"(`git merge-base --is-ancestor` in {REPO_CHECKOUT} exited {r.returncode}: "
            f"{_last_line(r.stderr or r.stdout)})"), DEPLOY_REFUSED


def label_problem(ref: str, labels: dict[str, str]) -> str | None:
    """None when the live container's labels say it runs `ref`, else what they say instead.

    standee.commit is always there and must be ref[:12]. The revision label is checked when the image
    has one: an image built before the Dockerfile took GIT_SHA (an undo to an older commit) has none,
    which is logged as not available, never a failure.
    """
    standee_commit = labels.get(COMMIT_LABEL, "")
    if standee_commit != ref[:12]:
        return (f"the live container's {COMMIT_LABEL} label is {standee_commit or 'missing'}, not {ref[:12]}: "
                f"the code that started is not the commit shipped")
    revision = labels.get(REVISION_LABEL, "")
    if revision in NOT_AVAILABLE:
        log(f"live code: {COMMIT_LABEL} {standee_commit}; image label {REVISION_LABEL} not available "
            f"({revision or 'absent'}: an image from before deploy/Dockerfile took GIT_SHA)")
        return None
    if revision != ref:
        return (f"the live image's {REVISION_LABEL} label is {revision}, not {ref}: the image that started "
                f"was built from another commit")
    log(f"live code: {COMMIT_LABEL} {standee_commit} and image label {REVISION_LABEL} {revision[:12]}")
    return None


def prod_health_commit() -> str | None:
    """/api/health's "commit" (env ROLLCALL_COMMIT inside the app); None when it does not say. Asked again
    (HEALTH_TRIES, HEALTH_PAUSE apart) while it does not answer, as a proxy can blink once; None after that
    too (the health check after the migration then fails the release on its own)."""
    for n in range(1, HEALTH_TRIES + 1):
        try:
            with urllib.request.urlopen(PROD_URL.rstrip("/") + "/api/health", timeout=15) as resp:
                body = json.loads(resp.read().decode() or "{}")
            break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            if n == HEALTH_TRIES:
                log(f"live code: /api/health did not answer ({getattr(e, 'reason', e)}; {HEALTH_TRIES} tries)")
                return None
            time.sleep(HEALTH_PAUSE)
    commit = body.get("commit") if isinstance(body, dict) else None
    return commit if isinstance(commit, str) else None


def health_commit_problem(ref: str, commit: str | None) -> str | None:
    """None when /api/health's commit is `ref` or not available (the field absent, or "unknown": code from
    before rollcall 5243d892 or an image without ROLLCALL_COMMIT; logged), else what it reports."""
    if commit is None or commit in NOT_AVAILABLE:
        log(f"live code: /api/health commit not available ({'absent' if commit is None else repr(commit)}: "
            f"code or image from before it was reported)")
        return None
    if commit != ref:
        return f"/api/health reports commit {commit}, not {ref}: the app that answers is not the commit shipped"
    log(f"live code: /api/health reports commit {commit[:12]}")
    return None


# ---- the release tag: what went live when, on origin -------------------------------------------------

def release_tags() -> dict[str, str]:
    """Every prod/* tag on origin and in REPO_CHECKOUT: name -> the commit it is on ('' when unread)."""
    tags: dict[str, str] = {}
    r = sh(["git", "ls-remote", "--tags", "origin", f"{RELEASE_TAG_PREFIX}*"], cwd=REPO_CHECKOUT, check=False)
    for line in r.stdout.splitlines() if r.returncode == 0 else []:
        sha, _, ref = line.partition("\t")
        name = ref.strip().removeprefix("refs/tags/")
        if name.endswith("^{}"):  # an annotated tag's commit
            tags[name[:-3]] = sha.strip()
        else:
            tags.setdefault(name, "")
    r = sh(["git", "for-each-ref", "--format=%(refname:short) %(*objectname) %(objectname)",
            f"refs/tags/{RELEASE_TAG_PREFIX}*"], cwd=REPO_CHECKOUT, check=False)
    for line in r.stdout.splitlines() if r.returncode == 0 else []:
        words = line.split()
        if words and not tags.get(words[0]):
            tags[words[0]] = words[1] if len(words) > 1 else ""
    return {name: sha for name, sha in tags.items() if name.startswith(RELEASE_TAG_PREFIX)}


def _tag_order(name: str) -> tuple[str, int]:
    """prod/20261105-1200 < prod/20261105-1200-2 < prod/20261105-1200-10 < prod/20261105-1201."""
    m = re.fullmatch(re.escape(RELEASE_TAG_PREFIX) + r"(\d{8}-\d{4})(?:-(\d+))?", name)
    return (m.group(1), int(m.group(2) or 1)) if m else ("", 0)


def newest_release_commit(tags: dict[str, str]) -> str:
    """The commit of the newest prod/* tag that names one; '' when none does."""
    named = [name for name, sha in tags.items() if sha]
    return tags[max(named, key=_tag_order)] if named else ""


def release_tag_name(at: dt.datetime, taken: set[str]) -> str:
    """prod/<UTC yyyymmdd-hhmm> for `at`; -2, -3 and so on when a release in the same minute has it."""
    base = f"{RELEASE_TAG_PREFIX}{at.astimezone(dt.UTC):%Y%m%d-%H%M}"
    name, n = base, 1
    while name in taken:
        n += 1
        name = f"{base}-{n}"
    return name


def release_tag_message(ref: str, kind: str, previous: str, reason: str, backups: list[tuple[str, str]],
                        at: dt.datetime) -> str:
    """What the annotated tag says: which release, of what kind, over what, why, and its restore points."""
    lines = [f"RollCall prod release {ref[:12]}", "",
             f"kind: {kind}",
             f"commit: {ref}",
             f"previous: {previous or 'unknown'}",
             f"reason: {reason.strip() or '(none given)'}"]
    lines += [f"{what}: {path}" for what, path in backups]
    lines.append(f"released: {at.astimezone(dt.UTC):%Y-%m-%dT%H:%M:%SZ} by epd_loop.deploy_prod from {REPO_CHECKOUT}")
    return "\n".join(lines) + "\n"


def tell_rollcall(text: str) -> None:
    """An fyi in RollCall's home chat (rollcall_cd_notify.role: pi-web-ui, else its outbox); never raises."""
    try:
        import rollcall_cd_notify  # beside this file; only a release that could not tag needs it

        rollcall_cd_notify.role(RELEASE_NOTIFY_ROLE, "fyi", text)
    except Exception as e:  # the release is live either way; the log line above says what happened
        log(f"could not tell {RELEASE_NOTIFY_ROLE}: {type(e).__name__}: {e}")


def tag_release(ref: str, kind: str, previous: str, reason: str, backups: list[tuple[str, str]]) -> str | None:
    """Tag the healthy release of `ref` prod/<UTC yyyymmdd-hhmm> in REPO_CHECKOUT and push the tag to
    origin; the tag's name, or None when it could not be made or pushed. Never raises or dies: a
    release that is live and healthy stays live. A failure is logged loudly and told to RollCall.
    """
    try:
        tags = release_tags()
        previous = previous or newest_release_commit(tags) or "unknown"
        at = release_time()
        name = release_tag_name(at, set(tags))
        message = release_tag_message(ref, kind, previous, reason, backups, at)
        r = sh(["git", "tag", "-a", name, ref, "-m", message], cwd=REPO_CHECKOUT, check=False)
        if r.returncode != 0:
            failed, how = f"`git tag -a {name}` exited {r.returncode}: {_last_line(r.stderr or r.stdout)}", ""
        else:
            r = sh(["git", "push", "origin", f"refs/tags/{name}"], cwd=REPO_CHECKOUT, check=False)
            if r.returncode == 0:
                log(f"tagged the release {name} on {ref[:12]} and pushed it to origin")
                return name
            failed = f"`git push origin refs/tags/{name}` exited {r.returncode}: {_last_line(r.stderr or r.stdout)}"
            how = f" The tag is in {REPO_CHECKOUT}: git -C {REPO_CHECKOUT} push origin refs/tags/{name}"
    except Exception as e:  # anything at all: the release is live and stays live
        failed, how = f"{type(e).__name__}: {e}", ""
    text = (f"deploy_prod: release of {ref[:12]} ({kind}) is live and healthy, but it is NOT TAGGED on origin: "
            f"{failed}.{how}")
    log(f"WARNING: {text}")
    tell_rollcall(text)
    return None


# ---- the exact pre-start copy a failed start goes back to (ops #827, RollCall #802) ---------------------
#
# RollCall's start-up may change its database before it serves (#802's compaction, a VACUUM, is one such
# change; it stays off unless ROLLCALL_DB_COMPACT=auto). So every release takes one copy of the live file
# for its own attempt just before the new code can start (rollcall_release_db.take: checked, fingerprinted,
# at a path named by the attempt) and does not start without it. When the release fails after the new code
# started, the undo stops the app, puts the database back from exactly that copy only when the write fence
# holds (no process holds the file, and it holds exactly what the copy holds: nothing accepted after the copy
# is lost), then the previous images, and checks health and the file. When the fence does not hold, the
# database is left as it is and the undo says it is incomplete: never an old copy over accepted writes.

#: Where each release attempt's copy lives (0700): <store>/<attempt>/rollcall.db and its manifest.json.
RELEASE_DB_STORE = Path(os.environ.get("EPD_RELEASE_DB_STORE", str(DEPLOY_LOCK.parent / "release-db")))
#: Seconds the app gets to stop before an undo compares and restores the database.
STOP_TIMEOUT_S = 60


class StartAttempt:
    """One release's mutation boundary: its verified copy (rollcall_release_db.Snapshot), and the identity of
    the container that ran before the new code could start ('' when none ran)."""

    def __init__(self, snapshot, container: str):
        self.snapshot, self.container = snapshot, container


def release_db():
    """rollcall_release_db, beside this file."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    import rollcall_release_db

    return rollcall_release_db


def prod_container_state() -> tuple[str, bool]:
    """(the live container's identity: its id and when it started, '' when there is none; whether it runs).
    A container recreated or restarted has a new identity: the new code (or an old one again) started."""
    r = sh(["docker", "inspect", PROD_CONTAINER, "--format", "{{.Id}} {{.State.StartedAt}} {{.State.Running}}"],
           check=False)
    words = r.stdout.split() if r.returncode == 0 else []
    if len(words) != 3:
        return "", False
    return f"{words[0]} {words[1]}", words[2] == "true"


def take_start_copy(ref: str) -> StartAttempt:
    """The verified copy of the live database this release's start may rely on, bound to a new attempt, and
    the container that runs now. Dies (nothing changed) when there is none: the new code must not start."""
    rdb = release_db()
    attempt = f"{ref[:12]}-{dt.datetime.now(dt.UTC):%Y%m%dT%H%M%SZ}-{os.getpid()}-{os.urandom(3).hex()}"
    try:
        snap = rdb.take(PROD_DB, RELEASE_DB_STORE, attempt)
        rdb.check_fresh(snap, attempt, RELEASE_DB_STORE)
    except rdb.SnapshotRefused as e:
        die(f"refusing to release {ref[:12]}: no verified copy of the live database to start from ({e}); "
            f"nothing was changed")
    container, _running = prod_container_state()
    log(f"pre-start copy of {PROD_DB}: {snap.path} (sha256 {snap.sha256[:16]}, quick_check ok)")
    return StartAttempt(snap, container)


def put_start_copy_back(attempt: StartAttempt) -> str | None:
    """After a failed start: stop the app, and put the attempt's copy back only when the write fence holds.
    None when the database is exactly the copy again; else why it is not (the database as it was then)."""
    rdb = release_db()
    snap = attempt.snapshot
    r = sh(["docker", "stop", "-t", str(STOP_TIMEOUT_S), PROD_CONTAINER], check=False)
    _ident, running = prod_container_state()
    if running:
        return (f"the database is NOT restored: `docker stop {PROD_CONTAINER}` did not stop it (exit {r.returncode}), "
                f"so writes could not be fenced off; the pre-start copy is {snap.path} (sha256 {snap.sha256})")
    why = rdb.fence(snap)
    if why:
        return (f"the database is NOT restored, it is left as the failed release left it: {why}. Putting the pre-start "
                f"copy {snap.path} (sha256 {snap.sha256}) back would lose them; decide by hand")
    log(f"undo: write fence holds (nothing holds {snap.live}; it holds exactly what the copy holds): putting back "
        f"{snap.path}")
    try:
        kept = rdb.restore(snap)
    except rdb.RestoreFailed as e:
        files = "the live files were changed" if e.changed else "the live files are as they were"
        return f"the database restore did NOT complete ({e}); {files}; the pre-start copy is {snap.path} (sha256 {snap.sha256})"
    if kept:
        log(f"undo: the failed release's files kept aside: {', '.join(map(str, kept))}")
    return None


def newest_backup(env: str) -> Path:
    """The newest database copy `standee backup` keeps for `env`: named in the release's record and for a
    decision by hand; never put back by itself (a failed start goes back to its own pre-start copy, ops #827).
    (A release's copies are `--label deploy`: always written, so the newest is the one just taken.)"""
    r = sh(["standee", "backup", env, "--list"], check=False)
    found = []
    for line in r.stdout.splitlines():
        cells = line.split()
        # "<when> <service> <size> <path>"; the `files` rows are the companion files, not the database
        if len(cells) >= 3 and cells[1] != "files" and cells[-1].endswith(".gz"):
            found.append((cells[0], cells[-1]))
    if r.returncode != 0 or not found:
        raise ReleaseFailed(f"`standee backup {env} --list` shows no database copy to restore from "
                            f"(exit {r.returncode})")
    return Path(max(found)[1])


def undo_release(ref: str, stage: str, why: str, was_running: str, restore_from: Path | None,
                 attempt: StartAttempt | None = None) -> None:
    """Put the live product back as it was before the release of `ref`, check it, and die saying
    what failed and where prod stands now. Never returns.

    When the new code may have started (the live container is not the one that ran before the
    attempt, still running: it was recreated or restarted), the app is stopped and the database goes
    back to exactly the attempt's pre-start copy, but only when the write fence holds
    (put_start_copy_back); then the previous images: `standee rollback` recreates the container from
    them, or `standee restart` starts them again when they are what is there. Then health, the
    database version and the file itself (quick_check) are checked. Anything not proven back (no
    copy, a fence that does not hold, a restore that did not complete) makes the undo INCOMPLETE and
    prod NOT HEALTHY, whatever /api/health says. `restore_from`, the standee copy taken just before a
    migration, is named for a decision by hand and never put back by itself (ops #827).
    """
    log(f"RELEASE FAILED while {stage}: {why}")
    done: list[str] = []
    left: list[str] = []
    db_left: str | None = None
    started = True
    if attempt is not None:
        ident, running = prod_container_state()
        started = not (attempt.container and ident == attempt.container and running)
    if attempt is None:
        db_left = "the database is NOT restored: this release had no pre-start copy to put back"
    elif not started:
        done.append("database left as it was (the new code never started: the container that ran before still runs)")
    else:
        db_left = put_start_copy_back(attempt)
        if db_left is None:
            done.append(f"database restored from {attempt.snapshot.path}, this attempt's pre-start copy (sha256 "
                        f"{attempt.snapshot.sha256[:16]}; the write fence held: nothing written after it is lost)")
    if db_left:
        if restore_from:
            db_left += f"; the copy taken just before the migration is {restore_from}"
        left.append(db_left)
    now = prod_image()
    if not was_running:
        left.append("no live container ran before this release, so there are no previous images to go back to")
    elif now == was_running and not started:
        done.append(f"the images that ran before ({_short_image(was_running)}) are the ones running "
                    f"(a failed `standee up` puts them back itself)")
    elif now == was_running:
        r = sh(["standee", "restart", PROD_ENV], check=False)
        if r.returncode == 0:
            done.append(f"the images that ran before ({_short_image(was_running)}) started again")
        else:
            left.append(f"`standee restart {PROD_ENV}` failed (exit {r.returncode}): run it again")
    else:
        log(f"undo: back to the previous images ({_short_image(was_running)})")
        r = sh(["standee", "rollback", PROD_ENV], check=False)
        if r.returncode == 0 and prod_image() == was_running:
            done.append(f"rolled back to the previous images ({_short_image(was_running)})")
        else:
            left.append(f"`standee rollback {PROD_ENV}` did not put the previous images "
                        f"({_short_image(was_running)}) back (exit {r.returncode}): {_last_line(r.stderr or r.stdout)}")
    problems = [p for p in [prod_mount_problem()] if p] + prod_health_problems()
    if attempt is not None:
        if was_running and prod_image() != was_running:
            problems.append(f"the live container does not run the previous images ({_short_image(was_running)})")
        said = release_db().quick_check(PROD_DB, immutable=False) if PROD_DB.exists() else f"{PROD_DB} is missing"
        if said != "ok":
            problems.append(f"the live database fails quick_check: {said[:200]}")
        if db_left:
            problems.append("the database is not proven to be the pre-start copy")
        log(f"undo: this attempt's pre-start copy stays at {attempt.snapshot.path}")
    state = ("healthy (/api/health ok, database at the head of the code that runs)" if not problems
             else "NOT HEALTHY: " + "; ".join(problems))
    global _LAST_RELEASE_UNDO
    _LAST_RELEASE_UNDO = {
        "ref": ref,
        "outcome": "undo_incomplete" if left else "failed_self_undone",
        "health": "ok" if not problems else "failed",
        "error": f"failed while {stage}: {why}",
    }
    die(f"release of {ref[:12]} failed while {stage}: {why}. "
        f"{'Undone' if not left else 'UNDO INCOMPLETE'}: {'; '.join(done + left)}. Prod now: {state}.")


@contextlib.contextmanager
def deploy_lock():
    """Hold DEPLOY_LOCK for the block, or die with DEPLOY_BUSY at once when another deploy holds it.

    flock, not a pid file: the kernel lets go when the holder exits, however it exits, so a crashed
    deploy never leaves the next one locked out.
    """
    DEPLOY_LOCK.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(DEPLOY_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            die(f"another production deploy is running (it holds {DEPLOY_LOCK}); nothing was changed", DEPLOY_BUSY)
        yield
    finally:
        os.close(fd)


def planned_mounts() -> tuple[str | None, bool]:
    """(Database mount problem or None, whether the target mounts the home's sample-book folder).

    Ask compose itself, using the clean target commit's tier-prod files, not the running container
    or the current main branch. A tree from before deploy/compose.live.yaml could mount an empty
    database in the release checkout rather than the live one.
    """
    try:
        files, _service = prod_compose_spec()
    except ValueError as e:
        return str(e), False
    cmd = ["docker", "compose", "--project-directory", str(REPO_CHECKOUT)]
    for f in files:
        cmd += ["-f", str(REPO_CHECKOUT / f)]
    r = subprocess.run([*cmd, "config", "--format", "json"], text=True, capture_output=True)
    if r.returncode != 0:
        return f"`docker compose config` on {REPO_CHECKOUT} exited {r.returncode}: {_last_line(r.stderr)}", False
    volumes = [v for svc in (json.loads(r.stdout).get("services") or {}).values() for v in svc.get("volumes") or []]
    want = str((PROD_HOME / "var").resolve())
    sources = [v.get("source") for v in volumes if v.get("target") == "/data"]
    if want not in sources:
        return (f"the tree in {REPO_CHECKOUT} would mount {', '.join(map(str, sources)) or 'nothing'} at /data, "
                f"not {want} (its standee.yaml tier prod: {', '.join(files)}); it predates deploy/compose.live.yaml "
                f"or ROLLCALL_HOME is wrong"), False
    fixtures = os.path.abspath(PROD_HOME / "fixtures")
    return None, any(v.get("type") == "bind" and v.get("target") == "/app/fixtures" and v.get("source") == fixtures
                     for v in volumes)


def restore_release_fixtures(ref: str) -> bool:
    """Restore missing books and record any warning without turning it into a failed deploy."""
    import rollcall_fixtures

    created, warnings = rollcall_fixtures.restore(REPO_CHECKOUT, ref, PROD_HOME)
    for name in created:
        log(f"restored fixtures/{name} from {ref[:12]}")
    for warning in warnings:
        log(f"WARNING: sample books for {ref[:12]}: {warning}; continuing the release")
    notes: dict[str, str | list[str]] = {"status": "warning", "warnings": warnings} if warnings else {}
    if created and PROD_HOME == Path.home() / "rollcall":
        note = ("Restored sample books in the main checkout's fixtures folder may be untracked. "
                "The daily sweep can report them; no ignore rules were changed.")
        log(note)
        notes["checkout_note"] = note
    if notes and (path := os.environ.get("DEPLOY_RECORD_NOTES")):
        try:
            Path(path).write_text(json.dumps({"rollcall_fixtures": notes}) + "\n", encoding="utf-8")
        except OSError as e:
            log(f"WARNING: could not save sample-book notes to the release record ({type(e).__name__}, "
                f"errno {e.errno}); see the warnings in this log; continuing the release")
    return bool(warnings)


def deploy_prod(ref: str, kind: str = "forward", reason: str = "", gate=None) -> str | None:
    """Put the live product on `ref`; one deploy at a time (DEPLOY_LOCK, DEPLOY_BUSY when taken).

    `kind`: forward (a newer commit; the order guard refuses anything else) or undo (an older commit
    goes back live). `reason`: why, for the release tag's message. Exits DEPLOY_REFUSED or
    DEPLOY_ALREADY_LIVE, nothing changed, when the order guard says no.
    `gate` (forward only): gate(ref, image_id) -> None when it passes, else why not. Given one, the release
    builds one candidate image, gates it and puts exactly that image live (prepare_candidate, up_candidate);
    DEPLOY_STOPPED, nothing changed, when it does not pass. Without one, `standee up` builds as before.
    """
    if kind not in RELEASE_KINDS:
        die(f"deploy_prod: kind must be one of {', '.join(RELEASE_KINDS)}, got {kind!r}; nothing was changed")
    if not re.fullmatch(r"[0-9a-f]{40}", ref or ""):
        die(f"deploy_prod: ref must be a full 40-character commit sha, got {ref!r}; nothing was changed")
    if gate is not None and kind != "forward":
        die(f"deploy_prod: a candidate gate is for a forward release, not {kind!r}; nothing was changed")
    with deploy_lock():
        use_live_home()  # inside the lock: rollcall_live_data_move.py holds it while it moves the data
        return _deploy_prod(ref, kind, reason, gate)


SCHEDULER_LOCK_WAIT_S = float(os.environ.get("EPD_SCHEDULER_LOCK_WAIT_S", "90"))
SCHEDULER_LOCK_POLL_S = float(os.environ.get("EPD_SCHEDULER_LOCK_POLL_S", "5"))
_LAST_RELEASE_UNDO: dict | None = None


def prod_health_scheduler_lock() -> str | None:
    """/api/health's `scheduler_lock` field ("acquired", "held_elsewhere", "disabled"); None when absent/unreadable."""
    try:
        with urllib.request.urlopen(PROD_URL.rstrip("/") + "/api/health", timeout=15) as resp:
            body = json.loads(resp.read().decode() or "{}")
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    val = body.get("scheduler_lock") if isinstance(body, dict) else None
    return val if isinstance(val, str) and val else None


def check_prod_scheduler_lock(wait_s: float | None = None, poll_s: float | None = None) -> tuple[str | None, float]:
    """Read /api/health's scheduler_lock; when held_elsewhere, wait up to `wait_s` (default 90 s) for the
    old process to release it. Flag loudly (log + RollCall fyi) if still held_elsewhere; never undo."""
    limit = SCHEDULER_LOCK_WAIT_S if wait_s is None else wait_s
    step = SCHEDULER_LOCK_POLL_S if poll_s is None else poll_s
    waited = 0.0
    state = prod_health_scheduler_lock()
    while state == "held_elsewhere" and waited < limit:
        nap = min(step, max(0.0, limit - waited))
        if nap <= 0:
            break
        time.sleep(nap)
        waited += nap
        state = prod_health_scheduler_lock()
    if state == "held_elsewhere":
        text = (f"deploy_prod: /api/health reports scheduler_lock=held_elsewhere after {int(round(waited))}s "
                f"on {PROD_ENV} ({PROD_CONTAINER}); another process still holds the scheduler lock (not undone).")
        log(f"WARNING: {text}")
        tell_rollcall(text)
    return state, waited


def _previous_release_info(ref: str, kind: str) -> tuple[str | None, float | None, list[str], set[str]]:
    """(previous_sha, since_previous_seconds, commit_subjects, existing_tag_names) before a release."""
    tags = release_tags()
    named = [name for name, sha in tags.items() if sha]
    newest_tag = max(named, key=_tag_order) if named else ""
    prev_sha = tags.get(newest_tag) if newest_tag else None
    if not prev_sha:
        running = full_commit(running_commit(prod_labels()))
        prev_sha = running if len(running) == 40 else None
    since_s: float | None = None
    if newest_tag:
        stamp, _ = _tag_order(newest_tag)
        if stamp:
            try:
                prev_at = dt.datetime.strptime(stamp, "%Y%m%d-%H%M").replace(tzinfo=dt.UTC)
                since_s = max(0.0, (release_time().astimezone(dt.UTC) - prev_at).total_seconds())
            except ValueError:
                since_s = None
    subjects: list[str] = []
    if prev_sha and prev_sha != ref and kind != "undo":
        r = sh(["git", "log", "--format=%s", f"{prev_sha}..{ref}"], cwd=REPO_CHECKOUT, check=False)
        if r.returncode == 0:
            subjects = [s.strip() for s in r.stdout.splitlines() if s.strip()]
    if not subjects:
        r = sh(["git", "log", "-n", "1", "--format=%s", ref], cwd=REPO_CHECKOUT, check=False)
        if r.returncode == 0:
            subjects = [s.strip() for s in r.stdout.splitlines() if s.strip()]
    return prev_sha, since_s, subjects, set(tags)


def _announce_release(**kw) -> None:
    try:
        import rollcall_cd_notify

        rollcall_cd_notify.announce_deploy(**kw)
    except Exception as e:
        log(f"WARNING: could not send owner deploy ping: {type(e).__name__}: {e}")


def release_prod(ref: str, kind: str = "forward", reason: str = "", gate=None) -> dict:
    """Wrapper around deploy_prod: runs deploy_prod, seeds QA on prod, checks scheduler_lock, and sends
    the owner Telegram deploy ping on every deploy (forward, undo, self-undone failure or UNDO INCOMPLETE).
    Refusals before any change (a candidate stopped before prod included) re-raise without an owner ping.
    `gate`: deploy_prod's.
    """
    global _LAST_RELEASE_UNDO
    _LAST_RELEASE_UNDO = None
    prev_sha, since_s, subjects, before_tags = _previous_release_info(ref, kind)
    ping_kind = "undo" if kind == "undo" else "deploy"
    try:
        tag = deploy_prod(ref, kind=kind, reason=reason, gate=gate)
    except SystemExit as exc:
        if exc.code in (DEPLOY_BUSY, DEPLOY_REFUSED, DEPLOY_ALREADY_LIVE, DEPLOY_STOPPED):
            raise
        undo = _LAST_RELEASE_UNDO
        if undo is None:
            msg = str(exc.code) if not isinstance(exc.code, int) else ""
            if any(p in msg for p in ("nothing was changed", "uncommitted changes", "not the commit being shipped")):
                raise
            undo = {
                "outcome": "undo_incomplete" if "UNDO INCOMPLETE" in msg else "failed_self_undone",
                "health": "failed",
                "error": msg or f"deploy_prod exited {exc.code}",
            }
        _announce_release(
            outcome=undo["outcome"],
            sha=ref,
            kind=ping_kind,
            tag=None,
            previous_sha=prev_sha,
            restored_sha=prev_sha,
            subjects=subjects,
            health=undo["health"],
            since_previous_seconds=since_s,
            error=undo["error"],
        )
        raise
    if tag is None:
        after_tags = release_tags()
        added = [n for n, s in after_tags.items() if n not in before_tags and s == ref]
        if added:
            tag = max(added, key=_tag_order)
    sched_lock, sched_waited = check_prod_scheduler_lock()
    qa_ok = ensure_qa_on_prod()
    _announce_release(
        outcome="deployed",
        sha=ref,
        kind=ping_kind,
        tag=tag,
        previous_sha=prev_sha,
        subjects=subjects,
        health="ok",
        scheduler_lock=sched_lock,
        scheduler_lock_waited_s=sched_waited,
        since_previous_seconds=since_s,
    )
    return {"tag": tag, "prod_qa": qa_ok, "scheduler_lock": sched_lock}


def full_commit(sha: str) -> str:
    """`sha` (maybe short, like standee's label) as REPO_CHECKOUT's full sha; as given when it cannot."""
    if not sha or len(sha) == 40:
        return sha
    r = sh(["git", "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"], cwd=REPO_CHECKOUT, check=False)
    full = r.stdout.strip()
    return full if r.returncode == 0 and len(full) == 40 else sha


def _deploy_prod(ref: str, kind: str = "forward", reason: str = "", gate=None) -> str | None:
    """Put the live product on `ref`: backup, up, migrate, health check; undone by itself on a failure.

    `standee up` on an existing environment updates it in place: same name,
    same URL, same host port, previous images kept for `standee rollback`.
    The order and the undo are described above ReleaseFailed.

    Deliberately WITHOUT --ref. That flag builds from `git archive` into
    ~/.standee/envs/<env>/src/<short>/ and runs compose there, and this
    project's compose file is written against its own directory:

        volumes:
          - ./var:/data          # rollcall.db -- every order ever placed
        env_file:
          - path: .env           # master key, session secret, broker keys
            required: false

    From an export, `./var` is a new empty directory and `.env` does not
    exist at all (it is gitignored, so `git archive` omits it): the live
    product would come up with an empty database and no master key. So the
    deploy runs from a clean checkout at the commit (REPO_CHECKOUT: ~/rollcall
    for the loop, fast-forwarded to the merge; ~/rollcall-deploy for the
    continuous deployer) -- the tree IS the commit, asserted here rather than
    assumed. Tier prod layers deploy/compose.live.yaml over the lines above,
    which names the live data by absolute path (PROD_HOME), and
    planned_mounts refuses any tree that would mount anything else.
    """
    head = sh(["git", "rev-parse", "HEAD"], cwd=REPO_CHECKOUT).stdout.strip()
    if head != ref:
        die(f"{REPO_CHECKOUT} is at {head[:12]}, not the commit being shipped ({ref[:12]})")
    if sh(["git", "status", "--porcelain"], cwd=REPO_CHECKOUT).stdout.strip():
        die(f"{REPO_CHECKOUT} has uncommitted changes; the live product is built from this tree")
    problem, mounts_fixtures = planned_mounts()
    if problem:
        die(f"refusing to release {ref[:12]}: {problem}; nothing was changed")
    running = running_commit(prod_labels())
    refused = release_order_problem(ref, kind, running)
    if refused:
        die(f"refusing to release {ref[:12]} ({kind}): {refused[0]}; nothing was changed", refused[1])
    previous = full_commit(running)  # for the tag; '' -> the newest prod/* tag's, else unknown
    # the one image this release puts live, built and gated before anything is changed (DEPLOY_STOPPED)
    candidate = prepare_candidate(ref, gate) if gate is not None else ""
    ensure_qa_password()  # before `up`: the container reads the env file at start
    was_running = prod_image()
    try:
        backup_before_release()
    except StandeeLockBusy as e:
        die(f"release of {ref[:12]} called off: {e}; nothing was changed", DEPLOY_BUSY)
    try:
        backups = [("backup", str(newest_backup(PROD_ENV)))]
    except ReleaseFailed as e:  # the copy was written (standee said so); only its name is unread
        backups = [("backup", f"unknown ({e})")]
    # the copy a failed start goes back to, bound to this attempt; no copy, no start (ops #827)
    attempt = take_start_copy(ref)
    stage, restore_from, heads = "starting the new images (`standee up`)", None, ()
    if candidate:
        stage = f"putting the gated candidate {_short_image(candidate)} live (`standee up --no-build`)"
    fixture_warning = mounts_fixtures and restore_release_fixtures(ref)
    try:
        if candidate:
            up_candidate(ref, candidate, was_running)
        else:
            up_prod(ref)
        stage = "checking the live database is still mounted"
        problem = prod_mount_problem()
        if problem:
            raise ReleaseFailed(problem)
        log(f"live database still mounted from {(PROD_HOME / 'var').resolve()}")
        stage = "checking the code that started is the commit shipped"
        problem = label_problem(ref, prod_labels())
        if problem:
            raise ReleaseFailed(problem)
        stage = f"waiting for {PROD_URL} to answer"
        wait_for_url(PROD_URL)
        stage = "checking the app that answers is the commit shipped"
        problem = health_commit_problem(ref, prod_health_commit())
        if problem:
            raise ReleaseFailed(problem)
        stage = "reading the database version"
        current, heads = prod_alembic_state()
        if current == heads:
            log(f"database already at head ({', '.join(heads)}): no migration to run")
        else:
            stage = "backing the database up before the migration"
            r = sh(["standee", "backup", PROD_ENV, "--label", "deploy"], check=False)
            if r.returncode != 0:
                raise ReleaseFailed(f"`standee backup {PROD_ENV}` exited {r.returncode}: {_last_line(r.stderr)}")
            backup = newest_backup(PROD_ENV)
            backups.append(("backup before migration", str(backup)))
            stage = f"migrating the database from {', '.join(current) or 'no version'} to {', '.join(heads)}"
            restore_from = backup  # from here on the database may have changed
            r = prod_alembic("upgrade head")
            if r.returncode != 0:
                raise ReleaseFailed(f"`alembic upgrade head` exited {r.returncode}: {_last_line(r.stderr or r.stdout)}")
            log(f"migrated the live database: {', '.join(current) or 'no version'} -> {', '.join(heads)}")
        stage = "checking the release is healthy"
        problems = prod_health_problems()
        if problems:
            raise ReleaseFailed("; ".join(problems))
    except SystemExit:  # a helper died (wait_for_url); its ERROR line above says why
        undo_release(ref, stage, "see the ERROR line above", was_running, restore_from, attempt)
    except StandeeLockBusy as e:  # `standee up` never started: nothing to undo when the old images still run
        if prod_image() == was_running:
            release_db().discard(attempt.snapshot)
            die(f"release of {ref[:12]} called off while {stage}: {e}; nothing was changed", DEPLOY_BUSY)
        undo_release(ref, stage, str(e), was_running, restore_from, attempt)
    except Exception as e:  # any failure after the first change is undone, expected or not
        undo_release(ref, stage, str(e), was_running, restore_from, attempt)
    warning = "; sample-book warnings above" if fixture_warning else ""
    log(f"release of {ref[:12]} is live and healthy: /api/health ok, database at head ({', '.join(heads)}){warning}")
    release_db().discard(attempt.snapshot)  # live and healthy: the attempt's copy is not needed
    return tag_release(ref, kind, previous, reason, backups)


def prod_mount_problem() -> str | None:
    """None while the live container still mounts the owner's database, else what it mounts.

    Cheap, and it tests the exact way a deploy could quietly destroy the
    product: a compose run from the wrong directory gives every relative
    bind mount a fresh empty one instead.
    """
    want = str((PROD_HOME / "var").resolve())
    r = sh(["docker", "inspect", PROD_CONTAINER, "--format",
            "{{range .Mounts}}{{.Source}}->{{.Destination}} {{end}}"], check=False)
    mounts = r.stdout.strip()
    if f"{want}->/data" not in mounts:
        return (f"the live container is not mounting {want} at /data (mounts: {mounts or 'none'}): "
                f"its database would be empty")
    return None


# ------------------------------------------------------------------- state --

def ledger_rows() -> list[dict]:
    if not LEDGER.exists():
        return []
    lines = LEDGER.read_text().splitlines()
    rows = []
    for line in lines[1:]:
        if not line.strip():
            continue
        cells = line.split("\t")
        cells += [""] * (len(LEDGER_COLUMNS) - len(cells))
        rows.append(dict(zip(LEDGER_COLUMNS, cells, strict=False)))
    return rows


def ledger_write(rows: list[dict]) -> None:
    lines = ["\t".join(LEDGER_COLUMNS)]
    for r in rows:
        lines.append("\t".join(str(r.get(c, "")).replace("\t", " ").replace("\n", " ") for c in LEDGER_COLUMNS))
    write(LEDGER, "\n".join(lines) + "\n")


def ledger_upsert(bet_id: str, **fields) -> None:
    rows = ledger_rows()
    for r in rows:
        if r["bet_id"] == bet_id:
            r.update({k: v for k, v in fields.items() if v is not None})
            break
    else:
        rows.append({"bet_id": bet_id, "date": dt.date.today().isoformat(), **fields})
    ledger_write(rows)


def state_path(bet_id: str) -> Path:
    return BETS_DIR / bet_id / "state.json"


def load_state(bet_id: str) -> dict:
    p = state_path(bet_id)
    st = json.loads(p.read_text()) if p.exists() else {"bet_id": bet_id, "status": "new", "stages": {}}
    stages = st.setdefault("stages", {})
    for old, new in OLD_STAGE_NAMES.items():  # a state saved before the rename (epd_loop v13)
        if old in stages and new not in stages:
            stages[new] = stages.pop(old)
    return st


def save_state(st: dict) -> None:
    write(state_path(st["bet_id"]), json.dumps(st, indent=2))
    ledger_upsert(st["bet_id"], status=st["status"])


def bet_text(bdir: Path) -> str:
    """The pitch plus the owner's decision, as one document."""
    return read(bdir / "bet.md").rstrip() + "\n\n" + read(bdir / "decision.md")


def refresh_main() -> str:
    """Bring the pipeline's clone to origin/<base>. Runs inside the temper
    container: the clone is its user's, and the deploy key is mounted there.
    Returns the commit it is at."""
    script = f"""set -e
export GIT_TERMINAL_PROMPT=0
KEY=$(mktemp); trap 'rm -f "$KEY"' EXIT
install -m 600 /app/github-deploy/id_ed25519 "$KEY"
export GIT_SSH_COMMAND="ssh -i $KEY -o IdentitiesOnly=yes -o UserKnownHostsFile=/app/github-deploy/known_hosts -o StrictHostKeyChecking=yes -o BatchMode=yes"
cd {cpath(MAIN_CLONE)}
git fetch -q --prune origin
git checkout -q -B {BASE_BRANCH} origin/{BASE_BRANCH}
git rev-parse HEAD
"""
    r = sh(["docker", "exec", "-i", SERVER_CONTAINER, "sh", "-c", script])
    head = r.stdout.strip().splitlines()[-1]
    log(f"{MAIN_CLONE} at {head[:12]} (origin/{BASE_BRANCH})")
    return head


def plan_snapshot(bet_id: str) -> Path:
    """A fresh detached worktree of origin/<base> for the bet's plan stage to read; its path.

    Made in the server container, like refresh_main, and made again on every call: a bet that plans
    again plans against what its build would start from now. The planners' knowledge folder is the
    one in it (.temper/), so the code and the knowledge they read are the same commit's."""
    snap = PLANS_DIR / f"epd-{bet_id}"
    script = f"""set -e
export GIT_TERMINAL_PROMPT=0
KEY=$(mktemp); trap 'rm -f "$KEY"' EXIT
install -m 600 /app/github-deploy/id_ed25519 "$KEY"
export GIT_SSH_COMMAND="ssh -i $KEY -o IdentitiesOnly=yes -o UserKnownHostsFile=/app/github-deploy/known_hosts -o StrictHostKeyChecking=yes -o BatchMode=yes"
MAIN={cpath(MAIN_CLONE)}
SNAP={cpath(snap)}
git -C "$MAIN" fetch -q --prune origin
git -C "$MAIN" worktree remove --force "$SNAP" 2>/dev/null || rm -rf "$SNAP"
git -C "$MAIN" worktree prune
mkdir -p {cpath(PLANS_DIR)}
git -C "$MAIN" worktree add -q --detach "$SNAP" origin/{BASE_BRANCH}
git -C "$SNAP" rev-parse HEAD
"""
    r = sh(["docker", "exec", "-i", SERVER_CONTAINER, "sh", "-c", script])
    head = r.stdout.strip().splitlines()[-1]
    if not (snap / ".temper" / "README.md").exists():
        die(f"{bet_id}: origin/{BASE_BRANCH} ({head[:12]}) has no .temper/ knowledge folder for the plan "
            f"stage to read; merge it first (RUNBOOK: the knowledge folder)")
    # the commit the plan read, for the build to be told what master changed since (`turn`): the
    # snapshot goes when the run is collected, and a resume at build starts from the same plan
    write(BETS_DIR / bet_id / "plan_base", head + "\n")
    log(f"plan snapshot for {bet_id}: {snap} at {head[:12]} (origin/{BASE_BRANCH})")
    return snap


def drop_plan_snapshot(bet_id: str) -> None:
    """Remove the bet's plan snapshot, once its run is over (the plan itself stays in the bet dir)."""
    snap = cpath(PLANS_DIR / f"epd-{bet_id}")
    r = in_server(f"if [ -d {snap} ]; then git -C {cpath(MAIN_CLONE)} worktree remove --force {snap} "
                  f"&& echo removed; fi; git -C {cpath(MAIN_CLONE)} worktree prune")
    if r.returncode != 0:
        log(f"note: the plan snapshot {snap} was not removed: {r.stderr.strip()[:200]}")
    elif r.stdout.strip():
        log(f"plan snapshot for {bet_id} removed")


def open_bets() -> list[str]:
    """The bets being worked on, oldest first: picked from the backlog and not finished. Candidates
    waiting for the owner's word are not open; they are on file. More than one is open when the
    loop built the next while an earlier one's PR waited at the gate."""
    return [r["bet_id"] for r in ledger_rows() if r["status"] not in TERMINAL and r["status"] not in WAITING]


def open_bet() -> str | None:
    """The latest open bet: what `resume`, `next` and `stage` act on unless told which."""
    bets = open_bets()
    return bets[-1] if bets else None


def waiting_bets() -> list[str]:
    """Candidates on file that the owner has neither listed in the backlog nor rejected."""
    return [r["bet_id"] for r in ledger_rows() if r["status"] in WAITING]


# Bets built side by side (queue task 8, 2026-09-27). Two bets built at the same time changed the
# same files: b034's PR conflicted twice, after b012 and after b025 merged (adjacent lines; the last
# was the imports of api/routes/settings.py), and was merged with master by hand; b013 and b014 fixed
# the same bug in mock_account.py two ways (RETRO gap 6). The conflict check before a wave saw only
# the files a pitch names. Now, once a bet is planned, the files its tasks change are compared with
# every other live bet's: its plan (tasks.json) and what its branch changes (its open PR). Sharing a
# file with a live bet that started planning before it, the bet waits (epd_loop's `turn` node, a
# script: no model) until that bet's PR is merged or closed, then builds on the master of that
# moment and is told what changed there since its plan. Only an earlier bet makes a bet wait, so two
# bets can never wait for each other. The plan stage is told what the other live bets change
# (live_bets_md), so it can reuse or keep clear of their work.
TURN_IGNORED = ("frontend/tests/fixtures/", "docs/reference/")  # test fixtures and generated files
TURN_POLL_S = int(os.environ.get("EPD_TURN_POLL_S", "300"))  # a look every 5 minutes
TURN_ROUND_S = int(os.environ.get("EPD_TURN_ROUND_S", "2700"))  # one node run: 45 min (a script's cap is 1 h)
TURN_LIMIT_H = float(os.environ.get("EPD_TURN_LIMIT_H", "24"))  # then the run stops, for the owner
DEPLOY_KEYS = Path("/app/github-deploy")  # inside the temper container


def counted_files(files) -> set[str]:
    """The files that count for a collision: repo paths, less test fixtures and generated files."""
    out = set()
    for f in files or []:
        f = str(f).strip()
        while f.startswith("./"):
            f = f[2:]
        if f and not f.startswith(TURN_IGNORED):
            out.add(f)
    return out


def planned_files(bet_id: str) -> set[str] | None:
    """The files a bet's plan says its tasks change (tasks.json); None before it is planned."""
    text = read(BETS_DIR / bet_id / "tasks.json")
    if not text.strip():
        return None
    try:
        tasks = json.loads(text)
    except ValueError:
        return None  # being written, or broken: not a plan to compare with yet
    return counted_files(f for t in tasks.get("tasks") or [] if isinstance(t, dict) for f in t.get("files") or [])


def started_key(bet_id: str, st: dict) -> tuple:
    """A bet's place in line: the order the bets started planning in, strict (the id breaks ties).
    A bet started before the start was recorded (plan_started) did start before every bet that has
    one, so it comes first; among those, their loop run's launch orders them."""
    if st.get("plan_started"):
        return (1, st["plan_started"], bet_id)
    return (0, ((st.get("stages") or {}).get("loop") or {}).get("_launched") or "", bet_id)


# Being built: approved and not yet merged, closed or stopped. A stopped or failed build waits for the
# owner (resume or kill) and does not hold other bets up; a shipped one is on master already.
LIVE = {"approved", "running", "tasked", "built", "pr_opened"}


def still_colliding(info: dict) -> bool:
    """A bet whose changes can still meet another's: being built, or its PR open and not merged. A
    merged bet's changes are master's; the loop records the merge when the owner's word on the PR
    comes through its gate (status shipped, ship.merged)."""
    if info.get("status") not in LIVE:
        return False
    return not (((info.get("state") or {}).get("stages") or {}).get("ship") or {}).get("merged")


def blockers(me: str, bets: dict[str, dict]) -> list[dict]:
    """The live bets that started planning before `me` and change a file `me` changes, oldest first,
    each with the files they share. One still planning (no plan yet: `files` None) is listed too,
    with `planning` true: which files it will change is not known until its plan is written.
    `bets`: bet id -> {status, state, title, files}, `me` among them (bets_in_line). Pure, so the
    wait, the tests and the dry run on past bets share it."""
    mine = bets[me]
    here = started_key(me, mine["state"])
    out = []
    for b, info in sorted(bets.items(), key=lambda kv: started_key(kv[0], kv[1]["state"])):
        if b == me or not started_key(b, info["state"]) < here or not still_colliding(info):
            continue
        head = {"bet_id": b, "title": info.get("title") or "", "status": info.get("status") or ""}
        if info["files"] is None:
            out.append({**head, "files": [], "planning": True})
            continue
        # counted_files again here, so fixtures and generated files never count, however the sets were made
        shared = counted_files(mine["files"] or ()) & counted_files(info["files"])
        if shared:
            out.append({**head, "files": sorted(shared)})
    return out


def turn_git(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    """git in the pipeline's clone, from inside the temper container (the `turn` node): the clone
    is the container user's."""
    return subprocess.run(["git", "-C", cpath(MAIN_CLONE), *args], text=True, capture_output=True, env=env)


def turn_fetch() -> str:
    """Fetch origin into the pipeline's clone with the deploy key, as refresh_main does, from inside
    the container. "" when it worked, else why not: a failed fetch leaves the last one's refs."""
    key = DEPLOY_KEYS / GH_REPO / "id_ed25519"
    if not key.exists():
        key = DEPLOY_KEYS / "id_ed25519"
    if not key.exists():
        return f"no deploy key in {DEPLOY_KEYS}"
    fd, tmp = tempfile.mkstemp()
    try:
        os.write(fd, key.read_bytes())
        os.close(fd)
        os.chmod(tmp, 0o600)
        ssh = (f"ssh -i {tmp} -o IdentitiesOnly=yes -o UserKnownHostsFile={DEPLOY_KEYS}/known_hosts "
               "-o StrictHostKeyChecking=yes -o BatchMode=yes")
        r = turn_git("fetch", "-q", "--prune", "origin",
                     env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": ssh})
        return "" if r.returncode == 0 else (r.stderr.strip() or f"exit {r.returncode}")[:300]
    finally:
        os.unlink(tmp)


def branch_files(bet_id: str, st: dict) -> set[str]:
    """What a live bet's branch changes against master: its open PR, or its build so far (from the
    `turn` node, whose clone holds both)."""
    branch = ((st.get("stages") or {}).get("ship") or {}).get("branch") or f"epd-{bet_id}"
    for ref in (f"origin/{branch}", branch):
        if turn_git("rev-parse", "-q", "--verify", f"{ref}^{{commit}}").returncode == 0:
            r = turn_git("diff", "--name-only", f"origin/{BASE_BRANCH}...{ref}")
            if r.returncode == 0:
                return counted_files(r.stdout.split())
    return set()


def bets_in_line(with_branches: bool = False) -> dict[str, dict]:
    """Every bet on the ledger, as blockers() reads them: the ledger's status, state.json, title,
    and the files it changes -- its plan's, and with ``with_branches`` (the `turn` node) what the
    branch of a live one changes too."""
    out = {}
    for row in ledger_rows():
        b = row["bet_id"]
        info = {"status": row.get("status") or "", "state": load_state(b), "title": row.get("title") or "",
                "files": planned_files(b)}
        if with_branches and still_colliding(info):
            branch = branch_files(b, info["state"])
            if branch:
                info["files"] = (info["files"] or set()) | branch
        out[b] = info
    return out


def live_bets_md(me: str) -> str:
    """The other bets being built, for the plan stage: id, title, the files their plans change.
    Markdown, "" when there are none."""
    lines = []
    for b, info in bets_in_line().items():
        if b != me and still_colliding(info) and info["files"]:
            lines.append(f"- {b} ({info['status']}): {info['title']}\n"
                         f"  its plan changes: {', '.join(sorted(info['files']))}")
    return "\n".join(lines)


def master_moved_note(base: str, head: str, moved: set[str], mine: set[str], waited_for: list[str]) -> str:
    """What the build is told when master moved between its plan and its start."""
    if not moved:
        return ""
    ours, others = sorted(moved & mine), sorted(moved - mine)
    after = f", after it waited for {', '.join(waited_for)}" if waited_for else ""
    text = (f"\n\nMaster moved since this bet was planned: the plan read the code at {base[:12]}, and your "
            f"worktree starts from origin/{BASE_BRANCH} at {head[:12]}{after}. ")
    if ours:
        text += (f"Files this plan's tasks change that changed on master since: {', '.join(ours)}. Before you "
                 f"edit one of them, read it as it is now: the plan's line numbers and quoted code for it may be "
                 f"out of date, and what another bet changed there is kept, not undone. ")
    if others:
        shown = others[:40]
        more = f" and {len(others) - len(shown)} more" if len(others) > len(shown) else ""
        text += f"Other files that changed: {', '.join(shown)}{more}."
    return text.rstrip()


def cmd_turn(bet_id: str) -> None:
    """epd_loop's `turn` node, in the temper container: wait while a live bet that started planning
    before this one changes a file this one's plan changes; then say what master changed since the
    plan. One JSON line out: waiting (the node's loop_condition: it runs again), blockers,
    waited_for, master_moved, and task_description, the build's, with a paragraph on master added.
    The wait is kept in the bet's turn.json; past TURN_LIMIT_H hours of it the node fails, and the
    run stops for the owner."""
    def note(msg: str) -> None:
        print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", file=sys.stderr, flush=True)

    desc = os.environ.get("EPD_TURN_DESCRIPTION", "")
    snap = os.environ.get("EPD_TURN_SNAPSHOT") or cpath(PLANS_DIR / f"epd-{bet_id}")
    record = BETS_DIR / bet_id / "turn.json"
    try:
        prev = json.loads(read(record) or "{}")
    except ValueError:
        prev = {}
    since = prev.get("since") if not prev.get("cleared") else None
    waited_for = [] if prev.get("cleared") else list(prev.get("waited_for") or [])
    failed = turn_fetch()
    if failed:
        note(f"git fetch failed ({failed}); going on with the refs the clone has")
    start = time.monotonic()
    while True:
        bets = bets_in_line(with_branches=True)
        if bet_id not in bets:
            bets[bet_id] = {"status": "running", "state": load_state(bet_id), "title": "", "files": set()}
        bets[bet_id]["files"] = planned_files(bet_id) or set()  # its own plan: its branch is not built yet
        blocking = blockers(bet_id, bets)
        now = dt.datetime.now(dt.UTC)
        if not blocking:
            break
        since = since or now.isoformat(timespec="seconds")
        waited_for = list(dict.fromkeys(waited_for + [b["bet_id"] for b in blocking]))
        write(record, json.dumps({"since": since, "checked": now.isoformat(timespec="seconds"),
                                  "blockers": blocking, "waited_for": waited_for}, indent=2))
        what = "; ".join(f"{b['bet_id']} (" + ("still planning" if b.get("planning") else
                                                f"{b['status']}: {', '.join(b['files'])}") + ")"
                         for b in blocking)
        hours = (now - dt.datetime.fromisoformat(since)).total_seconds() / 3600
        if hours >= TURN_LIMIT_H:
            print(json.dumps({"waiting": False, "gave_up": True, "blockers": blocking, "since": since}))
            die(f"{bet_id} has waited {hours:.0f} h for {what}: they change the same files. Decide that bet "
                f"(merge or close its PR, or stop it), then `epd_loop.py resume --bet {bet_id}`: it checks "
                f"again and builds.")
        if time.monotonic() - start + TURN_POLL_S > TURN_ROUND_S:
            note(f"still waiting for {what}; the node runs again")
            print(json.dumps({"waiting": True, "blockers": blocking, "since": since, "waited_for": waited_for,
                              "master_moved": [], "task_description": desc}))
            return
        note(f"waiting for {what} (since {since[:16]}Z)")
        time.sleep(TURN_POLL_S)

    if since:
        failed = turn_fetch()  # master moved while it waited: build on what it is now
        if failed:
            note(f"git fetch failed ({failed}); master is as the last fetch left it")
    base = read(BETS_DIR / bet_id / "plan_base").strip()
    if not base:  # planned before plan_base was kept: the snapshot, while the run lives
        r = subprocess.run(["git", "-C", snap, "rev-parse", "HEAD"], text=True, capture_output=True)
        base = r.stdout.strip() if r.returncode == 0 else ""
    head = turn_git("rev-parse", f"origin/{BASE_BRANCH}").stdout.strip()
    moved: set[str] | None = None
    if base and head:
        diff = turn_git("diff", "--name-only", base, head)
        if diff.returncode == 0:
            moved = counted_files(diff.stdout.split())
    if moved is None:
        note(f"what master changed since the plan is not known (plan commit {base[:12] or 'not kept'})")
    else:
        desc += master_moved_note(base, head, moved, planned_files(bet_id) or set(), waited_for)
    now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    write(record, json.dumps({"since": since, "cleared": now, "waited_for": waited_for,
                              "master_moved": sorted(moved or [])}, indent=2))
    waited = round((dt.datetime.now(dt.UTC) - dt.datetime.fromisoformat(since)).total_seconds() / 60) if since else 0
    note(f"clear: {'waited ' + str(waited) + ' min for ' + ', '.join(waited_for) if waited_for else 'no live bet shares its files'}"
         f"; master moved in {len(moved or [])} file(s) since the plan")
    print(json.dumps({"waiting": False, "blockers": [], "waited_for": waited_for, "waited_min": waited,
                      "master_moved": sorted(moved or []), "task_description": desc}))


# ---- the merge nudge (queue task 12) ------------------------------------------------------------
# A bet that shares files with an earlier one waits in its `turn` node until that bet's PR is merged
# or closed. On past bets most of that waiting would have been on the owner's merge gate (one PR
# waited two days). So when a bet has waited NUDGE_AFTER_H hours on a PR at the gate, the owner gets
# a Slack message naming the PR and the bets behind it: once per PR, then every NUDGE_EVERY_H hours
# while bets still wait on it. A script on the host (`nudge`, a timer): the turn node runs in the
# container, where temper's Bash tool keeps every *_TOKEN out of a script's reach, rightly.
NUDGE_AFTER_H = float(os.environ.get("EPD_NUDGE_AFTER_H", "2"))
NUDGE_EVERY_H = float(os.environ.get("EPD_NUDGE_EVERY_H", "24"))
# A turn.json that says waiting but was not checked for this long belongs to a run that is gone.
NUDGE_FRESH_MIN = float(os.environ.get("EPD_NUDGE_FRESH_MIN", "30"))
NUDGES = LOOP_DIR / "nudges.json"  # PR number -> {first, last, bet}: what the owner was told, and when
# The same Slack as temper's restart notices (temper-deploy): temper's bot, the owner's DM.
OWNER_SLACK_DM = os.environ.get("EPD_OWNER_SLACK_DM", "U0BDD2J0DAQ")
TEMPER_ENV = Path(os.environ.get("EPD_TEMPER_ENV", Path(__file__).resolve().parents[3] / ".env"))


def at_the_gate(info: dict) -> dict | None:
    """A bet's PR waiting at the owner's merge gate (its ship record: pr, pr_number, title, at), or
    None: no PR yet, or merged, or the bet is no longer at the gate."""
    if info.get("status") != "pr_opened":
        return None
    ship = ((info.get("state") or {}).get("stages") or {}).get("ship") or {}
    return ship if ship.get("pr_number") and not ship.get("merged") else None


def nudges_due(waits: dict[str, dict], bets: dict[str, dict], sent: dict,
               now: dt.datetime) -> tuple[list[dict], dict]:
    """Which PRs to tell the owner about now. Pure, so the tests drive it.

    `waits`: bet id -> its turn.json, for bets waiting now. `bets`: bet id -> {status, state, title}
    (bets_in_line). `sent`: nudges.json. A waiting bet counts for a PR from the later of its wait's
    start and the PR's opening; it needs NUDGE_AFTER_H hours of that. One message per PR, whatever
    the number of bets behind it; again after NUDGE_EVERY_H hours. Returns the messages (pr, pr_number,
    bet, title, waiting: [{bet_id, hours, files}]) and the record to keep: only PRs bets still wait on,
    so a PR that stops holding anyone is forgotten."""
    groups: dict[str, dict] = {}
    for b, rec in sorted(waits.items()):
        since = parse_time(rec.get("since"))
        if since is None:
            continue
        for blk in rec.get("blockers") or []:
            ship = at_the_gate(bets.get(blk.get("bet_id"), {}))
            if not ship:
                continue  # still building or planning: nothing for the owner to do
            start = max(since, parse_time(ship.get("at")) or since)
            hours = (now - start).total_seconds() / 3600
            if hours < NUDGE_AFTER_H:
                continue
            key = str(ship["pr_number"])
            g = groups.setdefault(key, {"pr": ship.get("pr") or "", "pr_number": ship["pr_number"],
                                        "bet": blk["bet_id"], "title": ship.get("title") or blk.get("title") or "",
                                        "waiting": []})
            g["waiting"].append({"bet_id": b, "hours": hours, "files": list(blk.get("files") or [])})
    due, keep = [], {}
    stamp = now.isoformat(timespec="seconds")
    for key, g in groups.items():
        last = parse_time((sent.get(key) or {}).get("last"))
        if last is None or (now - last).total_seconds() / 3600 >= NUDGE_EVERY_H:
            due.append(g)
            keep[key] = {"first": (sent.get(key) or {}).get("first") or stamp, "last": stamp, "bet": g["bet"]}
        else:
            keep[key] = sent[key]
    return due, keep


def parse_time(value) -> dt.datetime | None:
    """An ISO time as written here (UTC, with or without the offset), or None."""
    if not value:
        return None
    try:
        t = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.UTC)


def nudge_text(g: dict) -> str:
    """The owner's message for one PR: which PR, and who waits on it for what.

    Since 2026-09-29 the autopilot merges every ready bet PR itself (the owner: "You merge them
    all"; ~/epd-autopilot/approve_pr.py), within half an hour of CI on the task-10 bets. So a PR
    that bets have waited on for 2 hours is one it could not merge: CI failed, it no longer merges
    cleanly, or a prod blackout. The message says so, rather than asking him to merge from his gate
    (queue task 12's study, ~/epd-autopilot/collide/waits.md).
    """
    def hours(h: float) -> str:
        return f"{h:.0f} h" if h < 48 else f"{h / 24:.0f} days"

    def files(fs: list[str]) -> str:
        return ", ".join(fs[:3]) + (f" and {len(fs) - 3} more" if len(fs) > 3 else "")

    n = len(g["waiting"])
    who = "; ".join(f"{w['bet_id']}, for {hours(w['hours'])} (both change {files(w['files'])})"
                    for w in g["waiting"])
    return (f"{n} bet{'s' if n > 1 else ''} wait{'' if n > 1 else 's'} on PR #{g['pr_number']}, not merged yet: "
            f"{g['title'] or g['bet']}\nWaiting: {who}.\nThe autopilot merges it once CI passes and it merges "
            f"cleanly; if it is stuck, merge or close it and they build on the new master: {g['pr']}")


def tell_owner(text: str) -> bool:
    """A Slack DM to the owner from temper's bot, as temper-deploy sends its notices. False (and a
    log line) when it could not be sent; it never stops the caller."""
    token = ""
    for line in read(TEMPER_ENV).splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "SLACK_BOT_TOKEN":
            token = value.strip().strip('"').strip("'")
    if not token or not OWNER_SLACK_DM:
        log(f"no Slack token in {TEMPER_ENV} or no owner id: not sent")
        return False

    def slack(method: str, **fields):
        req = urllib.request.Request(f"https://slack.com/api/{method}", data=json.dumps(fields).encode(),
                                     headers={"Authorization": f"Bearer {token}",
                                              "Content-Type": "application/json; charset=utf-8"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            reply = json.load(resp)
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error", "unknown Slack error"))
        return reply

    try:
        channel = slack("conversations.open", users=OWNER_SLACK_DM)["channel"]["id"]
        slack("chat.postMessage", channel=channel, text=text, unfurl_links=False)
        return True
    except Exception as exc:  # noqa: BLE001 - a failed DM is logged and tried again next time
        log(f"Slack DM failed: {exc}")
        return False


def waiting_now(now: dt.datetime) -> dict[str, dict]:
    """Bet id -> turn.json, for the bets whose `turn` node is waiting now: not cleared, and checked
    within NUDGE_FRESH_MIN minutes (the node looks every 5), so a stopped run's record is left out."""
    out = {}
    for record in sorted(BETS_DIR.glob("b*/turn.json")):
        try:
            rec = json.loads(read(record) or "{}")
        except ValueError:
            continue
        checked = parse_time(rec.get("checked"))
        if rec.get("cleared") or not rec.get("since") or checked is None:
            continue
        if (now - checked).total_seconds() / 60 <= NUDGE_FRESH_MIN:
            out[record.parent.name] = rec
    return out


def cmd_nudge(test: bool = False) -> None:
    """Tell the owner about PRs at his merge gate that bets have waited on (see nudges_due). With
    `test`, send one message saying what a nudge looks like, and record nothing."""
    if test:
        text = ("Test of the merge nudge (queue task 12). When a bet has waited 2 hours on a PR at your merge "
                "gate, you get a message like this, naming the PR and the bets behind it, then one a day while "
                "they still wait. Nothing is waiting now.")
        log("sent" if tell_owner(text) else "not sent")
        return
    now = dt.datetime.now(dt.UTC)
    waits = waiting_now(now)
    try:
        sent = json.loads(read(NUDGES) or "{}")
    except ValueError:
        sent = {}
    if not waits and not sent:
        return
    due, keep = nudges_due(waits, bets_in_line(), sent, now)
    for g in due:
        if tell_owner(nudge_text(g)):
            log(f"told the owner: PR #{g['pr_number']} holds {', '.join(w['bet_id'] for w in g['waiting'])}")
        else:  # not sent: keep the old record, so the next run tries again
            key = str(g["pr_number"])
            if key in sent:
                keep[key] = sent[key]
            else:
                keep.pop(key, None)
    if keep != sent:
        write(NUDGES, json.dumps(keep, indent=2))


def new_bet_ids(n: int) -> list[str]:
    """The next `n` bet ids, after everything on the ledger or on disk."""
    ids, k = [], len(ledger_rows()) + 1
    while len(ids) < n:
        if not (BETS_DIR / f"b{k:03d}").exists():
            ids.append(f"b{k:03d}")
        k += 1
    return ids


def previous_bet_id(exclude: str = "") -> str | None:
    """The most recently measured bet: the one whose outcome was written last.

    By the outcome file's time, not by position on the ledger: ids are handed out five at a time
    now and taken in the owner's order, so the last row is not the last thing that happened.
    """
    done = [r["bet_id"] for r in ledger_rows()
            if r["bet_id"] != exclude and r["status"] in TERMINAL - {"rejected", "closed", "changes_requested"}]
    with_outcome = [(b, (BETS_DIR / b / "outcome.md").stat().st_mtime) for b in done if (BETS_DIR / b / "outcome.md").exists()]
    return max(with_outcome, key=lambda t: t[1])[0] if with_outcome else None


def previous_outcome(exclude: str = "") -> str:
    """The outcome of the most recently measured bet."""
    prev = previous_bet_id(exclude)
    return read(BETS_DIR / prev / "outcome.md") if prev else ""


#: Sections of an outcome that describe work the last bet did not finish. The
#: bet agent gets these verbatim: a ledger row saying "kept" is not enough to
#: carry "this shipped but nobody ever saw it run" into the next decision.
UNFINISHED_SECTIONS = ("Threshold", "Unverified", "Was this the right threshold", "For the next iteration")


def unfinished_business(exclude: str = "") -> str:
    """What the last measured bet left undone, in its own words.

    b001 shipped both halves of an either/or invariant and could only walk
    one: the measurement said so in prose, the ledger said "kept", and the
    agent choosing the next bet saw only the ledger. This is the repair.
    """
    prev = previous_bet_id(exclude)
    if not prev:
        return ""
    text = read(BETS_DIR / prev / "outcome.md")
    if not text:
        return ""
    wanted, keep, out = {s.lower() for s in UNFINISHED_SECTIONS}, False, [f"From bet {prev}:", ""]
    for line in text.splitlines():
        if line.startswith("## "):
            keep = line[3:].strip().rstrip(":").lower() in wanted
        if keep:
            out.append(line)
    st = load_state(prev)
    m = st["stages"].get("measure") or st["stages"].get("loop") or {}
    if m.get("vacuous_criteria"):
        out += ["", f"({m['vacuous_criteria']} of its success criteria were vacuous: the situation each "
                    f"described never arose on the measured build, so nothing tested them.)"]
    return "\n".join(out).strip()


# ---------------------------------------------------------------- proposal --
#
# One proposal is one round: a dev stack of main, three walks, a report, and one to five candidate
# bets written into slots made ahead of the run. The round's record (reports/<round>/round.json)
# is this driver's; the report and the pitches are the agents'. Nothing in a round is a decision:
# the owner decides afterwards, on disk, by listing bets in backlog.md.

def round_ids() -> list[str]:
    return sorted(p.name for p in REPORTS_DIR.glob("r[0-9][0-9][0-9]") if p.is_dir())


def round_path(round_id: str) -> Path:
    return REPORTS_DIR / round_id / "round.json"


def load_round(round_id: str) -> dict:
    p = round_path(round_id)
    return json.loads(p.read_text()) if p.exists() else {"round_id": round_id}


def save_round(rd: dict) -> None:
    write(round_path(rd["round_id"]), json.dumps(rd, indent=2, default=str))


def new_round_id() -> str:
    ids = round_ids()
    n = int(ids[-1][1:]) + 1 if ids else 1
    return f"r{n:03d}"


def open_rounds() -> list[str]:
    """Proposal runs submitted and not yet collected (nor given up on), oldest first. Usually one;
    `propose --count N` puts N out side by side."""
    out = []
    for rid in round_ids():
        rd = load_round(rid)
        if rd.get("_run_id") and not rd.get("_collected") and not rd.get("_failed"):
            out.append(rid)
    return out


def open_round() -> str | None:
    """The latest proposal run submitted and not yet collected (and not given up on)."""
    rounds = open_rounds()
    return rounds[-1] if rounds else None


def round_of(bet_id: str) -> str:
    """Which proposal round this bet came out of.

    bet.json is the obvious place and the first one asked, but it is not the only record and
    for a while it was not a reliable one: the ship stage used to rewrite that file from the
    four words it had, dropping `round` from every bet it shipped. state.json keeps the same
    fact in two places and no stage overwrites it, so it is asked next. Bets proposed before
    rounds existed have no round at all, and say so with an empty string."""
    bet = json.loads(read(BETS_DIR / bet_id / "bet.json") or "{}")
    if bet.get("round"):
        return str(bet["round"])
    st = json.loads(read(BETS_DIR / bet_id / "state.json") or "{}")
    return str(st.get("round") or (st.get("stages", {}).get("bet") or {}).get("round") or "")


def report_path_for(bet_id: str) -> Path:
    """The report a bet came out of: its round's, or (bets before rounds) the one beside it.

    Returns the path that should hold the report, whether or not it does; callers that are
    about to spend a stage on it should check. Where both are possible, an existing file wins
    over a nominal one -- a bet whose round record went missing still has its own copy."""
    beside = BETS_DIR / bet_id / "report.md"
    rnd = round_of(bet_id)
    if rnd:
        of_round = REPORTS_DIR / rnd / "report.md"
        if of_round.exists() or not beside.exists():
            return of_round
    return beside


def pitch_section(text: str, heading: str) -> str:
    """The body of a `## <heading>` section of a pitch, up to the next `##`; empty when it has none."""
    m = re.search(rf"^##\s+{heading}\s*\n(.*?)(?=^##\s|\Z)", text, re.M | re.S)
    return m.group(1).strip() if m else ""


def pitch_fields(path: Path) -> dict:
    """Title and invariant as they stand in the pitch. The owner edits the file; this is how the
    edit reaches the record (decision.md, the PR body) without a second place to type it.

    A pitch from the pitch stage (epd_bet v6) is the whole record: its run returns no threshold,
    problem or appetite beside it, so those are read here too, when the pitch has them -- the
    threshold from the paragraph that starts `Threshold:` under Success (bold or not; the writers
    write both, and some put the text on the next line), the problem's first paragraph, and the
    appetite's first number of hours."""
    text = read(path)
    out: dict = {}
    m = re.search(r"^#\s+Bet\s+\S+:\s*(.+?)\s*$", text, re.M) or re.search(r"^#\s+(.+?)\s*$", text, re.M)
    if m:
        out["title"] = m.group(1).strip()
    body = " ".join(ln.strip() for ln in pitch_section(text, "Invariant").splitlines() if ln.strip())
    if body:
        out["invariant"] = body
    m = re.search(r"^[ \t]*(?:\*\*)?Threshold(?:\*\*)?[ \t]*:[ \t]*(?:\*\*)?(.*?)(?=\n[ \t]*\n|\Z)",
                  pitch_section(text, r"Success\b.*?"), re.M | re.S | re.I)
    if m and m.group(1).strip():
        out["threshold"] = " ".join(m.group(1).split())
    problem = pitch_section(text, "Problem").split("\n\n")[0].strip()
    if problem:
        out["problem"] = " ".join(problem.split())
    m = re.search(r"(\d+(?:\.\d+)?)\s*hours?\b", pitch_section(text, "Appetite"))
    if m:
        out["appetite_hours"] = float(m.group(1)) if "." in m.group(1) else int(m.group(1))
    return out


def code_snapshot(head: str) -> Path:
    """The product's code at `head`, extracted once per commit under CODE_DIR; its path.

    What the pitch stage's lenses and checks read (epd_bet v6): the code a build of the round's bets
    would start from, without .git, so nothing in it moves while they read. Extracted in the server
    container from MAIN_CLONE (its user's clone, like refresh_main). A partial copy from a failed
    extraction is never used: the copy is made beside the target and renamed into place."""
    snap = CODE_DIR / head[:12]
    if snap.is_dir():
        return snap
    mkdir_shared(CODE_DIR)
    script = f"""set -e
SNAP={cpath(snap)}
rm -rf "$SNAP.part"; mkdir -p "$SNAP.part"
git -C {cpath(MAIN_CLONE)} archive {head} | tar -x -C "$SNAP.part"
mv "$SNAP.part" "$SNAP"
"""
    sh(["docker", "exec", "-i", SERVER_CONTAINER, "sh", "-c", script])
    if not snap.is_dir():
        die(f"the code at {head[:12]} was not extracted to {snap}")
    log(f"code at {head[:12]} for the pitch stage: {snap}")
    return snap


def no_bets_on_file() -> str:
    """The problems the pitch stage found not real, one line each: slot, title and its reason.

    epd_problems treats them as on file, so a problem judged not real is not pitched again every
    round unless the report answers the reason."""
    lines = []
    for d in sorted(BETS_DIR.glob("b[0-9][0-9][0-9]")):
        if (d / "no_bet.md").exists():
            text = read(d / "no_bet.md")
            m = re.search(r"^#\s+(.+?)\s*$", text, re.M)
            why = pitch_section(text, "Why no bet")
            lines.append(f"- {d.name}: {m.group(1) if m else '(untitled)'} -- no bet: {' '.join(why.split())}")
    return "\n".join(lines)


def rounds_walking() -> list[str]:
    """Open rounds whose walkers may still be on the paper account: the run's `report` stage (the
    walks, and the report written from them) has not ended. The bet stage after it reads files, not
    the account, so a round that has got that far no longer holds the next one back."""
    busy = []
    for rnd in open_rounds():
        info = get_run(load_round(rnd)["_run_id"])
        if info.get("status") not in ("running", "pending"):
            continue
        report = next((n for n in info.get("nodes") or [] if n.get("name") == "report"), {})
        if report.get("status") not in ("completed", "failed", "skipped", "cancelled"):
            busy.append(rnd)
    return busy


ARMED_LOG = LOOP_DIR / "propose-when-open.log"


def arm_proposal(at: dt.datetime, why: str, focus: str, keep: bool, lens: str = "") -> None:
    """Run `propose --when-open` again at `at`, from a transient systemd timer, and return.

    The unit is named for the minute it fires, so systemd itself refuses a second round armed for
    the same open: the two would walk the one account at the same time."""
    unit = f"epd-propose-{at.astimezone():%Y%m%d-%H%M}"
    argv = [sys.executable, str(Path(__file__).resolve()), "propose", "--when-open"]
    if focus:
        argv += ["--focus", focus]
    if lens:
        argv += ["--lens", lens]
    if keep:
        argv.append("--keep")
    # Only what this driver reads goes into the unit: a token or a database URL in the caller's
    # environment has no business in a unit file.
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "AGENT_TOOLS_HOME", "TEMPER_API") or k.startswith("EPD_")}
    cmd = ["systemd-run", "--user", f"--unit={unit}",
           f"--on-calendar={at.astimezone(dt.UTC):%Y-%m-%d %H:%M:%S} UTC", "--timer-property=AccuracySec=1s",
           f"--working-directory={Path.cwd()}",
           f"--property=StandardOutput=append:{ARMED_LOG}", f"--property=StandardError=append:{ARMED_LOG}"]
    cmd += [f"--setenv={k}={v}" for k, v in sorted(env.items())]
    r = subprocess.run(cmd + argv, capture_output=True, text=True)
    if r.returncode != 0:
        die(f"{why}, and the round could not be armed for {local_time(at)}: "
            f"{(r.stderr or r.stdout).strip()[:300]} (`systemctl --user list-timers 'epd-propose-*'` "
            f"shows what is armed)")
    log(f"{why}: the round is armed for {local_time(at)}{f' (focus: {focus})' if focus else ''}")
    log(f"   {unit}.timer; its output goes to {ARMED_LOG}; `systemctl --user stop {unit}.timer` disarms it")


def cmd_propose(keep: bool, wait: bool, alongside: bool = False, focus: str = "", when_open: bool = False,
                after_close: bool = False, lens: str = "") -> None:
    """One proposal, as one temper run: the walks, the report, a pitch per problem not on file. No gate.

    Two things stay on this side, because neither is part of the proposal's reasoning: the stack
    the walkers need (the ssh key that can stand one up belongs to the host) and the slot
    directories the pitches go into (the container's user cannot make a directory the host can
    then write its records into). `collect` puts the candidates on the ledger when the run is done;
    the owner's list is backlog.md.

    The walkers trade the Alpaca paper account (PAPER_EMAIL), so a round starts only while the
    market is open with MARKET_MIN_LEFT_MIN to spare, and never while another round's walkers are
    on the account. Nothing is made -- no slot, no stack, no run -- before both are true.

    `alongside`: another proposal may be out, and this one starts once that one's walkers are done.

    `when_open`: if the market is shut, or closes too soon, arm the round for the next open (plus
    OPEN_DELAY_MIN) instead of refusing.

    `focus`: the part of the product this round's walkers stay in (the personas are designed
    inside it). Empty: wherever the goals and the last outcome send them.

    `after_close`: walk now, with the market shut (after_close_window): every node is told
    (market_state "shut"), the walkers place no orders, and the jobs are the evening's.

    `lens`: who walks, when the owner asks for someone other than the user the profile describes --
    2026-09-23: "from lens of people that doesn't [know] anything about trading". Every persona is
    that kind of person and knows only what the lens allows; the walkers, the report and the bet
    writer are told, so a word such a person cannot follow counts as friction and not as "the
    owner knows that". Empty: the profile's user.
    """
    focus = " ".join(focus.split())
    lens = " ".join(lens.split())
    require_tools("standee", "docker", "git", "ssh")
    if not read(REACH_PATH).strip():
        die(f"{REACH_PATH} is missing or empty: the pitch stage's checkers are planned from it (what they can "
            f"reach, as whom, when). Write it first (RUNBOOK: the reach sheet); nothing was started")
    if open_round() and not alongside:
        die(f"proposal {open_round()} is still out; `collect` it first")
    walking = rounds_walking()
    if walking:
        die(f"proposal {walking[-1]}'s walkers are still on the paper account: every walker trades that one "
            f"account, so rounds take turns. Start this one once its walks are done.")
    if after_close:
        ok, why = after_close_window()
        if not ok:
            die(f"{why}; nothing was started")
    else:
        ok, why, at = market_window()
        if not ok:
            if when_open:
                arm_proposal(at, why, focus, keep, lens)
                return
            die(f"{why}. The walkers trade the Alpaca paper account, which fills orders only while the market "
                f"is open; nothing was started. `propose --when-open` arms the round for {local_time(at)}; "
                f"`propose --after-close` walks now, with the market shut and no orders.")
    market_state = "shut" if after_close else "open"
    round_id = new_round_id()
    rdir = REPORTS_DIR / round_id
    mkdir_shared(rdir)
    slots = new_bet_ids(SLOTS)
    for b in slots:
        mkdir_shared(BETS_DIR / b)
    try:
        head = refresh_main()
        code = code_snapshot(head)
        env, url = standee_up(MAIN_CLONE, f"epd-{round_id}", "12h")
    except BaseException:
        # Nothing was started, so the round's id and its slots are given back: left behind, the empty
        # directories would number the next round and its bets past them (2026-09-23 21:45 PT, a
        # gateway reload that hung left r009 and b047-b051 empty). Only empty ones are removed.
        for d in (*(BETS_DIR / b for b in slots), rdir):
            try:
                d.rmdir()
            except OSError:
                pass
        raise
    rd = {"round_id": round_id, "env": env, "url": url, "base_head": head, "slots": slots, "focus": focus,
          "lens": lens, "market_state": market_state,
          "_launched": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
    save_round(rd)
    wait_for_url(url)
    paper_login_on(env, url, WALK_ACCOUNT)
    preflight_login(url, emails=(PAPER_EMAIL,),
                    likely=f"the seed makes {PAPER_EMAIL} only when the stack is stood up with the paper keys "
                           f"in {PAPER_KEYS_FILE}. Check they are there, `standee down` the stack and propose again")
    account = paper_account_state(WALK_ACCOUNT)
    inputs = {
        "round_id": round_id,
        "report_path": cpath(rdir / "report.md"),
        "bets_dir": cpath(BETS_DIR),
        "slots": " ".join(slots),
        "goals": read(LOOP_DIR / "goals.md"),
        "profile": read(LOOP_DIR / "profile.md"),
        "last_outcome": previous_outcome(),
        "unfinished": unfinished_business(),
        "bets_tsv": read(LEDGER),
        "no_bets": no_bets_on_file(),
        # What the pitch stage reads (epd_bet v6): the code the round's bets would be built from, and
        # the same reach sheet and checker configs the plan stage is given.
        "code_dir": cpath(code),
        "reach": read(REACH_PATH),
        "qa_config_path": "/app/configs/epd/agents/task_verify.yaml",
        "measure_config_path": "/app/configs/epd/agents/epd_measure.yaml",
        "app_url": url,
        "env_name": env,
        # All three walkers sign in to the paper login, one after another.
        "paper_email": PAPER_EMAIL,
        "password": QA_PASSWORD,
        "account_state": account,
        "market": why,
        "market_state": market_state,
        "focus": focus,
        "lens": lens,
    }
    log(f"== {round_id}: proposal (walks, report, a pitch stage per problem, up to {SLOTS}, "
        f"into {slots[0]}-{slots[-1]}) ==")
    log(f"   {why}; the walkers take turns on {PAPER_EMAIL} (the Alpaca paper account)"
        + ("; after the close: they place no orders" if after_close else ""))
    if focus:
        log(f"   focus: {focus}")
    if lens:
        log(f"   lens: {lens}")
    if wait:
        # the walks, then up to SLOTS pitch stages, 4 at once, each about half an hour
        out = run_workflow("epd_propose", inputs, workspace=LOOP_WORKSPACE, timeout=5 * 3600)
        finish_round(rd, out, keep)
        return
    rid = post_run("epd_propose", inputs, LOOP_WORKSPACE)
    rd["_run_id"] = rid
    save_round(rd)
    log(f"epd_propose → run {rid}")
    log("   it is temper's now; `epd_loop.py collect` puts the candidates on the ledger once it is done")


def cmd_propose_many(count: int | None, keep: bool, focuses: list[str] | tuple[str, ...] = (),
                     when_open: bool = False, after_close: bool = False, lens: str = "") -> None:
    """A proposal now, whatever else is out -- or, `when_open`, at the next open if the market is shut.

    `run --propose` is a turn of the loop: it collects first, and a proposal still out or a bet
    that failed stops it. This is the owner asking for more candidates now, whatever else is out
    -- a failed bet makes the product's friction no less worth finding.

    Rounds used to run side by side (`--count N`, a `--focus` each). Every walker now trades the
    one Alpaca paper account, and rounds walking at once would move each other's book, so there is
    one round at a time: asking for more is refused, not quietly cut to one.
    """
    focuses = [f for f in (" ".join(f.split()) for f in focuses) if f]
    if count is None:
        count = len(focuses) or 1
    if count < 1:
        die("--count must be 1 or more")
    if count > 1 or len(focuses) > 1:
        die(f"{max(count, len(focuses))} rounds asked for, and rounds take turns now: every walker trades the "
            f"one Alpaca paper account. Propose one; the next can start once its walks are done.")
    if when_open and after_close:
        die("--when-open waits for the market; --after-close walks with it shut: one or the other")
    cmd_propose(keep, wait=False, alongside=True, focus=focuses[0] if focuses else "", when_open=when_open,
                after_close=after_close, lens=lens)


def collect_round(round_id: str, keep: bool) -> bool:
    """Record what a proposal run produced. True when it was collected (now or before)."""
    rd = load_round(round_id)
    if rd.get("_collected"):
        return True
    rid = rd["_run_id"]
    info = get_run(rid)
    status = info.get("status")
    if status in ("running", "pending"):
        running = [n["name"] for n in info.get("nodes") or [] if n.get("status") == "running"]
        log(f"{round_id}: proposal run {rid[:8]} is still {status} (running={running}, "
            f"cost=${info.get('total_cost_usd') or 0:.2f}); nothing to collect yet")
        return False
    if status == "failed" and pitches_were_started(info):
        # One pitch stage failing fails the run, but the report and every other pitch are done: they
        # are collected, and the failed one is reported with its problem kept in its slot.
        log(f"{round_id}: proposal run {rid[:8]} ended failed ({info.get('error_message')}), after its report and "
            f"its problems were done; collecting the pitches it wrote")
    elif status != "completed":
        why = "rate limited: the work is fine, the account is not" if rate_limited(rid) else info.get("error_message")
        rd["_failed"] = {"status": status, "why": why, "at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
        prune_slots(rd)
        save_round(rd)
        if rd.get("env") and not keep:
            standee_down(rd["env"])
        die(f"{round_id}: proposal run {rid} ended {status}: {why}. `run --propose` starts a new one.")
    out = {k: unstr(v) for k, v in (info.get("workflow_output") or {}).items()}
    out["_versions"] = config_versions("epd_propose")
    out["_run_id"] = rid
    out["_launched"] = rd.get("_launched")
    out["_cost_usd"] = info.get("total_cost_usd")
    out["_duration_s"] = info.get("duration_seconds")
    finish_round(rd, out, keep)
    return True


def run_agents(nodes) -> list[dict]:
    """Every agent record in a run's node tree (the API nests a stage's under it)."""
    out = []
    for n in nodes or []:
        out += [a for a in [n.get("agent"), *(n.get("agents") or [])] if isinstance(a, dict)]
        out += run_agents(n.get("child_nodes"))
    return out


def pitches_were_started(info: dict) -> bool:
    """A proposal run whose walks, report and problem list all finished (epd_bet v6): what failed after
    that was a pitch stage, and the rest of the round is worth collecting."""
    nodes = {n.get("name"): n for n in info.get("nodes") or []}
    if (nodes.get("report") or {}).get("status") != "completed":
        return False
    return any(a.get("agent_name") == "epd_problems" and a.get("status") == "completed"
               # the box is `pitches` since epd_propose v7, `bet` in a round from before
               for a in run_agents([nodes.get("pitches") or nodes.get("bet") or {}]))


def pitch_writes(run_id: str | None) -> dict[str, dict]:
    """Each slot's last pitch writer reply in a proposal run: {bet_id: its structured output}."""
    if not run_id:
        return {}
    last: dict[str, tuple[str, dict]] = {}
    for a in run_agents(get_run(run_id).get("nodes")):
        so, given = a.get("structured_output"), a.get("input_data")
        if a.get("agent_name") != "epd_pitch_write" or not isinstance(so, dict) or not isinstance(given, dict):
            continue
        b, at = given.get("bet_id"), str(a.get("start_time") or "")
        if b and (b not in last or at >= last[b][0]):
            last[b] = (at, so)
    return {b: so for b, (_, so) in last.items()}


def unpitched_slots(rd: dict, out: dict) -> tuple[list[str], list[str]]:
    """The slots with a problem and no pitch, as (no bets, failed): the pitch stage found the problem
    not real, or did not finish. A no-bet's reason goes to no_bet.md beside its problem, where the
    next round's problem list reads it (no_bets_on_file)."""
    left = [b for b in rd.get("slots") or []
            if (BETS_DIR / b / "problem.md").exists() and not (BETS_DIR / b / "bet.md").exists()]
    writes = pitch_writes(out.get("_run_id")) if left else {}
    no_bets, failed = [], []
    for b in left:
        w = writes.get(b) or {}
        if w.get("status") != "no_bet":
            failed.append(b)
            continue
        m = re.search(r"^#\s+(.+?)\s*$", read(BETS_DIR / b / "problem.md"), re.M)
        write(BETS_DIR / b / "no_bet.md",
              f"# {m.group(1) if m else b}\n\nRound {rd['round_id']}: the pitch stage wrote no pitch for this "
              f"problem (problem.md).\n\n## Why no bet\n\n{w.get('why_no_bet') or '(no reason given)'}\n")
        no_bets.append(b)
    return no_bets, failed


def prune_slots(rd: dict) -> list[str]:
    """Remove the slots the agent left empty; return the ones it filled, in slot order."""
    filled = []
    for b in rd.get("slots") or []:
        d = BETS_DIR / b
        if (d / "bet.md").exists():
            filled.append(b)
        elif d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    return filled


def finish_round(rd: dict, out: dict, keep: bool) -> None:
    """The bookkeeping after a proposal: the walks and report on disk, one record per candidate,
    the ledger rows (`proposed`), the stack down. Then the owner's turn."""
    round_id = rd["round_id"]
    rdir = REPORTS_DIR / round_id
    for i in (1, 2, 3):
        if out.get(f"walk_{i}"):
            write(rdir / f"walk_{i}.md", str(out[f"walk_{i}"]))
    if not (rdir / "report.md").exists():
        die(f"epd_propose finished but wrote no report.md in {rdir}")
    filled = prune_slots(rd)
    no_bets, failed = unpitched_slots(rd, out)
    listed = {c.get("bet_id"): c for c in (out.get("candidates") or []) if isinstance(c, dict)}
    for b in listed:
        if b not in filled and b not in no_bets + failed:
            log(f"note: the agent listed {b} but wrote no {BETS_DIR / b / 'bet.md'}; dropped")
    at = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    candidates = []
    writes: dict | None = None
    for rank, b in enumerate(filled, 1):
        c = dict(listed.get(b) or {})
        c.update(pitch_fields(BETS_DIR / b / "bet.md"))  # the pitch is the record; the JSON is its summary
        if not c.get("threshold"):  # a pitch whose Success does not start with a Threshold line: its writer's own
            writes = pitch_writes(out.get("_run_id")) if writes is None else writes
            c["threshold"] = str((writes.get(b) or {}).get("threshold") or "")
        c.update({"bet_id": b, "rank": c.get("rank") or rank, "round": round_id, "at": at,
                  "_run_id": out.get("_run_id"), "_versions": out.get("_versions")})
        write(BETS_DIR / b / "bet.json", json.dumps(c, indent=2, default=str))
        st = {"bet_id": b, "status": "proposed", "round": round_id, "stages": {"bet": c}}
        save_state(st)
        ledger_upsert(b, title=c.get("title") or "", threshold=c.get("threshold") or "", status="proposed")
        candidates.append(c)
    rd.update({k: v for k, v in out.items() if not k.startswith("walk_") and k != "candidates"})
    rd["candidates"] = [c["bet_id"] for c in candidates]
    rd["no_bets"], rd["pitch_failed"] = no_bets, failed
    rd["_collected"] = at
    save_round(rd)
    if rd.get("env") and not keep:
        standee_down(rd["env"])
    print()
    print(f"=== {round_id}: {len(candidates)} candidate(s) from {rdir / 'report.md'}")
    if rd.get("focus"):
        print(f"Focus: {rd['focus']}")
    if rd.get("lens"):
        print(f"Lens: {rd['lens']}")
    print(f"Report: {out.get('report_summary')}")
    for c in candidates:
        print()
        print(f"{c['bet_id']}  {c.get('title')}")
        print(f"    invariant: {c.get('invariant')}")
        print(f"    threshold: {c.get('threshold')}")
        if c.get("why"):
            print(f"    appetite:  {c.get('appetite_hours')} h   why this rank: {c.get('why')}")
        else:
            print(f"    appetite:  {c.get('appetite_hours')} h   found by: {c.get('found_by')}")
        print(f"    pitch:     {BETS_DIR / c['bet_id'] / 'bet.md'}")
    for b in no_bets:
        print(f"no bet:    {b}  the pitch stage found the problem not real: {BETS_DIR / b / 'no_bet.md'}")
    for b in failed:
        print(f"FAILED:    {b}  its pitch stage did not finish; the problem is in {BETS_DIR / b / 'problem.md'}")
    for q in out.get("left_out") or []:
        print(f"left out:  {q}")
    for q in out.get("questions_for_owner") or []:
        print(f"question:  {q}")
    print()
    print("YOUR TURN. Read the pitches, edit the ones worth building, and list them in order in")
    print(f"    {BACKLOG}")
    print("(one id per line, top first; or `epd_loop.py approve <id>` to append one). The next `run`")
    print("takes the top one. `epd_loop.py reject <id> --why '...'` turns one down for good.")


# ----------------------------------------------------------------- backlog --
#
# The owner's list: one bet id per line, top first, whatever else they like on the line. It is the
# only input the loop takes from a person between proposals, and it is a file rather than a gate
# so the owner can do it in one sitting, in any editor, and change their mind before the loop gets
# there. A line is the owner's signature on the pitch as it stands in bet.md when the loop picks
# the bet up: the invariant is re-read from the file at that moment.

BACKLOG_LINE = re.compile(r"^\s*(?:[-*]|\d+[.)])?\s*(b\d{3})\b(.*)$")


def ensure_backlog() -> None:
    if not BACKLOG.exists():
        write(BACKLOG, BACKLOG_HEADER)


def backlog_lines() -> list[tuple[str, str, str, str]]:
    """(section, bet_id, note, mark) per bet line, in file order.

    Sections are the `##` headings: queue, declined, or other (a heading of the owner's own, such
    as `## Later`, whose lines the loop leaves alone). Lines above any `##` heading are the queue.
    `mark` is what the loop appended when it acted on the line; empty means it has not.
    """
    section = "queue"
    out = []
    for line in read(BACKLOG).splitlines():
        if line.startswith("## "):
            h = line[3:].strip().lower()
            section = "declined" if h.startswith("declin") else "queue" if h.startswith("queue") else "other"
            continue
        m = BACKLOG_LINE.match(line)
        if not m or section == "other":
            continue
        rest = m.group(2)
        note, mark = rest.rsplit(BACKLOG_MARK, 1) if BACKLOG_MARK in rest else (rest, "")
        out.append((section, m.group(1), note.strip(" -:\u2014\t"), mark.strip()))
    return out


def backlog() -> list[tuple[str, str]]:
    """(bet_id, note) per queue line the loop has not acted on, top first."""
    return [(b, note) for section, b, note, mark in backlog_lines() if section == "queue" and not mark]


def backlog_mark(section: str, bet_id: str, what: str) -> None:
    """Append `→ what` to the first unmarked line for bet_id in the section: the loop's receipt."""
    lines = read(BACKLOG).splitlines()
    current = "queue"
    for i, line in enumerate(lines):
        if line.startswith("## "):
            h = line[3:].strip().lower()
            current = "declined" if h.startswith("declin") else "queue" if h.startswith("queue") else "other"
            continue
        m = BACKLOG_LINE.match(line)
        if current == section and m and m.group(1) == bet_id and BACKLOG_MARK not in line:
            lines[i] = line.rstrip() + BACKLOG_MARK + what
            write(BACKLOG, "\n".join(lines) + "\n")
            return


def backlog_append(section: str, line: str) -> None:
    """Add a line at the end of a section, creating the heading at the end of the file if need be."""
    lines = read(BACKLOG).splitlines()
    heading = "## Declined" if section == "declined" else "## Queue"
    start = next((i for i, ln in enumerate(lines) if ln.startswith("## ") and
                  ln[3:].strip().lower().startswith("declin" if section == "declined" else "queue")), None)
    if start is None:
        lines += ["", heading, "", line]
    else:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
        while end > start + 1 and not lines[end - 1].strip():
            end -= 1
        lines[end:end] = [line]
    write(BACKLOG, "\n".join(lines) + "\n")


def stamp() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%d %H:%M UTC")


def record_declines() -> None:
    """Declined lines the owner wrote that the loop has not recorded yet become rejections, with
    the line's text as the reason. Each gets its receipt; a line the loop cannot act on stays
    unmarked and is said so, every time, until the owner changes it."""
    for section, bet_id, why, mark in backlog_lines():
        if section != "declined" or mark:
            continue
        if not (BETS_DIR / bet_id / "bet.md").exists():
            log(f"Declined names {bet_id}, which has no pitch on file; nothing recorded")
            continue
        status = load_state(bet_id)["status"]
        if status == "rejected":
            backlog_mark("declined", bet_id, f"already declined; noted {stamp()}")
            continue
        if status not in WAITING:
            log(f"Declined names {bet_id}, which is {status}; a line does not stop a bet under way -- "
                f"`reject {bet_id} --why ...` once its run is done")
            continue
        reject(bet_id, why or "declined in backlog.md (no reason given)", where="backlog")


def pick_bet() -> str | None:
    """Take the top waiting bet from the queue and make it the open one. None if nothing is waiting.

    This is where the owner's approval becomes a record: the line gets its receipt, decision.md
    is written with the invariant as the pitch has it now, and the decision is logged against the
    configs that proposed it. A line for a bet that is not waiting is marked and skipped (the
    file keeps it); a line for a declined bet reopens it.
    """
    picked: tuple[str, str] | None = None
    for bet_id, note in backlog():
        if not (BETS_DIR / bet_id / "bet.md").exists():
            log(f"Queue names {bet_id}, which has no pitch on file; skipped")
            backlog_mark("queue", bet_id, f"skipped {stamp()}: no pitch on file")
            continue
        st = load_state(bet_id)
        if st["status"] == "rejected":
            log(f"{bet_id} was declined and is listed again: reopened")
            st["status"] = "proposed"
            st["stages"].pop("gate", None)
            save_state(st)
            ledger_upsert(bet_id, status="proposed", outcome="reopened from the backlog")
            record_decision(st, "bet", "reopen", note=note, where="backlog")
        elif st["status"] not in WAITING:
            log(f"Queue names {bet_id}, which is {st['status']}; skipped")
            backlog_mark("queue", bet_id, f"skipped {stamp()}: already {st['status']}")
            continue
        picked = (bet_id, note)
        break
    if not picked:
        return None
    bet_id, note = picked
    st = load_state(bet_id)
    bdir = BETS_DIR / bet_id
    bet = json.loads(read(bdir / "bet.json") or "{}")
    now = pitch_fields(bdir / "bet.md")
    edited = [k for k in ("title", "invariant") if now.get(k) and now[k] != bet.get(k)]
    bet.update(now)
    at = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    block = ["## Owner's decision", "", f"Approved on {at[:10]}: listed in backlog.md, taken by the loop at {at}.", "",
             f"**Invariant (signed):** {bet.get('invariant', '')}", ""]
    if edited:
        block += [f"(The owner edited the pitch's {' and '.join(edited)} before the loop took it.)", ""]
    if note:
        block += [f"**Notes:** {note}", ""]
    write(bdir / "decision.md", "\n".join(block))
    if edited:
        write(bdir / "bet.json", json.dumps(bet, indent=2, default=str))
    st["stages"]["bet"] = bet
    st["stages"]["gate"] = {"invariant": bet.get("invariant", ""), "note": note, "at": at, "edited": edited}
    st["status"] = "approved"
    save_state(st)
    ledger_upsert(bet_id, title=bet.get("title") or "", threshold=bet.get("threshold") or "")
    backlog_mark("queue", bet_id, f"taken {stamp()}")
    record_decision(st, "bet", "approve", note=note, where="backlog", ref=bet.get("title") or "",
                    opened_at=bet.get("at"), decided_at=at, run_id=bet.get("_run_id"))
    log(f"{bet_id} taken from the backlog: {bet.get('title')}")
    return bet_id


def approve(bet_id: str, note: str | None) -> None:
    """Append a candidate to the queue. The same as adding the line by hand."""
    st = load_state(bet_id)
    if st["status"] not in WAITING | {"rejected"}:
        die(f"{bet_id} is {st['status']}, not waiting for a decision")
    ensure_backlog()
    if bet_id in {b for b, _ in backlog()}:
        log(f"{bet_id} is already queued in {BACKLOG}")
        return
    backlog_append("queue", bet_id + (f"  {note}" if note else ""))
    log(f"{bet_id} queued at position {len(backlog())}; reorder {BACKLOG} to change it")


def reject(bet_id: str, why: str, where: str = "cli", duplicate_of: str | None = None) -> None:
    """Turn a candidate down, for the record: the decision and its reason go in decision.md, the
    ledger, decisions.jsonl, and under Declined in backlog.md. Nothing is removed; the pitch stays
    where it was, and a Queue line for it later reopens it. Also for a bet that was picked but has
    not shipped -- a failed build the owner would rather drop than fix. Not for one with a PR: that
    is decided on GitHub.

    `duplicate_of` declines it as the same problem as another bet, e.g. two proposal rounds that ran
    side by side and never saw each other's pitches. It is recorded as `duplicate`, not `reject`:
    that is no verdict on the pitch, so the scorecard keeps it out of epd_bet's approve rate."""
    if duplicate_of:
        if not (BETS_DIR / duplicate_of / "bet.md").exists():
            die(f"{duplicate_of} has no pitch; a duplicate needs the bet it duplicates")
        why = f"duplicate of {duplicate_of}: {why}"
    st = load_state(bet_id)
    if st["status"] not in WAITING | {"approved", "running", "tasked", "built", "build_failed", "stopped"}:
        die(f"{bet_id} is {st['status']}; nothing to reject")
    rid = (st["stages"].get("loop") or {}).get("_run_id")
    if rid and get_run(rid).get("status") in ("running", "pending"):
        die(f"{bet_id}'s run {rid[:8]} is still going; cancel it in temper first")
    at = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    bet = st["stages"].get("bet") or json.loads(read(BETS_DIR / bet_id / "bet.json") or "{}")
    write(BETS_DIR / bet_id / "decision.md", f"## Owner's decision\n\nDeclined on {at[:10]}: {why}\n")
    st["stages"]["gate"] = {"rejected": why, "at": at}
    st["status"] = "rejected"
    save_state(st)
    ensure_backlog()
    if not any(s == "declined" and b == bet_id and not mark for s, b, _, mark in backlog_lines()):
        backlog_append("declined", f"{bet_id}  {why}")
    backlog_mark("declined", bet_id, f"recorded {stamp()}")
    # a queue line written before this decline is overtaken by it; only a line written after reopens
    backlog_mark("queue", bet_id, f"declined {stamp()}")
    record_decision(st, "bet", "duplicate" if duplicate_of else "reject", note=why, where=where,
                    ref=bet.get("title") or "",
                    opened_at=bet.get("at"), decided_at=at, run_id=bet.get("_run_id"))
    ledger_upsert(bet_id, outcome=f"declined: {why}")
    log(f"{bet_id} declined: {why}")


def stage_tasks(st: dict) -> None:
    bet_id = st["bet_id"]
    bdir = BETS_DIR / bet_id
    refresh_main()
    out = run_workflow("epd_tasks", {
        "bet_id": bet_id,
        "tasks_path": cpath(bdir / "tasks.json"),
        "repo_path": cpath(MAIN_CLONE),
        "bet": bet_text(bdir),
        "profile": read(LOOP_DIR / "profile.md"),
    }, workspace=CONTAINER_WORKSPACES, timeout=2400)
    if out.get("status") == "BLOCKED":
        die(f"tasks BLOCKED: {out.get('blocked_because')}")
    if not (bdir / "tasks.json").exists():
        die("epd_tasks finished but wrote no tasks.json")
    st["stages"]["plan"] = out
    st["status"] = AFTER["plan"]
    save_state(st)
    log(f"tasks: {out.get('task_count')} tasks touching {len(out.get('files') or [])} files")


def stage_build(st: dict) -> None:
    bet_id = st["bet_id"]
    bdir = BETS_DIR / bet_id
    title = (st["stages"].get("bet") or {}).get("title") or bet_id
    bet_md = bet_text(bdir)
    tasks = read(bdir / "tasks.json")
    # The task name becomes the branch, the worktree, the standee env and a
    # DNS label (<slug>.dev.rollcall…): a label is 63 chars at most and standee
    # caps the env name at 62, so keep the slug short — the bet id plus the
    # first words of the title.
    words = re.findall(r"[a-z0-9]+", title.lower())
    short = f"epd {bet_id}"
    for w in words:
        if len(short) + 1 + len(w) > 40:
            break
        short += f" {w}"
    description = (
        f"This task is bet {bet_id} of the EPD loop. The pitch below is the product decision "
        f"(the owner signed the invariant); the task list is the engineering decomposition, each "
        f"task with the command that proves it. Implement the tasks in order; a task is done when "
        f"its acceptance command gives the expected output. Do nothing listed under no-gos.\n\n"
        f"----- bet.md -----\n{bet_md}\n\n----- tasks.json -----\n{tasks}\n"
    )
    logins = qa_logins(bet_id)
    out = run_workflow("epd_task", {
        "repo_url": REPO_URL,
        "task_name": short,
        "task_description": description,
        "base_branch": BASE_BRANCH,
        "keep": True,
        "force": True,
        "stack_ttl": "8h",
        "verify_email": logins["email"],
        "verify_password": logins["password"],
        "verify_login_note": logins["login_note"],
        "paper_account": logins["paper_account"],
        **same_value_inputs(bdir),
        **criteria_reach_inputs(bdir),
    }, workspace=cpath(WORKSPACES / "repos"), timeout=4 * 3600)
    write(bdir / "build.json", json.dumps(out, indent=2, default=str))
    st["stages"]["build"] = {k: out.get(k) for k in (
        "_run_id", "_cost_usd", "_duration_s", "_versions", "task_slug", "branch", "worktree_path", "head",
        "env_name", "stack_url", "implement_commit", "implement_summary", "review_verdict",
        "verify_verdict", "verify_screenshots", "security_verdict", "test_verdict", "test_summary",
        "deploy_url", "verdict", "verdict_summary", "changes_wanted_by", "security_human_actions")}
    verdict = out.get("verdict")
    st["status"] = "built" if verdict == "approve" else "build_failed"
    save_state(st)
    log(f"build: verdict={verdict} ({out.get('verdict_summary')}) commit={out.get('implement_commit')} url={out.get('deploy_url')}")
    if verdict != "approve":
        log(f"the build did not pass its judges; see {bdir / 'build.json'}. "
            f"Fix by hand and `epd_loop.py stage ship --bet {bet_id}`, or leave it.")


def artefact(bdir: Path, name: str, st: dict, key: str) -> dict:
    """A stage's structured result: from the bet directory if it is there, else from this driver's state.

    The two hold the same fields — ``stage_build`` writes ``build.json`` and keeps a subset in state — so
    preferring the file costs nothing and buys one thing: ship stops needing the driver to have run the
    earlier stages in this process. A workflow node that writes the same artefacts can then drive it.
    """
    p = bdir / f"{name}.json"
    if p.exists():
        try:
            return json.loads(read(p))
        except ValueError as exc:
            die(f"{p} is not readable JSON: {exc}")
    return st["stages"].get(key) or {}


def stage_ship(st: dict) -> None:
    bet_id = st["bet_id"]
    bdir = BETS_DIR / bet_id
    b = artefact(bdir, "build", st, "build")
    branch = b.get("branch")
    wt = b.get("worktree_path")
    if not branch:
        die(f"no build to ship: neither {bdir / 'build.json'} nor the state file names a branch")
    if (b.get("verdict") or "approve") != "approve":
        die(f"refusing to ship {bet_id}: the build's own judges said {b.get('verdict')!r} "
            f"({b.get('verdict_summary')})")
    if not wt:
        log("note: no worktree path recorded; the branch is in the clone regardless")
    # Fetch from the main clone, never from the worktree. A worktree's `.git`
    # is a file holding `gitdir: /app/workspaces/.../main/.git/worktrees/<n>`
    # -- a *container* path, absent on this side of the mount -- so serving
    # from the worktree dies with "not a git repository", which is exactly
    # how the first full run failed after a clean build. The branch is an
    # ordinary ref in the parent clone, and that is a real repository here.
    # (`safe.directory`: the clone belongs to the container's user.)
    if wt and not hpath(wt).exists():
        log(f"note: worktree gone from the host ({hpath(wt)}); its branch is in the clone regardless")
    trust_main_clone()
    sh(["git", "fetch", "--force", str(MAIN_CLONE), f"{branch}:refs/heads/{branch}"], cwd=REPO_CHECKOUT)
    sh(["git", "push", "--force-with-lease", "-u", "origin", branch], cwd=REPO_CHECKOUT)
    bet = artefact(bdir, "bet", st, "bet")
    shots = collect_screenshots(bdir, b.get("task_slug") or "", b.get("verify_screenshots"))
    body = (
        f"EPD loop bet **{bet_id}** — {bet.get('title')}\n\n"
        f"**Problem:** {bet.get('problem')}\n\n"
        f"**Invariant (signed):** {(st['stages'].get('gate') or {}).get('invariant') or bet.get('invariant')}\n\n"
        f"**Success threshold:** {bet.get('threshold')}\n\n"
        f"Judges on the candidate: review={b.get('review_verdict')}, QA={b.get('verify_verdict')}, "
        f"security={b.get('security_verdict')}, tests={b.get('test_verdict')} → {b.get('verdict')} "
        f"({b.get('verdict_summary')}).\n\n"
        + (f"CI's checks before the PR: {b.get('test_summary')}\n\n" if b.get("test_summary") else "")
        + f"Dev stack of this branch: {b.get('deploy_url')}\n\n"
        f"Artifacts: `{bdir}` (bet.md, tasks.json, build.json"
        f"{', screenshots/' if shots else ''}); report: `{report_path_for(bet_id)}`.\n"
    )
    walk_md = threshold_walk_md(b.get("verify_threshold_checks"))
    if walk_md:
        body += "\n" + walk_md
    noted_md = same_value_md(b.get("same_value_noted"))
    if noted_md:
        body += "\n" + noted_md
    shots_md = publish_screenshots(bet_id, shots)
    if shots_md:
        body += "\n" + shots_md
    write(bdir / "pr.md", body)
    pr = open_or_find_pr(branch, f"{bet_id}: {bet.get('title')}", body)
    pr_url, pr_number = pr.get("html_url"), pr.get("number")
    if not pr_url or not pr_number:
        die(f"could not open or find the PR for {branch}")
    st["stages"]["ship"] = {"pr": pr_url, "pr_number": pr_number, "branch": branch,
                            "title": f"{bet_id}: {bet.get('title')}",
                            "screenshots": [s["file"] for s in shots],
                            "at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
    st["status"] = AFTER["ship"]
    save_state(st)
    log(f"PR: {pr_url}")
    log("   it stays open until the owner says what happens to it (the loop's gate)")


def pr_decision_from_gate(gate: dict) -> tuple[str, str]:
    """What the owner picked at the PR gate, and the note they wrote: (merge|request_changes|close|'', note).

    The gate response is temper's ``{response, answers: [{question, selected, custom}], text}``.
    The decision is the selected label of whichever answer picked one of the three; the note is
    the free text plus anything typed as a custom answer, so nothing the owner wrote is dropped.
    """
    decision, notes = "", []
    for a in gate.get("answers") or []:
        for label in a.get("selected") or []:
            if label in PR_DECISIONS and not decision:
                decision = PR_DECISIONS[label]
        if (a.get("custom") or "").strip():
            notes.append(a["custom"].strip())
    if (gate.get("response") or "").strip():
        notes.append(gate["response"].strip())
    return decision, "\n".join(notes)


def refuse_merge(owner: str, repo: str, pr_number, refused: dict) -> None:
    """GitHub would not squash-merge the PR: say why, and stop. A conflict is named as one, because
    the fix is a person's (merge the base into the branch, re-run its checks, resume): this never
    merges the base in itself, which would change the code after it was reviewed (gap 5, b023)."""
    pr = github("GET", f"/repos/{owner}/{repo}/pulls/{pr_number}")
    said = f"GitHub said {refused['_status']}: {refused.get('_error', '')[:300]}"
    if pr.get("mergeable") is False or pr.get("mergeable_state") == "dirty":
        die(f"PR #{pr_number} conflicts with {BASE_BRANCH}, so it was not merged ({said}). Merge "
            f"{BASE_BRANCH} into its branch by hand, let the checks run, then deploy again")
    die(f"PR #{pr_number} was not merged ({said}; mergeable_state {pr.get('mergeable_state')!r})")


def stage_deploy(st: dict) -> None:
    """Act on the owner's word about the PR, then put a merged one in front of real users.

    The word comes from ``pr-decision.json`` in the bet directory, which the deploy node writes from
    the gate response before it asks for this; and it is checked against GitHub, because the owner
    may have merged or closed the PR there instead of, or before, answering the gate. GitHub's state
    wins when they disagree -- a PR that is merged is merged, whatever the form said -- and the
    record says which of the two it was (``where``).

      merge            -> squash-merge (unless GitHub already did), back production up, deploy the
                          merge commit, check the QA tenant survived. Status ``shipped``.
      request_changes  -> the note goes on the PR as a comment; the PR stays open and the run ends.
                          Status ``changes_requested``. (A rewind into the build with the note is
                          the next thing to build; today the note is the record, and the next bet's
                          context carries it.)
      close            -> close the PR unmerged, with the note. Status ``closed``.
    """
    bet_id = st["bet_id"]
    bdir = BETS_DIR / bet_id
    ship = st["stages"].get("ship") or {}
    pr_number = ship.get("pr_number")
    if not pr_number:
        die(f"{bet_id} has no PR to decide on; `stage ship` first")
    gate: dict = {}
    p = bdir / "pr-decision.json"
    if p.exists():
        try:
            gate = json.loads(read(p))
        except ValueError as exc:
            die(f"{p} is not readable JSON: {exc}")
    decision, note = pr_decision_from_gate(gate)

    owner, repo = GH_REPO.split("/", 1)
    pr = github("GET", f"/repos/{owner}/{repo}/pulls/{pr_number}")
    where = "temper"
    if pr.get("merged"):
        decision, where = "merge", "github"
    elif pr.get("state") == "closed":
        decision, where = "close", "github"
    if not decision:
        die(f"{bet_id}: no decision on PR #{pr_number} -- neither the gate response ({p}) nor GitHub says")
    record = {"decision": decision, "where": where, "note": note,
              "decided_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
    log(f"PR #{pr_number}: {decision} ({where}){' -- ' + note if note else ''}")
    # The run this PR came out of: the composed loop's, or the stage-at-a-time build's.
    run_id = (st["stages"].get("loop") or {}).get("_run_id") or (st["stages"].get("build") or {}).get("_run_id")
    # Once per PR: a deploy re-run after a failed rollout is the same decision, not a second one.
    if not any(r.get("kind") == "pr" and r.get("ref") == ship.get("pr") for r in load_decisions()):
        record_decision(st, "pr", decision, note=note, answers=gate.get("answers") or [], where=where,
                        opened_at=ship.get("at"), decided_at=record["decided_at"], run_id=run_id, upto="ship",
                        ref=ship.get("pr", ""))

    if decision == "merge":
        if where == "temper":
            merged = github("PUT", f"/repos/{owner}/{repo}/pulls/{pr_number}/merge",
                            {"merge_method": "squash", "commit_title": f"{ship.get('title')} (#{pr_number})"},
                            allow=(405, 409))
            if merged.get("_status"):
                refuse_merge(owner, repo, pr_number, merged)
            log(f"merged PR #{pr_number}: {merged.get('message') or merged.get('sha', '')[:12]}")
        sh(["git", "fetch", "-q", "origin"], cwd=REPO_CHECKOUT)
        sh(["git", "checkout", "-q", BASE_BRANCH], cwd=REPO_CHECKOUT)
        sh(["git", "merge", "--ff-only", f"origin/{BASE_BRANCH}"], cwd=REPO_CHECKOUT)
        merge_sha = sh(["git", "rev-parse", "HEAD"], cwd=REPO_CHECKOUT).stdout.strip()
        ship.update(record, merged=True, merge_sha=merge_sha)
        save_state(st)
        log(f"merged into {BASE_BRANCH} as {merge_sha[:12]}")
        deployed = release_prod(merge_sha, kind="forward", reason=f"epd_loop PR #{pr_number}")
        qa_ok = bool(deployed.get("prod_qa"))
        ship.update({"prod_url": PROD_URL, "prod_env": PROD_ENV, "prod_qa": qa_ok,
                     "deployed_at": dt.datetime.now().isoformat()})
        st["status"] = AFTER["deploy"]
        save_state(st)
        log(f"live: {PROD_URL} now runs {merge_sha[:12]}")
        return

    if where == "temper":
        body = (f"**Owner's decision at the PR gate: {decision.replace('_', ' ')}.**"
                + (f"\n\n{note}" if note else ""))
        github("POST", f"/repos/{owner}/{repo}/issues/{pr_number}/comments", {"body": body})
        if decision == "close":
            github("PATCH", f"/repos/{owner}/{repo}/pulls/{pr_number}", {"state": "closed"})
    ship.update(record, merged=False)
    st["status"] = "changes_requested" if decision == "request_changes" else "closed"
    save_state(st)
    ledger_upsert(bet_id, status=st["status"], outcome=f"pr {decision.replace('_', ' ')}: {note}".strip(": "))
    log(f"PR #{pr_number} {st['status'].replace('_', ' ')}; nothing shipped")


# --- the owner's decisions as a record --------------------------------------------------------
#
# Every word the owner gives the loop -- approve or reject a bet, merge / request changes / close a
# PR -- is a judgement on what the loop produced, and the only one that counts. Kept as one JSON
# line per decision in decisions.jsonl, the record is what "is the loop getting better" is answered
# from: read against the config versions that produced each artefact, it says which changes to the
# agents moved the owner's verdicts, and which did not. The rows carry what the owner asked for:
# the verbatim note, the answers to the owner questions, every epd config's version, and the run's
# cost and duration up to the gate.

DECISIONS = LOOP_DIR / "decisions.jsonl"


def config_versions_all() -> dict[str, int | str]:
    """Every epd config's version -- `agent:<name>` and `workflow:<name>` -- read off the yaml files.

    Read at recording time, not at run time: a decision is a verdict on the configs as they stood
    when they produced the thing decided on, and versions do not change mid-run. (If one is bumped
    between the run and the decision, the row is off by that bump; the run's own `_versions` in
    the state file is the tie-breaker.)
    """
    out: dict[str, int | str] = {}
    for kind in ("agent", "workflow"):
        for p in sorted((CONFIG_DIR / f"{kind}s").glob("*.yaml")):
            m = re.search(r"^\s+version:\s*['\"]?([^'\"\n]+)", read(p), re.M)
            v = m.group(1).strip() if m else "?"
            out[f"{kind}:{p.stem}"] = int(v) if v.isdigit() else v
    return out


def run_gate_decisions(run_id: str) -> list[dict]:
    """The gates a temper run opened and how each was answered (``GET /api/runs/{id}/decisions``)."""
    try:
        with urllib.request.urlopen(f"{API}/api/runs/{run_id}/decisions", timeout=60) as resp:
            return json.load(resp).get("decisions") or []
    except Exception as exc:  # noqa: BLE001 -- an older server has no such route; the record is still written
        log(f"   (no gate decisions from temper for {run_id[:8]}: {exc})")
        return []


def run_cost(run_id: str, upto: str | None = None) -> tuple[float | None, float | None]:
    """(cost_usd, duration_s) of a temper run, or of its top-level stages up to and including `upto`.

    Up to the gate is what a decision is a verdict on: a bet was proposed for the price of the
    report and the pitch, whatever the build cost afterwards.
    """
    try:
        d = get_run(run_id)
    except Exception:  # noqa: BLE001
        return None, None
    nodes = {stage_named(n.get("name")): n for n in d.get("nodes") or []}
    upto = stage_named(upto)
    if upto and upto in STAGES and nodes:
        wanted = STAGES[: STAGES.index(upto) + 1]
        picked = [nodes[n] for n in wanted if n in nodes]
        cost = sum(n.get("cost_usd") or 0 for n in picked)
        dur = sum(n.get("duration_seconds") or 0 for n in picked)
        return round(cost, 4), round(dur, 1)
    return d.get("total_cost_usd"), d.get("duration_seconds")


def record_decision(st: dict, kind: str, decision: str, *, note: str = "", answers: list | None = None,
                    opened_at: str | None = None, decided_at: str | None = None, where: str = "temper",
                    run_id: str | None = None, upto: str | None = None, ref: str = "") -> dict:
    """Append one decision to decisions.jsonl and return the row.

    kind      bet | pr
    decision  approve | reject | duplicate | reopen | merge | request_changes | close
    where     temper (the gate in the UI) | github (merged/closed there) | backlog (a line in
              backlog.md: queued and taken, declined, or queued again) | cli (reject here)
    ref       what was decided on: the bet title, or the PR url
    upto      the last stage the decision is a verdict on, for the cost figure
    """
    cost, dur = run_cost(run_id, upto) if run_id else (None, None)
    seconds = None
    if opened_at and decided_at:
        try:
            a, b = dt.datetime.fromisoformat(opened_at), dt.datetime.fromisoformat(decided_at)
            if (a.tzinfo is None) != (b.tzinfo is None):
                a, b = a.replace(tzinfo=None), b.replace(tzinfo=None)
            seconds = round((b - a).total_seconds(), 1)
        except ValueError:
            seconds = None
    row = {
        "at": decided_at or dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "bet_id": st["bet_id"],
        "kind": kind,
        "decision": decision,
        "where": where,
        "ref": ref,
        "note": note,
        "answers": answers or [],
        "opened_at": opened_at,
        "seconds_to_decide": seconds,
        "run_id": run_id,
        "run_cost_usd": cost,
        "run_duration_s": dur,
        "versions": config_versions_all(),
    }
    DECISIONS.parent.mkdir(parents=True, exist_ok=True)
    with DECISIONS.open("a") as f:
        f.write(json.dumps(row) + "\n")
    log(f"recorded: {kind} {decision} on {st['bet_id']} -> {DECISIONS}")
    return row


def load_decisions() -> list[dict]:
    rows = []
    for line in read(DECISIONS).splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows


def bet_title(st: dict) -> str:
    for key in ("bet", "loop"):
        d = st.get("stages", {}).get(key) or {}
        t = d.get("title") or d.get("bet_title")
        if t:
            return t
    bet = json.loads(read(BETS_DIR / st["bet_id"] / "bet.json") or "{}")
    return bet.get("title") or ""


def scorecard() -> str:
    """The owner's verdicts, grouped by the config versions that earned them.

    Two tables -- bets (approve / reject) by `epd_bet` version, PRs (merge / request changes /
    close) by `task_implement` version: the agent whose output each decision is most directly a
    verdict on -- then every row, oldest first, with the notes and answers. Versions are the axis
    because they are what changes on purpose between runs; a change that moves the approve or
    merge rate is one worth keeping.
    """
    rows = load_decisions()
    if not rows:
        return f"no decisions recorded yet ({DECISIONS})"
    lines = [f"{len(rows)} decisions in {DECISIONS}", ""]

    def table(kind: str, agent: str, verdicts: list[str]) -> None:
        by: dict[str, dict[str, int]] = {}
        for r in rows:
            # a duplicate says two rounds saw the same problem, not that the pitch was bad
            if r.get("kind") != kind or r.get("decision") == "duplicate":
                continue
            v = str((r.get("versions") or {}).get(f"agent:{agent}", "?"))
            by.setdefault(v, {})
            by[v][r.get("decision", "?")] = by[v].get(r.get("decision", "?"), 0) + 1
        if not by:
            return
        lines.append(f"{kind}s by {agent} version")
        lines.append("  " + "version".ljust(10) + "".join(v.ljust(18) for v in verdicts) + "rate")
        for v in sorted(by):
            counts = by[v]
            total = sum(counts.values())
            lines.append("  " + v.ljust(10) + "".join(str(counts.get(x, 0)).ljust(18) for x in verdicts)
                         + f"{counts.get(verdicts[0], 0)}/{total} {verdicts[0]}")
        lines.append("")

    table("bet", "epd_bet", ["approve", "reject"])
    table("pr", "task_implement", ["merge", "request_changes", "close"])
    waiting = waiting_bets()
    if waiting:
        lines.append(f"undecided: {', '.join(waiting)} (proposed, neither in the backlog nor rejected)")
        lines.append("")
    lines.append("decisions")
    for r in rows:
        when = (r.get("at") or "")[:16].replace("T", " ")
        secs = r.get("seconds_to_decide")
        took = f", decided in {secs / 60:.0f} min" if isinstance(secs, (int, float)) else ""
        cost = r.get("run_cost_usd")
        cost_s = f", ${cost:.2f} to get there" if isinstance(cost, (int, float)) else ""
        lines.append(f"  {when}  {r.get('bet_id')}  {r.get('kind'):<3} {r.get('decision'):<16} "
                     f"({r.get('where')}{took}{cost_s})  {(r.get('ref') or '')[:70]}")
        for ln in (r.get("note") or "").splitlines():
            lines.append(f"      | {ln}")
        for a in r.get("answers") or []:
            picked = ", ".join(a.get("selected") or [])
            if a.get("custom"):
                picked = f"{picked} -- {a['custom']}" if picked else a["custom"]
            if picked:
                lines.append(f"      ? {(a.get('question') or a.get('id') or '')[:70]} -> {picked}")
    return "\n".join(lines)


def stage_measure(st: dict, keep: bool, market: str = "", open_outcome: str = "",
                  waited: list | None = None) -> dict:
    """Measure the bet on the live build; `market` ("open"/"shut", "" to let the agent read the app)
    decides whether its "(after the close)" criteria are measured or wait. After the close,
    `open_outcome` (the market-hours outcome.md) and `waited` (the criteria it left for the close) make
    it measure those and carry the rest. Returns the measure's output."""
    bet_id = st["bet_id"]
    bdir = BETS_DIR / bet_id
    # Same read as stage_ship: the bet's own build.json first, then state. The composed loop
    # records under stages["loop"], not stages["build"], so reading state alone found nothing
    # for a bet the loop built -- measure then ran with no build_summary (measuring a change
    # without being told what it claims to do) and skipped the teardown below, because the
    # env_name it looks for was in the dict it did not read.
    # The two hold different subsets -- build.json has the summary, the loop record has env_name --
    # so this is a merge, not a fallback, with the file winning where both speak.
    b = {**(st["stages"].get("loop") or {}), **artefact(bdir, "build", st, "build")}
    shipped = st["stages"].get("ship") or {}
    stack = b.get("deploy_url") or b.get("stack_url")
    # The live product if it was shipped, else the branch's stack.
    url = shipped.get("prod_url") or stack
    if not url:
        die("no deployed URL to measure on")
    wait_for_url(url)
    # The live server has its own QA tenant now (paper adapters, its own
    # book), so the whole measurement happens on the build people use. Only
    # if seeding it failed does a signed-in check fall back to the branch's
    # stack, which is the identical commit with data.
    on_prod = bool(shipped.get("prod_url"))
    qa_on_prod = bool(shipped.get("prod_qa"))
    data_url = stack if (on_prod and stack and not qa_on_prod) else ""
    if data_url:
        wait_for_url(data_url)
    password = ensure_qa_password() if (on_prod and qa_on_prod) else QA_PASSWORD
    # On prod, the bet's own measure login: the QA paper account, or the seed's qa@ for a seed bet.
    logins = qa_logins(bet_id) if (on_prod and qa_on_prod) else {"measure_email": QA_EMAIL, "measure_note": ""}
    # Whichever stack the signed-in checks will use has to admit them, and finding that out costs one
    # request here versus a whole measurement spent describing a login page.
    if data_url:
        preflight_login(data_url)
    elif qa_on_prod or not on_prod:
        preflight_login(url, emails=(logins["measure_email"], QA_EMPTY_EMAIL), password=password)
    # The measure agent is handed these two as paths and told to read them: the bet is what it
    # checks, the report is the friction it re-walks. A path to a file that is not there buys a
    # measurement that quietly skips the re-walk, so it is worth one stat each to find out here.
    report = report_path_for(bet_id)
    for what, path in (("bet", bdir / "bet.md"), ("report", report)):
        if not path.exists():
            die(f"cannot measure {bet_id}: its {what} should be at {path} and is not"
                + (f" (round {round_of(bet_id) or 'unknown'})" if what == "report" else ""))
    out = run_workflow("epd_measure", {
        "bet_id": bet_id,
        "outcome_path": cpath(bdir / "outcome.md"),
        "app_url": url,
        "data_url": data_url,
        "email": logins["measure_email"], "empty_email": QA_EMPTY_EMAIL, "password": password,
        "login_note": logins["measure_note"],
        "market": market,
        "bet_path": cpath(bdir / "bet.md"),
        "report_path": cpath(report),
        "build_summary": b.get("implement_summary") or "",
        "same_value": same_value_of(bdir),
        # Where the live check reaches each criterion, and what QA saw on the build (queue task 11).
        "criteria_reach": criteria_reach_of(bdir),
        "verify_threshold_checks": as_list(b.get("verify_threshold_checks")),
        "accepted_unreachable": as_list(b.get("accepted_unreachable")),
        # After the close: the market-hours outcome and what waited for the close (epd_measure v9).
        "open_outcome_path": open_outcome,
        "waited": as_list(waited),
    }, workspace=LOOP_WORKSPACE, timeout=2400)
    if not (bdir / "outcome.md").exists():
        die("epd_measure finished but wrote no outcome.md")
    verdict = settle_verdict(out, criteria_reach_of(bdir), b.get("accepted_unreachable"),
                             b.get("verify_threshold_checks"))
    st["stages"]["measure"] = out
    st["status"] = verdict if verdict in TERMINAL else "iterate"
    save_state(st)
    ledger_upsert(bet_id, outcome=outcome_line(out, verdict))
    log(f"measure: {verdict} — {out.get('summary')}")
    if out.get("unverified"):
        log(f"unverified on the running build: {out['unverified']}")
    note_waits_for_close(st, out)
    if not keep and b.get("env_name"):
        standee_down(b["env_name"])
    # The PR is merged and the bet measured on prod, so the build's worktree, local branch and claim
    # have done their job. `collect` releases them (finish_loop); a measure run here, by hand or after
    # the close, left them behind (RETRO gap 7: b005, b015, b020, b021, b023 and b024 piled up).
    # release_task leaves a worktree with uncommitted changes alone, and a second call finds nothing.
    release_task(bet_id)
    return out


def cmd_after_close(keep: bool) -> None:
    """Measure again, with the market shut, each bet whose measure left criteria for the close."""
    due = bets_waiting_for_close()
    if not due:
        log("no bet is waiting for the close")
        return
    ok, why = after_close_window()
    if not ok:
        log(f"{', '.join(due)} wait for the close, but {why}")
        arm_after_close(after_close_time())
        return
    for bet_id in due:
        st = load_state(bet_id)
        bdir = BETS_DIR / bet_id
        ship = st["stages"].setdefault("ship", {})
        if not ship.get("prod_url") and (st["stages"].get("loop") or {}).get("shipped") == "shipped":
            # The composed loop measured on prod (its measure_url) without recording it where
            # stage_measure looks; the measure after the close goes to the same place.
            ship.update({"prod_url": PROD_URL, "prod_qa": True})
        opened = bdir / "outcome-open.md"
        if (bdir / "outcome.md").exists() and not st["after_close"].get("measured"):
            # The market-hours measure stays beside the new one: it saw what needs the market open.
            # Only the first time: measuring after the close again (by hand) finds outcome.md is the
            # shut one, and copying it would lose the market-hours results the measure carries.
            write(opened, read(bdir / "outcome.md"))
        waited = as_list(st["after_close"].get("criteria"))
        log(f"{bet_id}: measuring again with the market shut ({len(waited)} criteria waited for it; "
            f"the rest carried from {opened.name})")
        # The market-hours results are carried, not re-walked: b115's open-market line (met in session)
        # came back vacuous after the close, and b111's criterion 6 build_covered and refused, so both
        # stayed iterate with every criterion seen met (2026-10-01).
        out = stage_measure(st, keep, market="shut", open_outcome=cpath(opened) if opened.exists() else "",
                            waited=waited)
        if not waits_for_close(out):
            st = load_state(bet_id)
            st["after_close"] = {**st.get("after_close", {}), "due": False,
                                 "measured": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
            save_state(st)


def settle_verdict(out: dict, reach: list | None = None, unproven=None, walked=None) -> str:
    """The verdict the ledger gets, held to what was seen.

    A criterion that could not fail did not pass. The agent is told this, and the driver holds it
    to it: a kept verdict with a vacuous criterion, or with the threshold not met, is recorded as
    iterate, because the ledger is what the next proposal inherits and it must not be truer than
    what was seen. Same rule for a measure run alone and for the composed loop. A criterion the
    measure counted as covered by the build's QA is held to the plan first (build_covered_ok): one
    the loop refuses was seen nowhere, so it counts as vacuous and the threshold as not met.
    """
    verdict = out.get("verdict") or "iterate"
    ok, refused = build_covered_ok(out, reach or [], unproven, walked)
    if refused:
        log(f"measure counted {len(refused)} criteria as covered by the build that the plan does not mark "
            "build only, with no QA walk or evidence, or with a clause shipped unproven: counting them vacuous")
        out["build_covered_refused"] = refused
        out["build_covered"] = ok
        out["vacuous_criteria"] = int(out.get("vacuous_criteria") or 0) + len(refused)
        out["threshold_met"] = False
    vacuous = int(out.get("vacuous_criteria") or 0)
    if verdict == "kept" and (vacuous or out.get("threshold_met") is False):
        log(f"measure said kept, but {vacuous} criteria were vacuous / the threshold was not met — recording iterate")
        out["verdict_downgraded_from"] = "kept"
        return "iterate"
    return verdict


def outcome_line(out: dict, verdict: str) -> str:
    vacuous = int(out.get("vacuous_criteria") or 0)
    note = f" [{vacuous} criteria vacuous]" if vacuous else ""
    if waits_for_close(out):
        note += f" [{len(waits_for_close(out))} wait for the close]"
    covered = as_list(out.get("build_covered"))
    if covered:
        note += f" [{len(covered)} covered by the build's QA]"
    drifted = sorted({str(d.get("login")).strip() for d in as_list(out.get("drifted_logins"))
                      if isinstance(d, dict) and str(d.get("login") or "").strip()})
    if drifted:
        note += f" [login drifted: {', '.join(drifted)}]"
    summary = out.get("summary") or out.get("outcome_summary") or ""
    return f"{verdict}{note}: {summary} (right threshold: {out.get('right_threshold')})"


# ------------------------------------------------------------------- driver --

def qa_on_paper(bet_id: str) -> bool:
    """Whether a bet's checks use the QA paper account (the default since 2026-09-23) or the seed's qa@
    book: a bet about the seed itself says "qa": "seed" in its state."""
    return QA_ON_PAPER and load_state(bet_id).get("qa") != "seed"


def qa_logins(bet_id: str) -> dict:
    """Who a bet's checks sign in as: the build's QA on the branch's stack (`email`, and `paper_account`
    for the stack's alpaca@ login) and the measure on prod (`measure_email`)."""
    if qa_on_paper(bet_id):
        return {"email": PAPER_EMAIL, "empty_email": QA_EMPTY_EMAIL, "password": QA_PASSWORD,
                "paper_account": QA_ACCOUNT, "login_note": PAPER_QA_NOTE,
                "measure_email": PAPER_EMAIL, "measure_note": PAPER_MEASURE_NOTE,
                "measure_password": ensure_qa_password()}
    return {"email": QA_EMAIL, "empty_email": QA_EMPTY_EMAIL, "password": QA_PASSWORD,
            "paper_account": "", "login_note": "",
            "measure_email": QA_EMAIL, "measure_note": "",
            "measure_password": ensure_qa_password()}


def require_prod_paper_login(bet_id: str) -> None:
    """A bet checked on paper is measured on prod as PAPER_EMAIL: find out before its build, not after."""
    if qa_on_paper(bet_id):
        preflight_login(PROD_URL, emails=(PAPER_EMAIL,), password=ensure_qa_password(),
                        likely=f"prod has no {PAPER_EMAIL} on the {QA_ACCOUNT} paper account: "
                               f"~/epd-autopilot/prod_paper_login.py makes it")


def next_waiting() -> str | None:
    """The bet `pick_bet` would take next: the first line of the Queue still waiting to be built."""
    for bet_id, _ in backlog():
        if (BETS_DIR / bet_id / "bet.md").exists() and load_state(bet_id)["status"] in WAITING:
            return bet_id
    return None


def loop_inputs(bet_id: str, planning: bool = True) -> dict:
    """Everything the epd_loop workflow is told, off the bet's files: it starts at `tasks`, on a bet
    the owner already approved, so there is no stack to walk and nothing to propose.

    `tasks` is the plan stage (v8). It reads the bet's plan snapshot, which start_bet (or a resume
    at `tasks`) makes: the paths here are only where it is. ``planning``: the run starts at `tasks`.
    A bet the old stage planned (epd_tasks, before v8) that is resumed at build or later has no
    plan-stage plan, so its build writes its own plan, as it did then."""
    bdir = BETS_DIR / bet_id
    bet = json.loads(read(bdir / "bet.json") or "{}")
    snap = PLANS_DIR / f"epd-{bet_id}"
    staged = planning or (bdir / "plan" / "plan.md").exists()
    if staged:
        described = (
            f"This task is bet {bet_id} of the EPD loop. Read the bet at {cpath(bdir / 'bet.md')} "
            f"for the product decision the owner signed. The plan stage planned it: .epd/plan.md in "
            f"your worktree is the plan, and .epd/plan/ holds the notes it was made from (design.md, "
            f"frontend.md, backend.md, numbers.md, qa.md: read the ones your task touches). "
            f"{cpath(bdir / 'tasks.json')} is its tasks: implement them in order, each is done when its "
            f"acceptance command gives the expected output. Do nothing listed under no-gos. The "
            f"repository's .temper/ folder is what the planners knew about the codebase."
        )
    else:
        described = (
            f"This task is bet {bet_id} of the EPD loop. Read the bet at {cpath(bdir / 'bet.md')} "
            f"for the product decision the owner signed, and {cpath(bdir / 'tasks.json')} for the "
            f"engineering decomposition: implement the tasks in order, each is done when its "
            f"acceptance command gives the expected output. Do nothing listed under no-gos."
        )
    inputs = {
        "bet_id": bet_id,
        "bet_dir": cpath(bdir),
        "report_path": cpath(report_path_for(bet_id)),
        "bet_path": cpath(bdir / "bet.md"),
        "tasks_path": cpath(bdir / "tasks.json"),
        "outcome_path": cpath(bdir / "outcome.md"),
        "title": bet.get("title") or bet_id,
        "problem": bet.get("problem") or "",
        "invariant": bet.get("invariant") or "",
        "threshold": bet.get("threshold") or "",
        "profile": read(LOOP_DIR / "profile.md"),
        "measure_url": PROD_URL,
        # QA reads the plan's same-value screens on measure_url as qa@ where the build's disagree.
        "before_email": QA_EMAIL,
        **qa_logins(bet_id),
        "approval": read(bdir / "decision.md"),
        "kb_dir": cpath(snap / ".temper"),
        "build_plan": not staged,
        "reach": read(REACH_PATH),
        "qa_config_path": "/app/configs/epd/agents/task_verify.yaml",
        "measure_config_path": "/app/configs/epd/agents/epd_measure.yaml",
        "repo_url": REPO_URL,
        "repo_path": cpath(snap),
        "base_branch": BASE_BRANCH,
        "task_name": f"epd {bet_id}",
        "task_description": described,
        "stack_ttl": "8h",
        # the other bets being built, for the plan to reuse or keep clear of (queue task 8)
        "live_bets": live_bets_md(bet_id),
    }
    if staged:
        inputs["plan_dir"] = cpath(bdir / "plan")
    return inputs


# One run is one workspace root, and it has to hold everything the stages write: the bet's own
# files under epd/<repo>/bets/<id>, and the worktrees under repos/. Rooted at repos/ (what the
# build stage alone needs), the report agent's Write of an absolute path into the bet dir was
# outside the root, so the tool relocated it -- silently, to repos/epd/... -- and the bet dir came
# out empty while the run reported success. The union of the stages' roots is their parent.
LOOP_WORKSPACE = CONTAINER_WORKSPACES


def cmd_run(keep: bool, wait: bool, propose: bool, retry: bool) -> None:
    """One turn of the loop. What that is depends on what is on disk:

      a proposal or a bet still running      -> reported, nothing started
      one finished and not yet collected     -> collected (the ledger, the stack down), then:
      --propose, or nothing on file at all   -> a proposal run (walks, report, candidates); with
                                                nothing on file and the market shut, a line saying so
      a bet in backlog.md                    -> the loop run for the top one: tasks .. measure
      candidates on file, none in the backlog -> reported: the owner's turn

    So a scheduler calling `run` every hour turns the loop as fast as the owner's decisions allow,
    and never past them. The loop run is temper's once submitted: it parks at the PR gate for as
    long as the owner takes, and a host process sitting on it for hours added nothing but something
    to keep alive. `--wait` is the blocking form, for a terminal that wants to watch (also the only
    form that re-submits after a rate-limit wall, since re-submitting needs a process around).

    A run that failed is reported and left alone: `resume` forks it at its last good stage, `run
    --retry` starts the bet over, `reject` drops it. Not retried on its own, since a scheduler
    would then spend all night on a bet that fails the same way each hour.
    """
    require_tools("standee", "docker", "git", "ssh")
    ensure_backlog()
    record_declines()
    # Every proposal out is collected if it is done; one still running means nothing new starts.
    if [rnd for rnd in open_rounds() if not collect_round(rnd, keep)]:
        return
    # Every open bet is looked at: the ones parked at the PR gate are counted and left to the
    # owner; one still building, or one that failed and needs a hand, means nothing new starts.
    parked: list[str] = []
    for bet_id in open_bets():
        done = collect_bet(bet_id, keep, retry=retry)
        if done == "retry":
            start_bet(bet_id, keep, wait)
            return
        if done == "parked":
            parked.append(bet_id)
            continue
        if done is not True:
            return
    if propose:
        cmd_propose(keep, wait)
        return
    if len(parked) >= PARKED_LIMIT:
        log(f"{len(parked)} PR(s) waiting for your word ({', '.join(parked)}); "
            f"the loop starts no more until one is decided")
        return
    nxt = next_waiting()
    if nxt:
        ready_to_start(nxt)  # before pick_bet takes it off the Queue
    bet_id = pick_bet()
    if bet_id:
        start_bet(bet_id, keep, wait)
        return
    waiting = waiting_bets()
    if waiting:
        log(f"nothing in {BACKLOG}; {len(waiting)} candidate(s) waiting for your word: {', '.join(waiting)}")
        log("   list the ones worth building there, top first (or `run --propose` for more)")
        return
    ok, why, at = market_window()
    if not ok:
        log(f"no candidates on file, and {why}: the walkers need the market open, so the first turn "
            f"after {local_time(at)} proposes (`propose --when-open` arms that round now)")
        return
    log("no candidates on file; proposing")
    cmd_propose(keep, wait)


def start_bet(bet_id: str, keep: bool, wait: bool) -> None:
    """Submit the loop run for a bet the owner approved: tasks -> build -> ship -> [PR gate] -> deploy -> measure."""
    ready_to_start(bet_id)
    share_bet_dir(BETS_DIR / bet_id)  # every bet's run starts here; its stages write in that directory
    plan_snapshot(bet_id)  # before the state says running: without the snapshot there is no run
    mkdir_shared(BETS_DIR / bet_id / "plan")
    st = load_state(bet_id)
    st["qa"] = "paper" if qa_on_paper(bet_id) else "seed"  # how it was checked, for the analysis
    # Its place in line among bets built side by side (queue task 8): now, on a first start and on a
    # retry alike. A stopped bet holds nobody up, so a bet built while it was stopped must not have to
    # make way for it later: b034's first run failed at 04:09 on 09-23, b012 was built from 06:58, and
    # b034, retried at 07:03 in its old place, would have waited for nobody -- its PR conflicted.
    st["plan_started"] = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    st["status"] = "running"
    save_state(st)
    log(f"== {bet_id}: the loop, as one run ==")
    log("   it will stop at `deploy` and wait for your word on the PR (temper's UI, or GitHub)")
    inputs = loop_inputs(bet_id)
    if wait:
        out = run_workflow("epd_loop", inputs, workspace=LOOP_WORKSPACE, timeout=8 * 3600)
        finish_loop(st, out, keep)
        return
    rid = post_run("epd_loop", inputs, LOOP_WORKSPACE)
    st["stages"]["loop"] = {"_run_id": rid, "_launched": dt.datetime.now(dt.UTC).isoformat(timespec="seconds")}
    save_state(st)
    log(f"epd_loop → run {rid}")
    log("   it is temper's now; `epd_loop.py run` (or `collect`) records the outcome once it is done")


def fork_run(source_run_id: str, sequence: int, workflow: str, inputs: dict, workspace: str) -> str:
    """A new run that starts from ``source_run_id``'s checkpoint ``sequence`` and runs the rest."""
    body = json.dumps({"workflow": workflow, "source_execution_id": source_run_id, "sequence": sequence,
                       "inputs": inputs, "workspace_path": workspace}).encode()
    req = urllib.request.Request(f"{API}/api/runs/fork", data=body, headers=api_headers())
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)["execution_id"]


def checkpoints(run_id: str) -> list[dict]:
    with urllib.request.urlopen(f"{API}/api/runs/{run_id}/checkpoints", timeout=60) as resp:
        return json.load(resp)["checkpoints"]


def in_server(cmd: str) -> subprocess.CompletedProcess:
    """Run a shell command inside the server container, where the run's files are its own."""
    return subprocess.run(["docker", "exec", SERVER_CONTAINER, "sh", "-c", cmd], text=True, capture_output=True)


def cmd_resume(at: str | None = None, bet: str | None = None) -> None:
    """Fork the open bet's failed loop run at its last good stage and run the rest, in temper.

    The finished stages come back as checkpoints -- report, bet, the owner's approval, tasks: the
    expensive and the human parts -- in a run temper records as a fork of the old one, so the old
    run and its events stay as they were.

    ``at`` names the stage to start from instead of the first that failed. The case for it: a build
    whose only failed node came after its gate (a teardown step) delivered an approved commit, and
    starting again at `ship` keeps it, where the automatic choice would build it a second time.

    A run that stopped before it finished (a failed step, a restart, a Stop) goes on from where it
    stopped instead, when no ``at`` is named and the stage is the build or later: the fork is at
    its latest checkpoint, and temper runs again only what did not finish, inside the build too.
    A build interrupted in its review keeps its commits and its finished judges; one whose stack
    deploy failed deploys again and goes on (temper-ai, queue task 9). A build that ended at its
    round cap (the run completed) builds again whole, and so does the plan stage, which plans
    against a new snapshot.

    The failed attempt's leftovers are cleared first: whatever it left uncommitted in the worktree,
    which is kept as a patch beside the bet, so the step that runs again starts from what was
    committed. When the build starts over, its claim on the task goes too (held by a run that is
    over); a build that goes on keeps it. Neither is touched when the build is being kept.
    """
    asked_at = at
    bet_id = bet or open_bet()
    if not bet_id:
        die("no open bet; nothing to resume")
    if bet and bet not in open_bets():
        die(f"{bet} is not open (open: {', '.join(open_bets()) or 'none'})")
    st = load_state(bet_id)
    bdir = BETS_DIR / bet_id
    loop = st["stages"].get("loop") or {}
    rid = loop.get("_run_id")
    if not rid:
        die(f"{bet_id} has no loop run; `run` first")
    info = get_run(rid)
    status = info.get("status")
    if status in ("running", "pending"):
        die(f"{bet_id}: run {rid[:8]} is still {status}; nothing to resume")
    if status == "completed":
        skipped = {stage_named(n["name"]) for n in info.get("nodes") or [] if n.get("status") == "skipped"}
        if "ship" not in skipped:
            die(f"{bet_id}: run {rid[:8]} completed; `collect` it")
        if "build" in skipped and not at:
            # epd_loop v8: the plan stage said BLOCKED, so nothing was built. Building now would skip
            # again; the owner's answer (or a new pitch) is what unblocks it.
            out = info.get("workflow_output") or {}
            die(f"{bet_id}: the plan stage said BLOCKED: {out.get('blocked_because')!r}. `collect` it, and "
                f"take the question to the owner; `resume --at plan` plans it again")
        # The build ended without the judges' approval (at its round cap), so nothing shipped: another
        # build from the branch is a resume at `build`.
        at = at or "build"
    # "2 node(s) failed: build/deploy, build/cleanup" -> the first failed top-level stage. A run
    # that was interrupted (server restart) or cancelled names none: the stage to redo is then the
    # first one that did not complete, which is the one that was running.
    failed = re.findall(r"(?:^|[:,]\s*)([a-z_]+)(?:/[a-z_/]+)?", info.get("error_message") or "")
    failed = [stage_named(f) for f in failed if stage_named(f) in STAGES]
    if not failed:
        done = {stage_named(n["name"]) for n in info.get("nodes") or [] if n.get("status") == "completed"}
        failed = [s for s in STAGES if s not in done][:1]
    if not failed:
        die(f"{bet_id}: run {rid[:8]} ended {status} but names no failed stage: {info.get('error_message')!r}")
    stage = min(failed, key=STAGES.index)
    at = stage_named(at)
    if at:
        if at not in STAGES:
            die(f"--at must be one of {', '.join(STAGES)}")
        if STAGES.index(at) > STAGES.index(stage):
            log(f"note: starting at `{at}` although `{stage}` is where the run failed "
                f"({info.get('error_message')}); what `{stage}` delivered is kept")
        stage = at
    require_bet_window(bet_id, plan=stage == "plan")
    require_models(f"resuming {bet_id} at `{stage}`")
    before = STAGES[STAGES.index(stage) - 1] if STAGES.index(stage) else None
    source = rid
    own = checkpoints(rid)
    go_on = bool(own) and not asked_at and status != "completed" and stage != "plan"
    if go_on:
        seq = max(c["sequence"] for c in own)
    else:
        # A fork lists only the checkpoints it wrote itself; the stages it restored are checkpoints
        # of the run it was forked from. A second resume of the same stage therefore forks the
        # original again, at the same point.
        # a run from before epd_loop v13 checkpointed the plan as `tasks`
        names = old_names(before) if before else set()
        seqs = [c["sequence"] for c in own if c.get("node_name") in names and c.get("status") == "completed"]
        if before and not seqs and loop.get("_forked_from"):
            source = loop["_forked_from"]
            seqs = [c["sequence"] for c in checkpoints(source)
                    if c.get("node_name") in names and c.get("status") == "completed"]
        if before and not seqs:
            die(f"{bet_id}: run {rid[:8]} has no completed checkpoint for `{before}` to fork from")
        seq = max(seqs) if seqs else 0

    slug = f"epd-{bet_id}"
    claim = f"{CONTAINER_WORKSPACES}/repos/{REPO_NAME}/claims/{slug}.json"
    wt = f"{CONTAINER_WORKSPACES}/repos/{REPO_NAME}/worktrees/{slug}"
    if STAGES.index(stage) <= STAGES.index("build"):
        r = in_server(f"python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(\"run_id\",\"\"))' {claim} 2>/dev/null")
        if r.stdout.strip() == rid and not go_on:
            in_server(f"rm -f {claim}")
            log(f"cleared the claim on {slug} held by the failed run")
        r = in_server(f"git -C {wt} status --porcelain 2>/dev/null | wc -l")
        if r.returncode == 0 and r.stdout.strip() not in ("", "0"):
            patch = bdir / f"build-{rid[:8]}.patch"
            diff = in_server(f"git -C {wt} add -N . && git -C {wt} diff")
            write(patch, diff.stdout)
            in_server(f"git -C {wt} reset -q --hard && git -C {wt} clean -qfd")
            log(f"the failed attempt left {r.stdout.strip()} uncommitted paths in {slug}; kept as {patch.name}, worktree reset")

    if go_on:
        log(f"== {bet_id}: going on with `{stage}` from its last finished step (fork of {source[:8]} "
            f"at its latest checkpoint, {seq}) ==")
    else:
        log(f"== {bet_id}: resuming at `{stage}` (fork of {source[:8]} after `{before}`, checkpoint {seq}) ==")
    share_bet_dir(bdir)  # the stages that run again write there too
    if stage == "plan":
        plan_snapshot(bet_id)  # planning again: against what the build would start from now
        mkdir_shared(bdir / "plan")
    # A resume is the owner's go: a bet that waited for another (`turn`) starts a new 24 h wait.
    (bdir / "turn.json").unlink(missing_ok=True)
    if stage in ("plan", "build") and not go_on:
        # at its plan or its build it goes to the back of the line, as a retry does (start_bet);
        # after the build, or going on with it, it keeps its place, so later bets still wait for it
        st["plan_started"] = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    new = fork_run(source, seq, "epd_loop", loop_inputs(bet_id, planning=stage == "plan"), LOOP_WORKSPACE)
    st["stages"]["loop"] = {"_run_id": new, "_launched": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
                            "_forked_from": source, "_fork_sequence": seq, "_went_on": go_on,
                            "_replaces": rid, "_replaced_because": info.get("error_message") or status}
    save_state(st)
    log(f"epd_loop → run {new}")
    log("   it is temper's now; `epd_loop.py collect` records the outcome once it is done")


def cmd_collect(keep: bool) -> None:
    """Record what the last run produced, once temper is done with it. Safe to call early: a run
    still going is reported, not touched."""
    rounds = open_rounds()
    if rounds:
        for rnd in rounds:
            collect_round(rnd, keep)
        return
    bets = open_bets()
    if bets:
        for bet_id in bets:
            collect_bet(bet_id, keep)
        return
    log("nothing out: no proposal and no bet running")


def collect_bet(bet_id: str, keep: bool, retry: bool = False) -> bool | str:
    """Record what a bet's loop run produced. True when the bet is settled (collected, now or
    before); "parked" when its run is waiting at a gate for the owner's word; "running" when it is
    still working; False when it failed or needs the owner some other way; "retry" when the caller
    asked to start it over and may."""
    st = load_state(bet_id)
    loop = st["stages"].get("loop") or {}
    rid = loop.get("_run_id")
    if not rid:
        if retry:
            return "retry"
        log(f"{bet_id} is {st['status']} with no loop run: `next` runs its stages here, `run --retry` "
            f"submits it to temper, `reject` drops it")
        return False
    if loop.get("_collected"):
        log(f"{bet_id}: run {rid[:8]} already collected ({st['status']}); "
            + ("`stage measure --bet` when the deploy is done" if st["status"] == "shipped" else
               "`resume`, `stage <name> --bet`, or `reject` to move it"))
        return False
    info = get_run(rid)
    status = info.get("status")
    if status in ("running", "pending"):
        waiting = [d for d in run_gate_decisions(rid) if d.get("status") == "waiting"]
        if waiting:
            pr = (st["stages"].get("ship") or {}).get("pr") or ""
            since = str(waiting[0].get("opened_at") or "")[:16]
            where = pr or f"temper's UI, at `{waiting[0].get('node_name')}`"
            log(f"{bet_id}: waiting for you since {since} — merge it, send it back with a note, "
                f"or close it: {where}")
            return "parked"
        running = [n["name"] for n in info.get("nodes") or [] if n.get("status") == "running"]
        log(f"{bet_id}: run {rid[:8]} is still {status} (running={running}, "
            f"cost=${info.get('total_cost_usd') or 0:.2f}); nothing to collect yet")
        try:
            turn = json.loads(read(BETS_DIR / bet_id / "turn.json") or "{}")
        except ValueError:
            turn = {}
        if "turn" in running and turn.get("blockers") and not turn.get("cleared"):
            what = "; ".join(f"{b['bet_id']} (" + ("still planning" if b.get("planning") else
                                                    ', '.join(b['files'])) + ")" for b in turn["blockers"])
            log(f"   planned, and waiting since {str(turn.get('since'))[:16]}Z for {what}: an earlier bet "
                f"changing the same files is merged or closed first. It builds on master then.")
        return "running"
    if status != "completed":
        why = "rate limited: the work is fine, the account is not" if rate_limited(rid) else info.get("error_message")
        if retry:
            log(f"{bet_id}: run {rid[:8]} ended {status} ({why}); starting the bet over as asked")
            return "retry"
        log(f"{bet_id}: run {rid} ended {status}: {why}")
        log("   `resume` forks it at its last good stage; `run --retry` starts the bet over; "
            "`reject <id> --why` drops it. A PR already open is decided on GitHub, then `stage deploy --bet`.")
        return False
    out = {k: unstr(v) for k, v in (info.get("workflow_output") or {}).items()}
    # A completed run that reports nothing is not a run that did nothing. Temper mapped no
    # workflow outputs on resumed runs until the fix in temper_ai/stage/executor.py, and the
    # driver wrote "stopped after build=None" over b004 -- a bet whose PR was merged, deployed
    # and measured. Recording a false outcome is worse than recording none, and the bet's own
    # files say what happened: `stage` writes state.json as each stage lands.
    if not out and any(v for v in (st.get("stages") or {}).values()):
        log(f"{bet_id}: run {rid[:8]} completed but reported no outputs — leaving the bet as "
            f"`{st.get('status')}`, which its own files recorded. Nothing is collected from it.")
        log("   this is temper's, not the work's: check the run in the UI, then "
            f"`stage <name> --bet {bet_id}` for whatever is genuinely left.")
        return False
    out["_versions"] = config_versions("epd_loop")
    out["_run_id"] = rid
    out["_launched"] = loop.get("_launched")
    out["_cost_usd"] = info.get("total_cost_usd")
    out["_duration_s"] = info.get("duration_seconds")
    finish_loop(st, out, keep)
    return True


def finish_loop(st: dict, out: dict, keep: bool) -> None:
    """The bookkeeping after a loop run: state, ledger, the build's stack, the worktree."""
    bet_id = st["bet_id"]
    out["_collected"] = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    st["stages"]["loop"] = out
    bet = st["stages"].get("bet") or json.loads(read(BETS_DIR / bet_id / "bet.json") or "{}")
    shipped = out.get("shipped")  # deploy's status: shipped | changes_requested | closed | None
    verdict = (settle_verdict(out, criteria_reach_of(BETS_DIR / bet_id), out.get("accepted_unreachable"),
                              out.get("verify_threshold_checks")) if out.get("verdict") else None)
    if verdict in TERMINAL:
        st["status"], outcome = verdict, outcome_line(out, verdict)
    elif shipped in ("changes_requested", "closed"):
        st["status"], outcome = shipped, None  # deploy wrote the owner's word on the PR
    elif shipped == "shipped":
        st["status"], outcome = "shipped", f"shipped as {out.get('merge_sha', '')[:12]}; not measured"
    elif out.get("plan_status") == "BLOCKED":
        st["status"], outcome = "stopped", f"plan BLOCKED: {out.get('blocked_because')}"
    else:
        st["status"], outcome = "stopped", f"stopped after build={out.get('build_verdict')}"
    # A stopped bet collected with --keep holds its worktree, branch and claim on purpose (a hand fix
    # goes on in them); `held` says so, for temper's leftovers audit (epd_leftovers), which reads
    # state.json. Without --keep it is released below, so nothing is held.
    if st["status"] == "stopped" and keep:
        st["held"] = {"since": out["_collected"], "why": "collected with --keep: kept for a hand fix"}
    else:
        st.pop("held", None)
    save_state(st)
    drop_plan_snapshot(bet_id)  # the plan is in the bet dir; a resume at `tasks` makes a new snapshot
    ledger_upsert(bet_id, title=bet.get("title") or "", threshold=bet.get("threshold") or "",
                  status=st["status"], outcome=outcome)
    log(f"bet:     {bet.get('title')}")
    log(f"build:   {out.get('build_verdict')} — {out.get('implement_commit')}")
    log(f"ship:    {out.get('shipped')} {out.get('pr') or ''}")
    log(f"outcome: {st['status']} — {out.get('outcome_summary') or ''}")
    if st["status"] == "shipped":
        log(f"   measure did not report; `epd_loop.py stage measure --bet {bet_id}` runs it alone")
    note_waits_for_close(st, out)
    # The build keeps its dev stack up so the PR the owner decides on links to a running candidate;
    # once the PR is decided (or the run stopped short of one), it has done its job.
    if out.get("env_name") and not keep:
        standee_down(str(out["env_name"]))
    if shipped in ("shipped", "changes_requested", "closed"):
        release_task(bet_id)
    elif st["status"] == "stopped" and not keep:
        # Stopped short of a PR: nothing waits for the owner's word, so nothing would ever release it
        # (b047/b052 held a claim, worktree, branch and stack volume from 09-25 to 10-04). Its commits
        # are on no PR, so the branch goes to origin first; a resume builds on it from there
        # (task_worktree picks a pushed branch back up).
        if push_branch(bet_id):
            release_task(bet_id)


def push_branch(bet_id: str) -> bool:
    """Push a stopped bet's branch to origin, so release_task can delete the local one. True when
    the commits are safe: pushed, or there is no branch. False (and nothing released) otherwise.

    The same way `ship` pushes (the branch is fetched from the main clone into REPO_CHECKOUT, then
    pushed); the copy in REPO_CHECKOUT is dropped afterwards, origin has it. A push to a branch
    other than master runs no CI (rollcall's ci.yml: push to master, pull requests).
    """
    slug = f"epd-{bet_id}"
    main = f"{CONTAINER_WORKSPACES}/repos/{REPO_NAME}/main"
    if in_server(f"git -C {main} rev-parse -q --verify refs/heads/{slug}").returncode != 0:
        return True
    trust_main_clone()
    ok = sh(["git", "fetch", "-q", "--force", str(MAIN_CLONE), f"{slug}:refs/heads/{slug}"],
            cwd=REPO_CHECKOUT, check=False).returncode == 0
    ok = ok and sh(["git", "push", "-q", "--force-with-lease", "origin", slug],
                   cwd=REPO_CHECKOUT, check=False).returncode == 0
    sh(["git", "branch", "-D", "-q", slug], cwd=REPO_CHECKOUT, check=False)
    if not ok:
        log(f"note: could not push {slug} to origin; its worktree, branch and claim stay (nothing released)")
        return False
    log(f"pushed {slug} to origin, so its commits outlive the release")
    return True


def release_task(bet_id: str) -> None:
    """Remove the build's worktree and local branch, and release its claim, once the PR is decided.

    The build keeps all three so that `ship` has a branch to push (epd_loop.yaml, the build node);
    what it pushed is the pull request, which holds every commit whatever the owner did with it, so
    the local copies are no longer the only ones. Same three steps as task_cleanup, in the same
    place (the server container, whose paths the clone's worktree records use), without its refusal:
    after a squash merge the commits are on origin as the PR and nowhere else, and GitHub may have
    deleted the branch, which task_cleanup would read as unpushed work. A worktree with uncommitted
    changes is left alone, and said so: whatever put them there is not this driver.
    """
    slug = f"epd-{bet_id}"
    root = f"{CONTAINER_WORKSPACES}/repos/{REPO_NAME}"
    main, wt, claim = f"{root}/main", f"{root}/worktrees/{slug}", f"{root}/claims/{slug}.json"
    r = in_server(f"git -C {wt} status --porcelain --untracked-files=all 2>/dev/null | wc -l")
    if r.returncode == 0 and r.stdout.strip() not in ("", "0"):
        log(f"note: {slug} has {r.stdout.strip()} uncommitted path(s); the worktree stays")
        return
    steps = (
        f"if [ -d {wt} ]; then git -C {main} worktree remove --force {wt} && echo 'worktree removed'; fi; "
        f"git -C {main} worktree prune; "
        f"if git -C {main} rev-parse -q --verify refs/heads/{slug} >/dev/null; then "
        f"git -C {main} branch -D -q {slug} && echo 'branch deleted'; fi; "
        f"if [ -f {claim} ]; then mkdir -p {root}/claims/released && "
        f"mv {claim} {root}/claims/released/{slug}.$(date -u +%Y%m%dT%H%M%SZ).json && echo 'claim released'; fi"
    )
    r = in_server(steps)
    done = ", ".join(r.stdout.strip().splitlines()) if r.stdout.strip() else "nothing to release"
    if r.returncode != 0:
        log(f"note: releasing {slug} did not finish ({r.stderr.strip()[:200]}); {done}")
    else:
        log(f"released {slug}: {done}")


def run_stage(name: str, st: dict, keep: bool) -> None:
    # `ship` arrives here through an sshd forced command, whose environment is
    # smaller than systemd's; it is the stage that most needs this check.
    require_tools("standee", "docker", "git")
    name = stage_named(name)
    if name == "plan":
        stage_tasks(st)
    elif name == "build":
        stage_build(st)
    elif name == "ship":
        stage_ship(st)
    elif name == "deploy":
        stage_deploy(st)
    elif name == "measure":
        stage_measure(st, keep, market=market_now())
    else:
        die(f"unknown stage {name}")


def cmd_next(until: str | None, keep: bool) -> None:
    """The open bet's stages one at a time, here, from wherever it is. Takes the top of the backlog
    when no bet is open. For redoing stages by hand; `run` is the loop."""
    ensure_backlog()
    record_declines()
    bet_id = open_bet() or pick_bet()
    if not bet_id:
        waiting = waiting_bets()
        die(f"nothing in {BACKLOG}" + (f"; {len(waiting)} candidate(s) waiting: {', '.join(waiting)}" if waiting
                                       else "; no candidates on file -- `run --propose`"))
    st = load_state(bet_id)
    while True:
        status = st["status"]
        stage = NEXT_STAGE.get(status)
        if stage is None:
            if status in TERMINAL:
                log(f"{bet_id} is finished ({status})")
            elif status == "running":
                log(f"{bet_id} is running in temper ({(st['stages'].get('loop') or {}).get('_run_id', '')[:8]}); `collect` it")
            else:
                log(f"{bet_id} is {status}; nothing runs automatically from here")
            return
        log(f"== {bet_id}: {stage} ==")
        run_stage(stage, st, keep)
        st = load_state(bet_id)
        if until and stage == stage_named(until):
            return
        if st["status"] in TERMINAL:
            return


def cmd_status() -> None:
    rows = ledger_rows()
    if not rows:
        print("no bets yet; `run` proposes some")
    for r in rows:
        print(f"{r['bet_id']}  {r['date']}  {r['status']:13s}  {r['title'][:60]}")
        if r.get("outcome"):
            print(f"      {r['outcome'][:120]}")
    titles = {r["bet_id"]: r["title"] for r in rows}
    ensure_backlog()
    listed = backlog()
    print(f"\nqueue ({BACKLOG}):" + ("" if listed else " empty"))
    for i, (b, note) in enumerate(listed, 1):
        print(f"  {i}. {b}  {titles.get(b, '?')[:60]}" + (f"  -- {note}" if note else ""))
    unrecorded = [(b, why) for s, b, why, mark in backlog_lines() if s == "declined" and not mark]
    if unrecorded:
        print("declined, not yet recorded (`run` or `next` records them): "
              + ", ".join(f"{b} ({why})" if why else b for b, why in unrecorded))
    declined = [r for r in rows if r["status"] == "rejected"]
    if declined:
        print("declined:")
        for r in declined:
            print(f"  {r['bet_id']}  {r['title'][:50]}  -- {r['outcome'].removeprefix('declined: ').removeprefix('rejected: ')[:80]}")
    waiting = [b for b in waiting_bets() if b not in {x for x, _ in listed}]
    if waiting:
        print(f"waiting for your word (in neither list): {', '.join(waiting)}")
    for rnd in open_rounds():
        rd = load_round(rnd)
        print(f"\nproposal out: {rnd} (run {rd.get('_run_id', '')[:8]}); `collect` when it is done"
              + (f"\n    focus: {rd['focus']}" if rd.get("focus") else "")
              + (f"\n    lens: {rd['lens']}" if rd.get("lens") else ""))
    for b in open_bets():
        st = load_state(b)
        rid = (st["stages"].get("loop") or {}).get("_run_id", "")
        print(f"\nopen bet: {b} ({st['status']}" + (f", run {rid[:8]}" if rid else "") + ")"
              + (f"; next stage here: {NEXT_STAGE[st['status']]}" if NEXT_STAGE.get(st["status"]) else ""))
    waiting_close = bets_waiting_for_close()
    if waiting_close:
        print(f"\nwaiting for the close (`after-close` measures them again): {', '.join(waiting_close)}")


def cmd_down(what: str) -> None:
    """Tear down a bet's stacks, or a proposal round's (`r001`)."""
    if what.startswith("r"):
        env = load_round(what).get("env")
        if env and not standee_down(env):
            die(f"{env} is not all down (above)")
        return
    st = load_state(what)
    left = []
    for key in ("report", "build", "loop"):
        env = (st["stages"].get(key) or {}).get("env") or (st["stages"].get(key) or {}).get("env_name")
        if env and not standee_down(str(env)):
            left.append(str(env))
    if left:
        die(f"not all down: {', '.join(left)} (above)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    r_ = sub.add_parser("run", help="one turn: collect what finished, then the top backlog bet as one temper run, "
                                    "or a proposal when there is nothing planned; returns once submitted")
    r_.add_argument("--propose", action="store_true", help="walk the product and write candidates, whatever the backlog holds")
    r_.add_argument("--retry", action="store_true", help="start the open bet over if its run failed")
    r_.add_argument("--keep", action="store_true", help="leave the stacks up")
    r_.add_argument("--wait", action="store_true", help="block until the run ends and collect it here")
    p = sub.add_parser("propose", help="walk the product on the Alpaca paper account and write candidates now, "
                                       "whatever else is out; market hours only, unless --after-close; returns once "
                                       "submitted")
    p.add_argument("--count", type=int, help="rounds to start: 1 (rounds take turns on the one paper account)")
    p.add_argument("--focus", action="append", default=[], metavar="TEXT",
                   help="the part of the product the round's walkers stay in")
    p.add_argument("--when-open", action="store_true",
                   help="if the market is shut or closes within the hour, arm the round for the next open "
                        "instead of refusing")
    p.add_argument("--after-close", action="store_true",
                   help="walk now with the market shut: the walkers are told so and place no orders, and the "
                        "jobs are the ones done after the close (refused while the market is open)")
    p.add_argument("--lens", default="", metavar="TEXT",
                   help="who walks, instead of the user the profile describes (every persona is that kind of "
                        "person); the walkers, the report and the bet writer are told")
    p.add_argument("--keep", action="store_true", help="leave the stacks up")
    rs = sub.add_parser("resume", help="fork the open bet's failed loop run at its last good stage and run the rest")
    rs.add_argument("--at", choices=STAGES + list(OLD_STAGE_NAMES),
                    help="start from this stage instead of the first that failed (`tasks` is `plan`'s old name)")
    rs.add_argument("--bet", help="which open bet, when more than one is (default: the latest)")
    c = sub.add_parser("collect", help="record what the last run (proposal or bet) produced, once temper is done")
    c.add_argument("--keep", action="store_true", help="leave the stacks up")
    ac = sub.add_parser("after-close", help="measure again, with the market shut, each bet whose criteria marked "
                                             "(after the close) waited for it (refused while the market is open)")
    ac.add_argument("--keep", action="store_true", help="leave the stacks up")
    n = sub.add_parser("next", help="the open bet's stages one at a time, here (takes the top backlog bet if none is open)")
    n.add_argument("--until", choices=STAGES + list(OLD_STAGE_NAMES))
    n.add_argument("--keep", action="store_true", help="leave the stacks up")
    a = sub.add_parser("approve", help="append a candidate to backlog.md (same as adding the line yourself)")
    a.add_argument("bet")
    a.add_argument("--note")
    r = sub.add_parser("reject", help="turn a candidate down for good")
    r.add_argument("bet")
    r.add_argument("--why", required=True)
    r.add_argument("--duplicate-of", metavar="BET", help="the same problem as BET; not counted as a verdict")
    s = sub.add_parser("stage", help="run one stage alone, on the bet's files")
    s.add_argument("stage", choices=STAGES + list(OLD_STAGE_NAMES))
    s.add_argument("--bet", required=True)
    s.add_argument("--keep", action="store_true")
    d = sub.add_parser("down", help="tear down a bet's stacks (b004) or a proposal's (r001)")
    d.add_argument("what")
    sub.add_parser("scorecard", help="the owner's decisions on bets and PRs, by the config versions that earned them")
    t = sub.add_parser("turn", help="the loop run's `turn` node, in the temper container: wait for the live "
                                    "bets that started first and change the same files, then say what "
                                    "master changed since the plan")
    t.add_argument("--bet", required=True)
    nd = sub.add_parser("nudge", help="on the host (a timer): tell the owner on Slack about a PR at his merge "
                                       "gate that bets have waited 2 hours on; once per PR, then daily")
    nd.add_argument("--test", action="store_true", help="send one test message and record nothing")
    args = ap.parse_args()

    if args.cmd == "turn":
        cmd_turn(args.bet)  # before the host's setup below: it runs as the container's user
        return

    mkdir_shared(BETS_DIR)
    mkdir_shared(REPORTS_DIR)
    if not LEDGER.exists():
        ledger_write([])
    for f in ("goals.md", "profile.md"):
        if not (LOOP_DIR / f).exists():
            die(f"{LOOP_DIR / f} is missing")

    if args.cmd == "status":
        cmd_status()
    elif args.cmd == "run":
        cmd_run(args.keep, args.wait, args.propose, args.retry)
    elif args.cmd == "propose":
        cmd_propose_many(args.count, args.keep, args.focus, args.when_open, args.after_close, args.lens)
    elif args.cmd == "resume":
        cmd_resume(args.at, args.bet)
    elif args.cmd == "collect":
        cmd_collect(args.keep)
    elif args.cmd == "nudge":
        cmd_nudge(args.test)
    elif args.cmd == "after-close":
        cmd_after_close(args.keep)
    elif args.cmd == "next":
        cmd_next(args.until, args.keep)
    elif args.cmd == "approve":
        approve(args.bet, args.note)
    elif args.cmd == "reject":
        reject(args.bet, args.why, duplicate_of=args.duplicate_of)
    elif args.cmd == "stage":
        st = load_state(args.bet)
        run_stage(args.stage, st, args.keep)
    elif args.cmd == "down":
        cmd_down(args.what)
    elif args.cmd == "scorecard":
        print(scorecard())


if __name__ == "__main__":
    main()
