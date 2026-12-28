# Departments

temper's agents and workflows are looked after by **department roles**: AI
roles that each stand in for one department of a tech company (product,
design, QA and so on) and use temper to test, improve and automate that
department's part of the work.

Each role runs its department on its own (since 2026-10-04). The
department's work is done by temper workflows the role designs, builds, tests
and keeps improving, one for each of its processes. The role orchestrates
from its home chat: small things it does itself, bigger work goes into its
queue as tasks with complete plans, and it checks what comes back. It is its
field's expert and makes the final call in its area: what to build next, how,
which trials to run, what to land. Another role's area is that role's call.
Only three things go to the owner first (see the trial rules below). On days
it worked, a role sends the owner a report at 6 am Pacific time, built from
its entries in the daily log.

Each role has a charter (what it covers, what it owns, how it tests and lands
a change) and a journal of its discipline's best practices, applied to its
agents, that grows with every trial it runs. Both are kept outside this
repository. This page is the shared part: who owns which config, and how a
role tests and lands a change.

## The roles

| Role | Department | Looks after |
|---|---|---|
| `product` | Product management | Finding and building a new product that reaches product-market fit and pays, with a temper pipeline for each product-management process: so far the market scan, the signal harvest and its quality grade (`signal_grade`), the opportunity brief (business and consumer versions), the feature screen (`feature_screen`), the confidence check before anything is built (`confidence_check`), the first-version shaping (`shape_mvp`), the fit and revenue measurement (`pmf_evidence`) and the validation engine. Its focus workflow (see "One workflow at a time" below) is the market scan, `scan_market`, which also covers a single sector when its `frame` names one. New products only: RollCall's loop is not its part. |
| `marketing` | Product marketing | `blog_writer` and its agents, `positioning` (a product's positioning and messaging hierarchy from an evidence folder) with its evidence script, and `positioning_grade`; next, launch notes for what the loop ships. |
| `design` | Design | The personas, walks and report stage; model-free full-page web evidence (`capture_page`, a candidate for the shared tool library: untouched first screen, reject-only consent, exact slices, positioned text and honest completeness; [capture contract and library entry](capture-page.md)); measured design reviews and their planted-problem grader; editable Penpot homepage workflows (v1 templates; v2 designed in code and converted to Penpot, with a benchmark twin and a craft-critic benchmark for blind version comparison) and original vector logo workflows with direction and final gates; a product's design files (DESIGN.md + tokens.json, registry `design/products.yaml`), the brief-led product foundation workflow (`design_foundation_v1`, `design_foundation_v1_bench`), and the shared research step that runs before a design when they are missing (`design/bin/design_research.py`, used by `design_homepage_v2` and `design_logo_v1`); a helper for the host's free local image models (`design/bin/design_image.py`); the app-screen workflow, stage by stage with a contract per stage and frozen known cases (`design_app_screen_v1`) ([design.md](design.md), [design-logo.md](design-logo.md), [design-files.md](design-files.md), [design-app-screen.md](design-app-screen.md)). |
| `architecture` | System architecture | The plan stage (lead, architect, check), the build's reviewer, the code lens, the structure and pattern graders, the build rules, `code_review`, and the land-check draft of big temper branches (`arch_land_check`) with its grader, and the no-model browser check of the Team's first app or a new build of it (`first_app_check`, its `profile` input). |
| `frontend` | Frontend engineering | The plan stage's frontend engineer, `frontend_dev`, and the frontend side of every build. |
| `backend` | Backend engineering | The plan stage's backend engineer, the build workflow with its planner, coder and verdict steps, the build replays and grader. |
| `qa` | QA | The plan stage's QA engineer, the reach and break lenses, the build's test run and browser check, the walkers' seeded accounts, the planted-bug grader (`epd_qa_grade`), the flaky-test report (`qa_flaky_report`). |
| `systems` | System engineering | Claims, worktrees, portable container git stages (`code_checkout`, `code_save`, `code_land`, [docs/code-checkout-save-land.md](code-checkout-save-land.md)), test stacks, deploys, cleanup, shipping, the probe, the leftover audit, RollCall's release hook for `wt deploy` (master goes live two minutes after the last land, one release at a time, [below](#rollcalls-continuous-deployer)), temper-ci (the commit status, the live check after each deploy with the owner's controls tried on quiet $0 runs, and its revert), the zero-cost smoke workflows, the gate's shared test Postgres (scripts/test-postgres.sh and tests/pgtier.py's per-run schemas; the TIER list stays open to anyone adding tests), and the hook's and ad-hoc pytest's entry to the shared machine test pool (tests/machine_slot.py, docs/testing.md; wt slot itself belongs to Ops). |
| `security` | Security | The build's security read and its diff scan, and the security reviewer of `code_review`. |
| `data` | Data & analytics | The measure stage, the stage scorecard and its judge, the walk report, and the plan stage's numbers engineer. |
| `docs` | Docs (archived 2026-12-24) | Nothing. `product` now owns the knowledge-folder check (`.temper/`), the capability maps and this page. |

Two owners are not departments:

- **temper**: the engine (`temper_ai/`), the integrations (GitHub, Linear,
  Notion, Slack, Telegram), the demos, the settings, triggers and MCP
  servers they use, and the no-model custody proofs of a run's workspace
  (`custody/`: `private_parent_proof` shows that an ordinary run can make a
  private folder in its workspace that outlives its box).
- **RollCall**: runs the EPD loop (firing bets, gates, merges) and owns how
  its stages connect: `epd_loop`'s wiring and the scripts around it. It also
  owns the loop's proposal side: the problems, bets and pitches, the pitch
  review with its fit lens, and their graders (product handed them back on
  2026-10-01 to work on new products only).

## Who owns what

- Every agent and workflow under `configs/` (outside `local/` folders) has
  exactly one owner, listed in the [table](#the-ownership-table) below.
- A department owns its agents, plus its own test and automation workflows.
- A step several departments use has one owner: the one whose work it mostly
  does. The others propose changes through that owner.
- A config that is added, renamed or removed changes its row here in the same
  commit, and a new one gets its owner when it is added. The roles keep this
  page up to date, each its own rows.
- `local/` folders are per installation (gitignored) and have no rows.

## How a role tests and lands a change

The same six steps for every role, built on what temper already has. A live
config is never edited to try something.

**One workflow at a time**: each department works on one workflow (or, for a
role without workflows, one initiative), its focus, until that workflow is
great, and only then moves to the next. Until then, its own-initiative work
builds no new workflow and adds nothing to its other workflows; own-initiative
tasks on anything else wait in the role's queue, paused or set to run after
the focus task. Work that the owner or another department asks for directly
can still go ahead. The other workflows may keep running where they're needed,
with their output treated as unproven, and real breakages are still fixed.
The role decides what great means, as the expert in
its field: it writes the bar before testing, from its field's best practice,
and holds the workflow to it with the method below (each stage tested alone,
scripts before models, measured checks first). It records in its journal which
workflow is its focus and why, and when that workflow became great, with the
proof. One workflow that can be trusted is worth more than ten that can't.

**Start runs only through the server**: the dashboard, the API
(`POST /api/runs`), `temper_start_run`, Slack/Telegram, or `temper run`, which
now goes through the server too. A run started anywhere else never shows on
the dashboard.

1. **Build a candidate next to the live config.** Either a `_next` copy that
   only a test workflow uses (as `task_implement_next` and `task_review_next`
   are for the build pair), or a config in a `local/` folder under `configs/`
   (gitignored, this installation only). Configs are found by name, so a
   candidate always gets a name of its own, never a live config's.
2. **Test each stage alone, then re-run past work with it.**
   - **Each stage alone first.** Before any whole run, run each new or
     changed stage on its own, on fixed inputs whose right answers are known:
     cases it must catch, and clean cases it must pass. Run an AI stage more
     than once, to see that it's steady. To run an agent stage alone, give it
     a one-node test workflow that calls the same agent, with the fixed
     inputs as run inputs (as `epd_review_replay` does for the reviewer).
     Fix the stage until it does its job; only then run the whole workflow.
     When a whole run goes wrong, test the doubtful stage alone instead of
     re-running everything.
   - **Then re-run past work.** Either fork a past run onto a candidate
     workflow (`POST /api/runs/fork` takes the `workflow` to continue on,
     the `source_execution_id` and the checkpoint `sequence`; the new run
     shares the old one's history up to that point, then goes on by
     itself), or use a replay workflow: `epd_build_replay` (a past bet
     built again by the candidate coder and reviewer), `epd_review_replay`
     (the candidate reviewer alone on a past change), `epd_build_new` (a
     new project from nothing), or `epd_probe` (the deploy and verify
     mechanics, with no model work except the browser check).
3. **Grade both**, the live config's work and the candidate's, with the role's
   grader (below). Measured checks come first: whatever a script can count or
   measure decides by itself. A model judge counts only for what can't be
   measured, and only after it has given the right answer on known cases in
   every one of several runs. A role without a grader builds one first, and
   checks it against verdicts the owner has already given.
4. **Compare score and cost.** A candidate that scores the same for less is a
   winner too.
5. **Land only a winner.** Promote the candidate into the live config in a
   worktree of its own, and land it through the repository's gate: lint,
   types, the tests (including `tests/test_epd`), the frontend and e2e (the
   browser tests that need no temper) must all pass before master moves. temper-ci deploys a landed commit by itself once
   no run is going, checks it live and reverts it if that fails; temper is
   never restarted by hand. Configs reach runs only from master: each run's worker reads
   `configs/` from master when it starts.
6. **Record it.** The result goes into the role's journal: what changed, both
   scores and costs, the run ids. A change to an EPD agent affects live bets
   from the next run on, so RollCall is told as well.

**Building a new workflow**

A role builds a new workflow only for a process that no existing workflow can
do with a different input, and, on its own initiative, only once its focus
workflow is great (see "One workflow at a time" above).

- **Deterministic steps first.** Every step that a script or tool can do
  (fetch, count, measure, compare, check against a rule or a number,
  transform, check a format) is a script step, not an agent. An agent goes
  only where judgment or language is really needed (reading meaning,
  writing, taste); it gets fixed inputs and a checklist, and writes
  structured output that a script checks. The role turns a model's judgment
  into a measured check wherever it can, starting with decisions the model
  keeps making. Every model step is one more place where results can vary
  from run to run and money is spent, so a role that changes a workflow
  also looks for model steps that a script could do.
- **Then the same six steps.** The new workflow is the candidate (in a
  `local/` folder while it's tried), and the way the work is done now, by
  hand or by an older workflow, is the live side.

**Trial rules**

- Never trial on live bets: stage tests, forks and replays only.
- Trials have no spending cap: the role decides what to run.
- Before a big run, check the spare subscription allowance, and wait when a
  subscription is near its weekly limit.
- Only three things go to the owner first: spending real money (buying
  something or signing up for a paid service), anything public or sent to
  people outside, and deleting something that can't be restored. Everything
  else in its area the role decides, and notes why.
- Delete local candidates when the trial is over.

### Graders and test workflows

| Workflow | What it grades or tries | Owner |
|---|---|---|
| `epd_pitch_grade` | A pitch, against what happened to the pitch the loop built for the same problem | RollCall |
| `epd_lens_grade` | A pitch review: which known problems it caught, and whether its other findings were real | RollCall |
| `epd_plan_grade` | A plan, against what happened to the plan the loop built for the same pitch | architecture |
| `epd_structure_grade` | A codebase built from nothing: structure, architecture, keeping to its patterns | architecture |
| `epd_pattern_audit` | One change: how well it kept to the patterns already there | architecture |
| `epd_review_replay` | The candidate reviewer alone, on a past change | architecture |
| `arch_land_check_grade` | An `arch_land_check` draft, against Architecture's own land check of the same branch: mechanical facts, verdict, finding recall, false must-fixes | architecture |
| `epd_build_grade` | One finished build of a bet, graded blind | backend |
| `epd_build_replay`, `epd_build_new` | The candidate coder and reviewer, on a past bet or a new project | backend |
| `epd_scorecard` | Every stage of one shipped bet, by three judges who don't see each other | data |
| `epd_probe` | Claim, worktree, stack, deploy, verify and cleanup, pass or fail | systems |
| `smoke_test`, `gate_smoke`, `ci_*` | An installation, at no model cost: temper-ci runs `smoke_test`, `ci_slow` (stop, then resume), `gate_smoke` (a gate answered through the API) and `ci_box_env` on the live temper after each deploy, quiet and tidied away (docs/ci-gate.md); the rest are run by hand | systems |
| `signal_grade` | A finished signal harvest, against its own evidence: arithmetic, confidence, candidates, provenance, blocked sources, scope and competitor claims (also runs at the end of every `signal_harvest`) | product |
| `positioning_grade` | One positioning document, against its own evidence folder: Dunford's five components, the messaging hierarchy, every claim traced to a quote, plain words (soundness, not appeal) | marketing |
| `epd_qa_grade`, `epd_qa_case` | The build's test run and browser check, on copies of past changes with known bugs planted and on clean controls: what each check caught, its false alarms, harness faults apart, cost and time | qa |
| `qa_flaky_report` | A repository's tests on one commit, N runs of its CI: which tests are flaky (failed and passed on the same code) or broken, their rates and first error lines, checks that failed without test lines apart, and how often the live build counted each as a new failure | qa |

To grade a positioning document, put `positioning.md`, `positioning.json` and its
evidence folder in a run workspace (the format is
`configs/agents/positioning_grade_assets/FORMAT.md`; the workspace needs the
UID 999 ACL from [product-runs.md](product-runs.md#workspace-permissions)),
then run `temper run positioning_grade --workspace DIR --detach` (add
`-i document=PATH` when the document is not `positioning.md` at the top).
The grade is in `state/positioning_grade/quality.md` and `quality.json`:
pass, revise or unknown per criterion P1-P8 and overall. A grade costs about
$0.40 and a minute. Grade each document in a fresh workspace. The fictional
benchmark and its scorer are in `tests/test_positioning_grade/benchmark/`.

To write a positioning document, gather its evidence on the host with
`python3 configs/marketing/bin/gather_evidence.py SOURCES.json --out DIR`
(SOURCES.json lists files, sections, pages and git logs to copy; each copy
starts with its origin and date, and the script refuses names that look like
secrets or databases). Keep each source's note to plain facts about the source,
never framing: the agents quote header lines like source text. Read the folder
by hand before using it. Copy it into a fresh run workspace (UID 999 ACL as
above), then run
`temper run positioning --workspace DIR -i product=NAME -i evidence_dir=evidence --detach`.
The workflow writes `positioning.md` and `positioning.json` in the format
above, from the evidence folder only (no web): competitive alternatives,
attributes and value, segment and category, then the document; a no-model
check runs `positioning_grade`'s checker and a reviser fixes what it finds, at
most twice. Notes per stage are in `state/positioning/`. Grade the result with
`positioning_grade` in another fresh workspace. A run costs about $2-4 and
5-7 minutes.

To grade the build's checks on planted bugs, make a corpus first: a git bundle
with one branch per case, each on a past merged commit (a planted case changes
one thing in app code, never a test; a control has no bug, for instance an
empty commit on top), and a manifest written before any run, with each case's
expected catcher, the criterion it breaks and the symptom a person would see
(the formats are in `configs/epd/bin/qa_grade_score.py`). A planted bug that
turns out to change nothing (an equivalent mutant) moves to the manifest's
`replaced` list, with why, and a new case takes its place; the grade lists it
and never counts it. Keep a private
project's corpus out of this repository; put the bundle and the manifest under
`workspaces/`, where runs see them at the same path. Start one `epd_qa_case`
run per case: it runs the live `task_test` on the case with the clean commit as
base and, with `run_verify`, deploys the case to a dev stack from a copy of the
bundle (nothing is pushed) and runs the live `task_verify` with the bet's task,
criteria and a seeded login. Write each finished run as `<case>.json`, then run
`epd_qa_grade` (`manifest`, `results`, `out`, and `compare_with` for a second
round of the same cases: checks that pass in one round and fail in the other
are flaky). The grade is `grade.md` and `grade.json` in `out`. `task_test`
costs no model money; the browser half costs what `task_verify` costs.

To find flaky tests, start `qa_flaky_report` through the API or the dashboard
(its steps are laid out from `runs` when the run starts, which `temper run`
cannot do) with `repo` (a git bundle, or a repository the runs can read, under
`workspaces/`), `commit`, `out`, and `runs` (default 20) and `parallel`
(default 3). Each repetition is the live `task_test` on its own fresh copy of
the commit, with the commit itself as base, so every failure is listed with its
test id. A test that failed in some repetitions and passed in others is flaky;
one that failed in all is broken; a check that failed without naming a test is
an infrastructure flake, listed apart. The report is `report.md` and
`report.json` in `out`, with each test's rate, first error line and the
repetitions it failed in, and (`history`, on by default; asked only when a test
is flaky or broken) how often the live build's `task_test` counted it as a new
failure. Twenty repetitions find a test
that fails 10% of the time about 88% of the time, and one that fails 5% of the
time only about 64%: no flaky test found is not proof there is none. It only
reports: the fix goes to whoever owns the test (temper-ai's own rule, in
[testing.md](testing.md#flaky-tests): fixed, never retried until green). No
model money, but CI time: RollCall's took 10 to 15 minutes per repetition with
3 at a time, so 20 repetitions took 75 to 115 minutes (longer on a busy
machine).

Still to build: a grader for launch notes (marketing), the walks and the UI
(design), the frontend side of a build (frontend), seeded flaws for the
security read (security), and docs (product).

A script step can check which files its own run's agents went near:
`GET http://server:8420/api/runs/{{ run_id }}/tool-calls` lists every tool call
with its attempt, agent, round and the paths it named, never their contents;
`contains=` marks the calls whose inputs hold a given string (a hidden folder, say).

## RollCall's continuous deployer

agent-tools' `wt deploy` (its docs/wt-deploy.md; `repos.rollcall.deploy` in
agent-tools' wt.yaml) puts RollCall's master live by itself: two minutes
after the last land, master's HEAD is released, one release at a time, and
lands that come in during a release go out together in the next one (owner,
2026-11-05). It also reads master's CI and undoes a release whose money tests
fail. It is switched on (`enabled: true`, RollCall rm-2badded3) and Ops runs
its user timers (`wt-deploy-tick.timer`, `wt-deploy-alive.timer`). The interim
`epd_cd` trigger, workflow and verdict script it replaced are gone (Systems
#112); its state in `~/.local/state/rollcall-cd/` was imported once into
`~/.local/state/wt/deploy/rollcall/`.

What stays here, as `wt deploy`'s hooks:

- The release: `configs/epd/bin/rollcall_cd_deploy.py deploy --sha S --kind
  deploy|undo --reason TEXT` (wt.yaml's `run` and `undo`), one release of S
  through `epd_loop.deploy_prod` (backup, up, migrate, health, its own undo).
  For `--kind deploy` it builds one candidate image at S (inside the deploy
  lock, after the order guard, before any change), checks its id says S,
  runs RollCall's owner-action gate on that id, and puts exactly that id
  live with `standee up --no-build` (`standee_put_image.py` keeps what ran
  as standee's rollback first). No staging put, no browser smoke in the
  release: staging and QA's once-live pass stay separate (Shine e645366
  Fix 3). Exit 0 live (or live already, deploy_prod's 77), 75 busy, 76 out
  of order, 1 failed or stopped before prod (deploy_prod's 78);
  `wt deploy` reads them.
- Which failures are money tests: `configs/epd/bin/rollcall_cd_money.py
  critical --repo --run --head --list` (wt.yaml's `ci.critical_check`), by
  RollCall's `scripts/money-tests.toml`.
- It builds from its own plain clone, `/home/shinelay/rollcall-deploy`,
  detached at the commit and clean; the live data stays where it is: in
  `~/rollcall` or `~/live-data/rollcall`, whichever holds the database when
  the release starts (`rollcall_home.py`; in both or in neither the release
  is refused, nothing changed), its `var/` at `/data` (rollcall's
  `deploy/compose.live.yaml`).
- `rollcall_live_data_move.py move | check | back --live` moves that data
  out of the code folder, checks it, or takes it back. It holds the
  release's two locks, can be started again after a stop at any step, and
  has a `--rehearsal` mode that reaches nothing live.
- One deploy at a time on the machine: `deploy_prod` holds
  `~/.local/state/rollcall-cd/deploy.lock` for the whole release and exits 75
  while another holds it, so the loop's own deploy after a merge and this one
  never overlap. It also waits out standee's own lock ("another standee
  command holds the lock", from the pre-up backup or `standee up`), 30 s at a
  time for up to 20 min, then exits 75, nothing changed.
- Order guard: before any change, `deploy_prod` refuses (exit 76) a commit
  the live one is not an ancestor of (`git merge-base --is-ancestor`), unless
  `kind="undo"` (`--kind undo`), and the commit already live (exit 77, which
  the hook counts as done). The live commit is the container's
  `org.opencontainers.image.revision` label, else `standee.commit`.
- Which code runs: `standee up` gets `GIT_SHA=<sha>`; rollcall's
  `deploy/Dockerfile` puts it in the image as `ROLLCALL_COMMIT` (`/api/health`'s
  `commit`) and the revision label. After `up`, `standee.commit` must be
  `sha[:12]`, the revision label and `/api/health`'s commit the sha when they
  say one; a mismatch is undone like any failed release. An image from before
  that change says none, which is logged and passes (an undo to an old sha).
- Release tags: a healthy release (not the self-undo after a failed one) is
  tagged `prod/<UTC yyyymmdd-hhmm>` (`-2`, `-3` in the same minute) on
  shine2lay/rollcall from the deploy checkout, an annotated tag saying its
  kind (forward or undo), the commit live before, the reason and its backups.
  A failed tag push leaves the release live and tells RollCall. Shas, not
  tags, stay the deployer's keys. `wt deploy` makes no tags of its own for
  RollCall (`tag_prefix: ""`).
- Messages: `wt deploy` sends its own notices. deploy_prod's own go through
  `configs/epd/bin/rollcall_cd_notify.py`. `role` is a note in a
  role's home chat through pi-web-ui's `script_notice` route (its
  docs/script-notice.md); `owner` is the owner's Telegram through
  agent-tools' `sendTelegram`. What does not go waits in
  `~/.local/state/rollcall-cd/outbox.jsonl`; role lines are sent again
  before the next one.

## Releasing a leftover task

`epd_leftovers` (systems) lists the claims, worktrees, branches and dev
environments the build machinery left behind, and whose fix each one is. When a
task is no longer needed (its source closed, its bet stopped), `epd_release`
lets it go without losing anything:

1. `task_save` writes what only this box has of the task to a private archive
   and checks the copy: commits on neither `origin/<base>` nor `origin/<slug>`
   (`branch.bundle`), uncommitted changes to tracked files (`changes.patch`),
   untracked files that are not gitignored (`untracked.tar.gz`), and
   `manifest.json` (branch, tip, base, commits, file names, the claim, restore
   commands). Gitignored files are counted, not kept. With nothing unsaved it
   writes nothing; a copy it cannot check fails the run and removes nothing.
2. `task_cleanup` then removes the worktree and the local branch and moves the
   claim to `claims/released/`. It runs only after a good save, and with
   `force` only when something was saved.

Inputs: `repo_url` (from the claim) and `task_name` (the claim's slug). Nothing
is pushed or deleted on the remote. `task_save` does not fetch: a commit counts
as pushed when the clone's `origin/<base>` or `origin/<slug>` has it, as of the
clone's last fetch.

The archive is `<workspaces>/archive/<repo>/<slug>.<UTC timestamp>/` (on the
server `/app/workspaces/archive/`), mode 700, owned by the server's user, and
gitignored with the rest of `workspaces/`. To restore it, in any clone of the
repo that has `origin/<base>`:

```sh
git fetch <archive>/branch.bundle refs/heads/<slug>:refs/heads/<slug>
git checkout <worktree_head from manifest.json> && git apply <archive>/changes.patch
tar -xzf <archive>/untracked.tar.gz -C <the worktree>
```

## The ownership table

Paths are under `configs/`. *agent (script)* is an agent that runs a script
instead of a model; *script* is a helper in a `bin/` folder (`epd/bin/`,
`validation/bin/`).

### product (121)

| Config | Kind |
|---|---|
| `workflows/scan_market.yaml` | workflow |
| `agents/scan_check.yaml` | agent |
| `agents/scan_check_strict.yaml` | agent |
| `agents/scan_setup.yaml` | agent (script) |
| `agents/scan_pick_industries.yaml` | agent |
| `agents/scan_lens_demand.yaml` | agent |
| `agents/scan_lens_market.yaml` | agent |
| `agents/scan_lens_timing.yaml` | agent |
| `agents/scan_sources.yaml` | agent (script) |
| `agents/scan_synthesize.yaml` | agent |
| `agents/scan_trace.yaml` | agent (script) |
| `workflows/scan_serving.yaml` | workflow |
| `agents/scan_serving_prepare.yaml` | agent (script) |
| `agents/scan_serving_pain.yaml` | agent |
| `agents/scan_serving_screen.yaml` | agent |
| `agents/scan_serving_evidence.yaml` | agent (script) |
| `agents/scan_serving_audit.yaml` | agent |
| `agents/scan_serving_verify.yaml` | agent (script) |
| `agents/scan_serving_grade.yaml` | agent |
| `agents/scan_serving_assets/check_serving.py` | script |
| `agents/scan_serving_assets/cite.py` | script |
| `agents/scan_serving_assets/fixtures.json` | fixture |
| `workflows/signal_harvest.yaml` | workflow |
| `agents/signal_competitors.yaml` | agent |
| `agents/signal_jobs.yaml` | agent |
| `agents/signal_pain.yaml` | agent |
| `agents/signal_search.yaml` | agent |
| `agents/signal_synthesize.yaml` | agent |
| `workflows/signal_grade.yaml` | workflow |
| `agents/signal_grade_setup.yaml` | agent (script) |
| `agents/signal_grade_review.yaml` | agent |
| `agents/signal_grade_finalize.yaml` | agent (script) |
| `agents/signal_grade_assets/check_signal.py` | script |
| `agents/signal_grade_assets/rubric.md` | contract |
| `workflows/opportunity_brief.yaml` | workflow |
| `agents/brief_check.yaml` | agent (script) |
| `agents/brief_competition.yaml` | agent |
| `agents/brief_feasibility.yaml` | agent |
| `agents/brief_gtm.yaml` | agent |
| `agents/brief_setup.yaml` | agent (script) |
| `agents/brief_synthesize.yaml` | agent |
| `agents/brief_viability.yaml` | agent |
| `workflows/opportunity_brief_consumer.yaml` | workflow |
| `agents/brief_competition_consumer.yaml` | agent |
| `agents/brief_feasibility_consumer.yaml` | agent |
| `agents/brief_gtm_consumer.yaml` | agent |
| `agents/brief_synthesize_consumer.yaml` | agent |
| `agents/brief_viability_consumer.yaml` | agent |
| `workflows/desk_check.yaml` | workflow |
| `agents/desk_assumption.yaml` | agent |
| `agents/desk_final.yaml` | agent (script) |
| `agents/desk_setup.yaml` | agent (script) |
| `agents/desk_synthesize.yaml` | agent |
| `workflows/shape_mvp.yaml` | workflow |
| `agents/shape_mvp_setup.yaml` | agent (script) |
| `agents/shape_mvp_draft.yaml` | agent |
| `agents/shape_mvp_critique.yaml` | agent |
| `agents/shape_mvp_revise.yaml` | agent |
| `agents/shape_mvp_check.yaml` | agent (script) |
| `agents/shape_mvp_grade.yaml` | agent |
| `agents/shape_mvp_finalize.yaml` | agent (script) |
| `agents/shape_mvp_assets/check_shape.py` | script |
| `agents/shape_mvp_assets/contract.md` | contract |
| `workflows/pmf_evidence.yaml` | workflow |
| `agents/pmf_evidence_setup.yaml` | agent (script) |
| `agents/pmf_evidence_interpret.yaml` | agent |
| `agents/pmf_evidence_check.yaml` | agent (script) |
| `agents/pmf_evidence_finalize.yaml` | agent (script) |
| `agents/pmf_evidence_assets/pmf_kit.py` | script |
| `agents/pmf_evidence_assets/data_dictionary.md` | contract |
| `agents/pmf_evidence_assets/interpretation_contract.md` | contract |
| `agents/pmf_evidence_assets/survey_template.md` | template |
| `agents/pmf_evidence_assets/templates/params.json` | template |
| `agents/pmf_evidence_assets/templates/users.csv` | template |
| `agents/pmf_evidence_assets/templates/activity.csv` | template |
| `agents/pmf_evidence_assets/templates/survey.csv` | template |
| `agents/pmf_evidence_assets/templates/payments.csv` | template |
| `workflows/feature_screen.yaml` | workflow |
| `agents/feature_screen_setup.yaml` | agent (script) |
| `agents/feature_screen_generate.yaml` | agent |
| `agents/feature_screen_lens.yaml` | agent |
| `agents/feature_screen_rank.yaml` | agent (script) |
| `agents/feature_screen_design.yaml` | agent |
| `agents/feature_screen_check.yaml` | agent (script) |
| `agents/feature_screen_assets/check_features.py` | script |
| `agents/feature_screen_assets/cite.py` | script |
| `agents/feature_screen_assets/method.md` | contract |
| `workflows/confidence_check.yaml` | workflow |
| `agents/confidence_setup.yaml` | agent (script) |
| `agents/confidence_rater.yaml` | agent |
| `agents/confidence_final.yaml` | agent (script) |
| `agents/confidence_check_assets/check_confidence.py` | script |
| `agents/confidence_check_assets/method.md` | contract |
| `validation/workflows/validation_engine.yaml` | workflow |
| `validation/agents/ve_campaign.yaml` | agent |
| `validation/agents/ve_collect.yaml` | agent (script) |
| `validation/agents/ve_decide.yaml` | agent (script) |
| `validation/agents/ve_deploy.yaml` | agent (script) |
| `validation/agents/ve_interview.yaml` | agent |
| `validation/agents/ve_page.yaml` | agent |
| `validation/agents/ve_setup.yaml` | agent (script) |
| `validation/agents/ve_simulate.yaml` | agent (script) |
| `validation/bin/ve.py` | script |
| `validation/bin/ve_common.py` | script |
| `validation/bin/ve_live.py` | script |
| `validation/bin/ve_score.py` | script |
| `validation/bin/ve_site.py` | script |
| `validation/bin/ve_traffic.py` | script |
| `workflows/product_visibility_smoke.yaml` | workflow (non-model) |
| `agents/product_visibility_probe.yaml` | agent (script) |
| `product/bin/server_run.py` | script |
| `product/bin/weekly_scan.py` | script |
| `product/bin/visibility_evidence.py` | script |
| `product/bin/visibility_assets/probe.py` | script |
| `product/bin/visibility_assets/fixture.txt` | fixture |
| `product/bin/tests/test_server_run.py` | helper tests |
| `epd/bin/capabilities.py` | script |
| `epd/bin/fastapi_router_bindings.py` | static local-router binding resolver used by `capabilities.py` |
| `epd/bin/kb_check.py` | script |
| `epd/bin/kb_refresh.py` | report-only reference classification CLI; `--write` never writes. Product, unused, may be removed |
| `epd/bin/kb_reference_history.py` | read-only Git rename evidence used by `kb_refresh.py`. Product, unused, may be removed |

Product execution: [shared runs and local candidates](product-runs.md). Deployed live names
still load from master. Product trials instead register a transitive, uniquely namespaced
candidate with the supported Studio API; names absent from the deployed config tree survive
worker import without overwriting live definitions. Stage assets in a dedicated shared
workspace. Past direct-CLI execution history stays local-only; do not inject old events.

### marketing (21)

| Config | Kind |
|---|---|
| `workflows/blog_writer.yaml` | workflow |
| `agents/blog_drafter.yaml` | agent |
| `agents/editor.yaml` | agent |
| `agents/topic_researcher.yaml` | agent |
| `workflows/positioning_grade.yaml` | workflow |
| `agents/positioning_grade_check.yaml` | agent (script) |
| `agents/positioning_reviewer.yaml` | agent |
| `agents/positioning_grade_report.yaml` | agent (script) |
| `agents/positioning_grade_assets/check_positioning.py` | script |
| `agents/positioning_grade_assets/rubric.md` | contract |
| `agents/positioning_grade_assets/FORMAT.md` | contract |
| `workflows/positioning.yaml` | workflow |
| `agents/positioning_setup.yaml` | agent (script) |
| `agents/positioning_alternatives.yaml` | agent |
| `agents/positioning_value.yaml` | agent |
| `agents/positioning_segment.yaml` | agent |
| `agents/positioning_hierarchy.yaml` | agent |
| `agents/positioning_check.yaml` | agent (script) |
| `agents/positioning_reviser.yaml` | agent |
| `agents/positioning_assets/positioning_tools.py` | script |
| `marketing/bin/gather_evidence.py` | script |

### design (55)

| Config | Kind |
|---|---|
| `epd/workflows/epd_report.yaml` | workflow |
| `design/workflows/capture_page.yaml` | workflow (library tool candidate; three scripts; full-page evidence, reject-only consent, positioned text, exact slices, independent verification) |
| `design/workflows/capture_page_example.yaml` | workflow (nested-stage reuse example; no models) |
| `design/agents/capture_page_preflight.yaml` | agent (script; input and existing-browser capability proof) |
| `design/agents/capture_page_capture.yaml` | agent (script; isolated full-page acquisition, first screen, cookie action, text and slices) |
| `design/agents/capture_page_verify.yaml` | agent (script; saved PNG/text binding, exact tiling, consent and completeness) |
| `design/workflows/design_review.yaml` | workflow |
| `design/workflows/design_review_grade.yaml` | workflow |
| `design/workflows/design_homepage_v1.yaml` | workflow (real direction/final owner gates) |
| `design/workflows/design_homepage_pilot_v1.yaml` | workflow (fictional-only provisional selection) |
| `design/agents/design_homepage_stage_v1.yaml` | agent (script; Penpot source, budget, evidence, handoff) |
| `design/workflows/design_logo_v1.yaml` | workflow (real original vector identity; direction/final owner gates) |
| `design/workflows/design_logo_fixture_v1.yaml` | workflow (model-free fictional gate/source/resume contract proof) |
| `design/workflows/design_logo_replay_v1.yaml` | workflow (test only: size check and cold read of an earlier run's saved symbols; no gates, approves nothing) |
| `design/agents/design_logo_stage_v1.yaml` | agent (script; schema, native source, receipts, budget, handoff) |
| `design/agents/design_logo_explore_v1.yaml` | agent (new original monochrome vectors) |
| `design/agents/design_logo_palette_v1.yaml` | agent (new shortlist and role palettes) |
| `design/agents/design_logo_critic_v1.yaml` | agent (new logo rubric/contract board; taste advisory) |
| `design/agents/design_logo_refine_v1.yaml` | agent (new bounded selected-direction refinement) |
| `design/agents/design_logo_coldread_v1.yaml` | agent (caption-free first readings of symbols at 32 and 128 px; images only) |
| `design/agents/design_logo_names_v1.yaml` | agent (same-name check: 32-px header lockups against research marks of same-name products) |
| `design/workflows/design_homepage_v2.yaml` | workflow (designed in HTML/CSS, converted to editable Penpot; direction/final owner gates) |
| `design/workflows/design_homepage_v2_fixture.yaml` | workflow (model-free gate/resume/convert proof) |
| `design/workflows/design_homepage_v2_pilot.yaml` | workflow (fictional-only trial of v2; worker's provisional direction, never owner approval or taste) |
| `design/workflows/design_homepage_v2_bench.yaml` | workflow (benchmark twin of v2 for the blind scoreboard; art director's recommended concept, no owner gates, never owner approval or taste) |
| `design/workflows/design_craft_bench.yaml` | workflow (live craft critic on one craft-v1 test page; graded on the host) |
| `design/agents/design_craft_bench_stage.yaml` | agent (script; prepare a test page and the critic's inputs, collect the verdict) |
| `design/workflows/design_pairwise_judge.yaml` | workflow (advisory AI judge for the blind scoreboard: rate one homepage or pick the stronger of two under neutral letters) |
| `design/agents/design_pairwise_judge.yaml` | agent (rates pages 1-5 and picks the stronger of a pair; advice only, agreement with the owner measured) |
| `design/agents/design_pairwise_judge_check.yaml` | agent (script; checks the judge's verdict) |
| `design/agents/design_homepage_stage_v2.yaml` | agent (script; contracts, taste file, copy checks, references, measure, runtime checks, HTML->Penpot convert, verify, handoff) |
| `design/agents/design_homepage_copywriter_v2.yaml` | agent (copy deck before concepts; revises from the content review) |
| `design/agents/design_homepage_content_critic_v2.yaml` | agent (content review of the deck and the built page; quoted findings) |
| `design/agents/design_homepage_art_director_v2.yaml` | agent (three bold, distinct concepts) |
| `design/agents/design_homepage_designer_v2.yaml` | agent (full page in HTML/CSS) |
| `design/agents/design_homepage_craft_critic_v2.yaml` | agent (craft checklist; taste advisory) |
| `design/agents/design_homepage_reviser_v2.yaml` | agent (bounded revision from the fix list) |
| `design/workflows/design_app_screen_v1.yaml` | workflow (app screens: all eight stages real — intake, existing, ground, directions, build, checks/review, show, handoff — plus direction/final owner gates with deterministic prediction and taste encoding) |
| `design/workflows/design_app_screen_v1_bench.yaml` | workflow (outside harness/bench twin of design_app_screen_v1: runs all eight stages and two gates in real mode with model-boundary replay at $0) |
| `design/workflows/design_app_screen_v1_intake.yaml` | workflow (trial: the intake stage's nodes alone, equal to the whole workflow's) |
| `design/workflows/design_app_screen_v1_existing.yaml` | workflow (trial: the existing stage's nodes alone, equal to the whole workflow's) |
| `design/workflows/design_app_screen_v1_ground.yaml` | workflow (trial: the ground stage's nodes alone, equal to the whole workflow's) |
| `design/workflows/design_app_screen_v1_directions.yaml` | workflow (trial: the directions stage's nodes alone, equal to the whole workflow's) |
| `design/agents/design_app_screen_stage_v1.yaml` | agent (script; runs one step and validates its output against its contract) |
| `design/agents/design_app_screen_replay.yaml` | agent (script; replays recorded/synthesized model drafts at the model boundary for design_app_screen_v1_bench) |
| `design/agents/design_app_screen_intake_v1.yaml` | agent (one fenced read: the request's sources into sourced requirements and questions; JSON only) |
| `design/agents/design_app_screen_existing_v1.yaml` | agent (one fenced read of the existing app's contact sheet into evidenced journeys and problems; JSON only) |
| `design/agents/design_app_screen_ground_v1.yaml` | agent (one fenced read: every capability, requirement and seen screen into the screens x states x actions inventory; JSON only) |
| `design/agents/design_app_screen_directions_v1.yaml` | agent (one fenced read: entry screen inventory and requirements into 2-3 distinct clickable direction drafts; JSON only) |
| `design/workflows/design_foundation_v1.yaml` | workflow (product foundations: brief-led 6-stage pipeline — brief, directions, proof, build, checks, handoff — plus direction/final owner gates, closed DTCG tokens.json schema, DESIGN.md section contract, sample-screen fallback and held teardown pairs) |
| `design/workflows/design_foundation_v1_bench.yaml` | workflow ($0.00 bench twin of design_foundation_v1: exercises every foundation contract, gate and cleanup pair without live model or stack cost) |
| `design/workflows/design_foundation_v1_directions.yaml` | workflow (stage 2 of design_foundation_v1 alone: reads 01-brief/brief.json, calls design_foundation_directions_v1, validates with directions_check, and persists 02-directions/directions.json plus per-direction tokens.json and DESIGN.md) |
| `design/workflows/design_foundation_v1_build.yaml` | workflow (stage 5 of design_foundation_v1 alone: compiles chosen direction tokens.json via color.py, calls design_foundation_build_v1 for DESIGN.md prose, validates with build_check, and persists 04-build/{tokens.json,DESIGN.md,build.json}) |
| `design/agents/design_foundation_stage_v1.yaml` | agent (script; runs one foundation step and validates its output against its closed contract) |
| `design/agents/design_foundation_directions_v1.yaml` | agent (one fenced read: approved brief into 2-3 genuinely distinct direction contracts; JSON only, no colour mathematics) |
| `design/agents/design_foundation_build_v1.yaml` | agent (one fenced read: approved brief plus chosen direction into DESIGN.md prose draft; JSON only, no numbers or colour literals) |
| `design/agents/design_foundation_replay.yaml` | agent (script; $0.00 model-boundary and bench lifecycle replay for design_foundation_v1_bench and skeleton stubs) |
| `epd/agents/epd_personas.yaml` | agent |
| `epd/agents/epd_walk.yaml` | agent |
| `design/agents/design_capture.yaml` | agent (script) |
| `design/agents/design_critic.yaml` | agent |
| `design/agents/design_verify.yaml` | agent (script; facts check of critic claims) |
| `design/agents/design_merge.yaml` | agent |
| `design/agents/design_grade.yaml` | agent |
| `design/agents/design_score.yaml` | agent (script) |

### architecture (39)

| Config | Kind |
|---|---|
| `architecture/workflows/arch_land_check.yaml` | workflow |
| `architecture/workflows/arch_land_check_grade.yaml` | workflow |
| `architecture/agents/arch_land_facts.yaml` | agent (script) |
| `architecture/agents/arch_land_review.yaml` | agent |
| `architecture/agents/arch_land_challenge.yaml` | agent |
| `architecture/agents/arch_land_assemble.yaml` | agent (script) |
| `architecture/agents/arch_land_grade_compare.yaml` | agent (script) |
| `architecture/agents/arch_land_grade_judge.yaml` | agent |
| `architecture/agents/arch_land_grade_score.yaml` | agent (script) |
| `architecture/bin/land_check_intake.py` | script |
| `architecture/bin/land_check_rubric.md` | land-check method |
| `architecture/workflows/first_app_check.yaml` | workflow |
| `architecture/agents/first_app_check.yaml` | agent (script) |
| `architecture/bin/first_app_check.py` | script |
| `architecture/fixtures/first_app/` | checker controls (synthetic page) |
| `architecture/fixtures/first_app_reworded/` | checker controls (the synthetic page reworded, with its profile) |
| `architecture/bin/first_app_p3.py` | script (first_app_check's Project 3 journey: QA #32's rows in Chromium and phone WebKit, safely run) |
| `architecture/bin/first_app_p3_rows.py` | library (Project 3's rows, texts and judges, from QA #32 on Product FINAL v3.1) |
| `architecture/bin/first_app_p3_admission.py` | library (W1 admission: refuses a browser service an earlier receipt said needs recreation) |
| `architecture/bin/first_app_p3_w1.py` | library and script (WebKit W1 from two plain container readings, DECISION-11: the pre-check before the first WebKit call, and finalize, which writes the W1 record) |
| `architecture/bin/first_app_p3_w1_input.py` | transport (run-owned create-once W1 staging; existing validator unchanged; [input and retention contract](p3-w1-input.md)) |
| `architecture/bin/first_app_p3_w2_input.py` | transport (run-owned create-once staging of Ops' W2 recreation records for controls_p3's w2_recreation input; W1 admission checks them; same [contract](p3-w1-input.md)) |
| `architecture/bin/first_app_p3_host.py` | library (host rows: #126 writes the request, P5 judges the receipt; never counted) |
| `architecture/bin/ops_host_client.py` | library (stdlib-only, build-bound Ops request/receipt client; pure host verdicts) |
| `architecture/fixtures/p3_app/` | checker controls (synthetic Project-3-style page, with its plants) |
| `architecture/stages/context_profile/STANDARD.md` | stage standard (context profile v2: bars and contract; no case content) |
| `architecture/stages/context_profile/contract.v2.schema.json` | contract (JSON Schema) |
| `architecture/bin/context_profile_check.py` | script (contract checker) |
| `architecture/bin/context_profile_score.py` | script (scorer against a case key) |
| `architecture/agents/context_profile_candidate.yaml` | agent (single_call; dormant base, per-call values left empty; nothing runs it) |
| `architecture/stages/context_profile_candidate.yaml` | stage (one agent node; dormant, in no workflow) |
| `architecture/bin/context_t1_preflight.py` | candidate (on master once landed; not accepted; pure synthetic D0 metadata checks only; gives no dispatch, registration or later-stage authority) |
| `architecture/stages/context_profile/t1/preflight.v1.schema.json` | candidate contract (closed synthetic plan/expected/result metadata; not adapter pricing) |
| `architecture/stages/context_profile/t1/PREFLIGHT.md` | candidate scope, frozen H-D0-META-1 and synthetic known-answer table (not D0/Stage1 acceptance) |
| `../tests/test_architecture/test_context_t1_preflight.py` | focused synthetic candidate tests (repository-root tests/; no workflow/provider/real evidence) |
| `architecture/bin/context_t1_project.py` | script (T1 D1, pinned exact-byte input projection; synthetic-tested, no judging admission) |
| `architecture/bin/context_t1_validate.py` | script (T1 D2, strict raw-answer format validation, no repair or semantic judgment) |
| `architecture/stages/context_profile/t1/projection.v1.schema.json` | contract (D1 projection metadata; source pins, byte lengths and ordered id/path inventory) |
| `architecture/stages/context_profile/t1/validation.v1.schema.json` | contract (D2 slot validation record; PASS-only decision IDs, terminal refusal codes) |
| `architecture/fixtures/context_profile/known/` | known-case table (README.md) and 14 briefs with v2 answer keys |
| `architecture/fixtures/context_profile/planted/` | planted bad profiles (expected failures) |
| `architecture/bin/context_t1_compare.py` | T1 D3 private frozen-key equality script (synthetic-tested; no judge admission) |
| `architecture/bin/context_t1_aggregate.py` | T1 D4 six-slot fixed-denominator aggregator and future attempt/ledger contract (no dispatch) |
| `architecture/stages/context_profile/t1/comparison.v1.schema.json` | T1 D3 per-case comparison contract |
| `architecture/stages/context_profile/t1/attempt.v1.schema.json` | T1 future judge's write-once attempt-record contract |
| `architecture/stages/context_profile/t1/lead_review.v1.schema.json` | T1 independent source/rationale review receipt |
| `architecture/stages/context_profile/t1/aggregate.v1.schema.json` | T1 coverage/run/class/family/repeatability/cost/status tables |
| `epd/workflows/epd_pattern_audit.yaml` | workflow |
| `epd/workflows/epd_plan.yaml` | workflow |
| `epd/workflows/epd_plan_grade.yaml` | workflow |
| `epd/workflows/epd_review_replay.yaml` | workflow |
| `epd/workflows/epd_structure_grade.yaml` | workflow |
| `epd/workflows/epd_tasks.yaml` | workflow |
| `workflows/code_review.yaml` | workflow |
| `agents/code_analyst.yaml` | agent |
| `agents/code_improver.yaml` | agent |
| `epd/agents/epd_lens_code.yaml` | agent |
| `epd/agents/epd_pattern_audit.yaml` | agent |
| `epd/agents/epd_plan_architect.yaml` | agent |
| `epd/agents/epd_plan_changes.yaml` | agent (script) |
| `epd/agents/epd_plan_check.yaml` | agent |
| `epd/agents/epd_plan_docs.yaml` | agent (script) |
| `epd/agents/epd_plan_grade.yaml` | agent |
| `epd/agents/epd_plan_lead.yaml` | agent |
| `epd/agents/epd_structure_grade.yaml` | agent |
| `epd/agents/epd_tasks.yaml` | agent |
| `epd/agents/task_review.yaml` | agent |
| `epd/agents/task_review_next.yaml` | agent |
| `epd/rules/build.md` | build rules |
| `epd/rules/new_project.md` | build rules |

**Project 3 host client.** `configs/architecture/bin/ops_host_client.py` writes
`ops-host-request/1` atomically and validates `ops-host-receipt/1` without running
host actions. `HostClient.initialize()` drains the writer's pending requests,
then reads `SEQ-<writer>.json`; `execute()` uses receipt counters thereafter.
Callers serialize each `(window_id, writer)` and include lane-held time in
`expires_at`, bounded by `window_expires_at`. `verdict()` is QA's pure verdict
rule; `judge_receipt()` reads the bound receipt and evidence files and applies it,
with QA's TD-1 timing checks (exact Decimal numbers from their JSON text, instants in
whole microseconds, a 1 ms tolerance, a one-sided `seconds_to_exit` bounded by its
stop leg, and measure and instants on the same side of each limit);
`compare_engine(before, after, expected)` checks the full image pin
and unchanged running container lifecycle. QA's `api_check` may pin the module's
SHA-256 and use `writer="api-check"` for `API-D-1`/`API-D-5`. This module does not
change Project 2's `first_app_shared.host_row`. Tests:
`tests/test_architecture/test_ops_host_client.py`.

### frontend (2)

| Config | Kind |
|---|---|
| `agents/frontend_dev.yaml` | agent |
| `epd/agents/epd_plan_frontend.yaml` | agent |

### backend (14)

| Config | Kind |
|---|---|
| `epd/workflows/epd_build_grade.yaml` | workflow |
| `epd/workflows/epd_build_new.yaml` | workflow |
| `epd/workflows/epd_build_replay.yaml` | workflow |
| `epd/workflows/epd_task.yaml` | workflow |
| `agents/backend_dev.yaml` | agent |
| `agents/coder.yaml` | agent |
| `epd/agents/epd_build_grade.yaml` | agent |
| `epd/agents/epd_plan_backend.yaml` | agent |
| `epd/agents/task_final.yaml` | agent (script) |
| `epd/agents/task_gate.yaml` | agent (script) |
| `epd/agents/task_implement.yaml` | agent |
| `epd/agents/task_implement_next.yaml` | agent |
| `epd/agents/task_minors.yaml` | agent (script) |
| `epd/agents/task_plan.yaml` | agent |

### qa (17)

| Config | Kind |
|---|---|
| `epd/agents/epd_lens_break.yaml` | agent |
| `epd/agents/epd_lens_reach.yaml` | agent |
| `epd/agents/epd_plan_qa.yaml` | agent |
| `epd/agents/epd_qa_finish.yaml` | agent (script) |
| `epd/agents/epd_qa_prepare.yaml` | agent (script) |
| `epd/agents/epd_qa_score.yaml` | agent (script) |
| `epd/agents/qa_flaky_keep.yaml` | agent (script) |
| `epd/agents/qa_flaky_prepare.yaml` | agent (script) |
| `epd/agents/qa_flaky_tally.yaml` | agent (script) |
| `epd/agents/task_seed_slot.yaml` | agent (script) |
| `epd/agents/task_test.yaml` | agent (script) |
| `epd/agents/task_verify.yaml` | agent |
| `epd/bin/qa_flaky_tally.py` | script |
| `epd/bin/qa_grade_score.py` | script |
| `epd/workflows/epd_qa_case.yaml` | workflow |
| `epd/workflows/epd_qa_grade.yaml` | workflow |
| `epd/workflows/qa_flaky_report.yaml` | workflow |

### systems (47)

| Config | Kind |
|---|---|
| `epd/workflows/code_land.yaml` | workflow (portable git land stage: check-runs gate, clean conflict auto-resolve, gate-backed pause, wiped-`work_dir` resume) |
| `epd/workflows/epd_deploy.yaml` | workflow |
| `epd/workflows/epd_leftovers.yaml` | workflow |
| `epd/workflows/epd_probe.yaml` | workflow |
| `epd/workflows/epd_release.yaml` | workflow |
| `epd/workflows/epd_ship.yaml` | workflow |
| `workflows/ci_nested.yaml` | workflow |
| `workflows/ci_parallel.yaml` | workflow |
| `workflows/ci_slow.yaml` | workflow |
| `workflows/gate_smoke.yaml` | workflow |
| `workflows/smoke_test.yaml` | workflow |
| `agents/ci_step.yaml` | agent (script) |
| `agents/gate_smoke_ask.yaml` | agent (script) |
| `agents/gate_smoke_use.yaml` | agent (script) |
| `agents/smoke_echo.yaml` | agent (script) |
| `epd/agents/code_checkout.yaml` | agent (script; container-local shallow single-branch clone at `<root>/repo`) |
| `epd/agents/code_land_attempt.yaml` | agent (script; `code_land` attempt step: PR/merge, auto-resolve, check-runs polling) |
| `epd/agents/code_land_pause.yaml` | agent (script; `code_land` gate pause node echoing durable repo/PR/branch state across box restarts) |
| `epd/agents/code_save.yaml` | agent (script; secret-guarded commit and branch push with on-demand GitHub App auth) |
| `epd/agents/epd_deploy.yaml` | agent (script) |
| `epd/agents/epd_leftovers.yaml` | agent (script) |
| `epd/agents/epd_ship.yaml` | agent (script) |
| `epd/agents/stack_down.yaml` | agent (script) |
| `epd/agents/stack_seed.yaml` | agent (script) |
| `epd/agents/stack_up_ref.yaml` | agent (script) |
| `epd/agents/task_branch_check.yaml` | agent (script) |
| `epd/agents/task_claim.yaml` | agent (script) |
| `epd/agents/task_cleanup.yaml` | agent (script) |
| `epd/agents/task_deploy.yaml` | agent (script) |
| `epd/agents/task_save.yaml` | agent (script) |
| `epd/agents/task_stack_detect.yaml` | agent (script) |
| `epd/agents/task_stack_down.yaml` | agent (script) |
| `epd/agents/task_stack_up.yaml` | agent (script) |
| `epd/agents/task_worktree.yaml` | agent (script) |
| `epd/agents/workspace_cleanup.yaml` | agent (script) |
| `epd/agents/workspace_startup.yaml` | agent (script) |
| `epd/bin/code_checkout.py` | script (shallow single-branch checkout at `<root>/repo`, on-demand GitHub App credential helper, `deepen_checkout`) |
| `epd/bin/code_land.py` | script (`code_land` attempt state machine: PR/direct merge, clean auto-resolve, `require_checks`, stateless wiped-`work_dir` recovery) |
| `epd/bin/code_land_github.py` | script (GitHub REST v3 helper and check-run deduplication/classification for `code_land`) |
| `epd/bin/code_land_pause.py` | script (`code_land_pause` durable state carrier across gate waits and box restarts) |
| `epd/bin/code_save.py` | script (container-local commit + push with path, protected-branch, and secret guards) |
| `epd/bin/leftovers.py` | script |
| `epd/bin/rollcall_cd_deploy.py` | script |
| `epd/bin/rollcall_cd_money.py` | script |
| `epd/bin/rollcall_cd_notify.py` | script |
| `epd/bin/stack_ref.py` | script |
| `epd/bin/workspace_lifecycle.py` | script |

### security (3)

| Config | Kind |
|---|---|
| `agents/security_reviewer.yaml` | agent |
| `epd/agents/task_security.yaml` | agent |
| `epd/bin/diff_scan.py` | script |

### data (6)

| Config | Kind |
|---|---|
| `epd/workflows/epd_measure.yaml` | workflow |
| `epd/workflows/epd_scorecard.yaml` | workflow |
| `epd/agents/epd_judge.yaml` | agent |
| `epd/agents/epd_measure.yaml` | agent |
| `epd/agents/epd_plan_numbers.yaml` | agent |
| `epd/agents/epd_report.yaml` | agent |

### RollCall (24)

| Config | Kind |
|---|---|
| `epd/workflows/epd_bet.yaml` | workflow |
| `epd/workflows/epd_lens.yaml` | workflow |
| `epd/workflows/epd_lens_grade.yaml` | workflow |
| `epd/workflows/epd_loop.yaml` | workflow |
| `epd/workflows/epd_pitch.yaml` | workflow |
| `epd/workflows/epd_pitch_grade.yaml` | workflow |
| `epd/workflows/epd_propose.yaml` | workflow |
| `epd/agents/epd_bet.yaml` | agent |
| `epd/agents/epd_bet_approved.yaml` | agent (script) |
| `epd/agents/epd_lens_fit.yaml` | agent |
| `epd/agents/epd_lens_grade.yaml` | agent |
| `epd/agents/epd_pitch_changes.yaml` | agent (script) |
| `epd/agents/epd_pitch_check.yaml` | agent |
| `epd/agents/epd_pitch_fix.yaml` | agent |
| `epd/agents/epd_pitch_grade.yaml` | agent |
| `epd/agents/epd_pitch_inputs.yaml` | agent (script) |
| `epd/agents/epd_pitch_previous.yaml` | agent (script) |
| `epd/agents/epd_pitch_write.yaml` | agent |
| `epd/agents/epd_problems.yaml` | agent |
| `epd/agents/epd_turn.yaml` | agent (script) |
| `epd/bin/epd_adopt.py` | script |
| `epd/bin/epd_loop.py` | script |
| `epd/bin/push_configs.py` | script |
| `epd/README.md` | readme |

### temper (77)

| Config | Kind |
|---|---|
| `workflows/demo_delegate.yaml` | workflow |
| `workflows/demo_dispatch.yaml` | workflow |
| `workflows/demo_dispatch_advanced.yaml` | workflow |
| `workflows/demo_dispatch_multilevel.yaml` | workflow |
| `workflows/demo_dispatch_scripted.yaml` | workflow |
| `workflows/demo_structured.yaml` | workflow |
| `workflows/github_review.yaml` | workflow |
| `workflows/github_work.yaml` | workflow |
| `workflows/linear_reply.yaml` | workflow |
| `workflows/linear_work.yaml` | workflow |
| `workflows/notify_probe.yaml` | workflow |
| `workflows/notion_crm_update.yaml` | workflow |
| `workflows/notion_work.yaml` | workflow |
| `workflows/repo_answer.yaml` | workflow |
| `workflows/roamee_answer.yaml` | workflow |
| `workflows/slack_pick.yaml` | workflow |
| `workflows/sprint.yaml` | workflow |
| `agents/context_scanner.yaml` | agent (script) |
| `agents/demo_coordinator.yaml` | agent |
| `agents/demo_dispatch_advanced_planner.yaml` | agent |
| `agents/demo_dispatch_critic.yaml` | agent |
| `agents/demo_dispatch_orchestrator.yaml` | agent |
| `agents/demo_dispatch_researcher.yaml` | agent |
| `agents/demo_dispatch_scout.yaml` | agent |
| `agents/demo_dispatch_scripted_planner.yaml` | agent (script) |
| `agents/demo_dispatch_summarizer.yaml` | agent |
| `agents/demo_summarizer.yaml` | agent |
| `agents/github_repo.yaml` | agent (script) |
| `agents/github_report.yaml` | agent |
| `agents/github_reviewer.yaml` | agent |
| `agents/github_triage.yaml` | agent |
| `agents/goal_checker.yaml` | agent |
| `agents/linear_reply.yaml` | agent |
| `agents/linear_repo.yaml` | agent (script) |
| `agents/linear_report.yaml` | agent |
| `agents/linear_triage.yaml` | agent |
| `agents/notion_crm_update.yaml` | agent |
| `agents/notion_repo.yaml` | agent (script) |
| `agents/notion_report.yaml` | agent |
| `agents/notion_triage.yaml` | agent |
| `agents/planner.yaml` | agent |
| `agents/repo_answer.yaml` | agent |
| `agents/repo_copies.yaml` | agent (script) |
| `agents/review_gate.yaml` | agent (script) |
| `agents/reviewer.yaml` | agent |
| `agents/roamee_answer.yaml` | agent |
| `agents/slack_pick.yaml` | agent |
| `agents/sprint_planner.yaml` | agent |
| `agents/sprint_recorder.yaml` | agent (script) |
| `agents/sprint_reviewer.yaml` | agent |
| `agents/sprint_worker.yaml` | agent |
| `custody/workflows/private_parent_proof.yaml` | workflow |
| `custody/agents/private_parent_proof.yaml` | agent (script) |
| `custody/bin/private_parent_proof.py` | script |
| `github/github.yaml` | settings |
| `mcp_servers/git.yaml` | MCP server |
| `mcp_servers/linear.yaml` | MCP server |
| `mcp_servers/notion.yaml` | MCP server |
| `mcp_servers/playwright.yaml` | MCP server |
| `mcp_servers/puppeteer.yaml` | MCP server |
| `mcp_servers/searxng.yaml.disabled` | MCP server |
| `notify/notify.yaml` | settings |
| `notion/notion.yaml` | settings |
| `retention/retention.yaml` | settings |
| `slack/access.yaml` | settings |
| `slack/slack.yaml` | settings |
| `stages/code_review.yaml` | stage |
| `telegram/telegram.yaml` | settings |
| `tools/custom_tool_example.yaml` | tool |
| `triggers/github_label.yaml` | trigger |
| `triggers/github_mention.yaml` | trigger |
| `triggers/github_pr_review.yaml` | trigger |
| `triggers/github_reply.yaml` | trigger |
| `triggers/linear_work.yaml` | trigger |
| `triggers/linear_work_comment.yaml` | trigger |
| `triggers/notion_work.yaml` | trigger |
| `triggers/notion_work_comment.yaml` | trigger |
