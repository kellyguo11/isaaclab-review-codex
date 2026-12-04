# PR lifecycle worker

`pr_lifecycle.py` manages the Isaac Lab PR queue independently of the reviewer.
It shares the GitHub App and inference clients. Keep its checkout, environment,
database, and restart cycle separate from the running reviewer.

## Policy

- PRs opened after the persisted launch boundary enter automatically. Earlier
  PRs enter gradually: **two admissions and at most two assignment attempts per
  UTC day** by default. Restarts and deployments preserve both budgets.
- New, unassigned PRs use a **10-second assignment poll**. Assignment runs before
  backlog size scans, classification, or Project updates. It does not wait for
  inference or an available effort slot. Prefer someone within effort capacity;
  if everyone is full, choose the least-loaded eligible chauffeur and report
  `capacity_overflow`. Never assign the author or replace a manual assignee.
  GitHub outages, permission failures, or a roster with no eligible non-author
  can prevent assignment; these remain visible errors or warnings and are retried.
- `lifecycle:enroll` prioritizes a maintainer's backlog selections within that
  daily budget. Otherwise the worker selects confirmed priority, then oldest
  backlog PRs. Set `auto_enroll_backlog` to `false` for selection by label only;
  set `backlog_prs_per_day` to `0` to pause all further backlog intake and
  automatic backlog assignment attempts. Existing enrolled items remain tracked.
- There is **no PR-count cap**. Backlog effort capacity is six points per
  chauffeur by default, including open legacy assignments. Human effort labels
  override size estimates. Recent size-weighted allocation over 14 days breaks
  fairness ties before current workload and round robin.
- At most three backlog assignment attempts occur per tracking pass, including
  backlog recovery retries. New PRs bypass that throttle and the daily backlog
  budget. Closed PRs consume no
  active workload. Authors are excluded and manual assignees are preserved.
- A refused or uncertain assignment does not stop other PRs. Pending intents
  remain durable until GitHub confirms the outcome or they can be cancelled.
  Only App-eligible roster members receive automatic assignments.
- Seven-day deadlines start at opening for new PRs and enrollment for backlog
  PRs. Pushes, handoffs, reopening, and deployment do not reset them. `Opened`
  preserves original age. Release milestones remain entirely human-controlled.
- The model proposes classification, priority, effort, and disposition. It cannot
  select people, confirm priority, close, approve, merge, or execute PR content.
  Confirm priority through exactly one `priority:P0` through `priority:P3` label.
  These labels drive the Project's Priority field; edits to that field are
  reconciled back to the labels. `priority:proposed:*` remains advisory.
  Backend-independent work may receive `backend:agnostic`; uncertain impact uses
  `backend:needs-triage`. Prompt, vocabulary, and model changes invalidate advisory caches.
- Standard Project statuses track Queued, Reviewing, Done, and Closed, including
  reopening and unassignment. Additional human workflow statuses are preserved.

## Hosting

A maintainer's Linux workstation is suitable for a pilot. For ongoing operation,
prefer an always-on Linux service host with stable outbound HTTPS, local persistent
storage, backups, and an independent health monitor. No GPU or inbound listener is
needed. Heavy training jobs, suspend, reboots, and logout must not interrupt the
service. The template limits memory to 512 MiB and lowers scheduling priority.

Run one active instance for this repository and Project. The process lock protects
one database on one host; it is not a distributed leader election. Keep SQLite on
local disk. The small queue uses rollback journaling, avoiding dependence on WAL
concurrency fixes in the host's SQLite build. Before moving hosts, stop the old instance and transfer a consistent
backup. Do not run active instances with separate databases against the same queue.

## Prepare a separate checkout

Check out a reviewed revision in a dedicated directory. Do not switch branches
under the running reviewer. From the lifecycle checkout:

```bash
uv sync --locked
uv run python -m pytest -q
uv run ruff check .
uv run ruff format --check .
install -d -m 700 "$HOME/.config/isaaclab-pr-lifecycle"
install -m 600 lifecycle.environment.example "$HOME/.config/isaaclab-pr-lifecycle/environment"
install -m 600 lifecycle.json "$HOME/.config/isaaclab-pr-lifecycle/lifecycle.json"
```

Edit the private environment's absolute checkout and App-key paths. Reuse the
existing App credential; never copy credentials into the checkout. The launcher
uses this checkout's prepared `.venv/bin/python`, so the service does not depend on
an interactive shell, an activated Conda environment, or `uv` being on systemd's
PATH. Resync deliberately after changing the pinned revision.

The reviewer still uses its original launcher defaults and environment. Lifecycle
launches use `ISAACLAB_LIFECYCLE_ENV_FILE` or the dedicated default environment.
Both routes discard inherited personal GitHub tokens.

For an older prototype configuration, remove `max_active_prs` and rename
`max_assignments_per_poll` to `max_backlog_assignments_per_poll`. Copy the current
policy file deliberately; the worker rejects incomplete or obsolete policies.

## Preview and evaluate

Start without inference or GitHub changes; no inference key is required:

```bash
./launch_review_bot.sh --lifecycle --once --no-llm \
  --config "$HOME/.config/isaaclab-pr-lifecycle/lifecycle.json" \
  --state "$HOME/.local/state/isaaclab-pr-lifecycle/preview.sqlite3" \
  --backlog-limit 5
```

Tracking caches sizes for assigned work and this pass's enrollment/report
candidates; unrelated, unassigned backlog PRs need no detail request. Subsequent
scans reuse sizes by head SHA. Reports contain
`backlog_next_after`; pass it as `--backlog-after NUMBER` for the next report batch.
`--backlog-limit` suppresses automatic backlog intake for that poll. Selected
legacy reports never enroll or mutate those PRs, including with `--apply`.
Preview can write private caches and reports; it never persists enrollments or
assignment budgets. Explicit `--launch-at TIMESTAMP` persists the chosen boundary
even in preview and refuses a different boundary later.

To evaluate model proposals, supply the inference key and omit `--no-llm`. Use
`--only-pr NUMBER` repeatedly to select a representative sample and inspect
classification, priority, effort, disposition, and whether citations support each
claim. Include large PRs, incomplete descriptions, author follow-ups, and hostile
instructions in contributor text. Matching a supplied evidence URL does not
establish that a claim is true. Maintainer evaluation is a release gate.

One-shot inference processes at most three candidate PRs per run. Watch mode has
one advisory job in the background; tracking and assignment continue while the
model is slow. Failed jobs back off for an hour and other candidates proceed.
Full label, Project, and backlog reconciliation runs every 60 seconds, separately
from the 10-second assignment poll. `--poll-interval` and `--reconcile-interval`
configure those cadences. These are polling intervals, not a delivery guarantee:
healthy assignment normally completes within 10–30 seconds, and a slow GitHub
request or long pass can extend it. A webhook endpoint is not required.
The persistent limit is 30 actual model attempts per UTC day, including failed
attempts and fallback calls. Preview shares that budget only when using the same
database. Use an explicit bounded evaluation budget when choosing another database.

## Project access and preflight

Create or select the organization's Project V2 and set its `PVT_...` node ID in
`PR_LIFECYCLE_PROJECT_ID`. The App needs organization Projects read/write permission,
accepted by the `isaac-sim` installation, plus the existing repository Contents
read, Issues write, and Pull requests write permissions. The installation tokens
remain scoped to `isaac-sim/IsaacLab`.

Required fields:

| Field | Type/options |
| --- | --- |
| Opened, Enrolled, Due date | Date |
| Priority, Proposed priority | Single select: P0, P1, P2, P3 |
| Status | Single select: Queued, Reviewing, Done, Closed |

Show Assignees, Labels, and Milestone, with views for queued, overdue, confirmed
priority, and chauffeur. The worker never edits milestones. A database is bound to
its repository and first live Project; changing Project requires an explicit item
migration rather than reusing stale item IDs.

```bash
./launch_review_bot.sh --lifecycle --preflight --no-llm \
  --config "$HOME/.config/isaaclab-pr-lifecycle/lifecycle.json"
```

Preflight checks the real Project schema, App read/write token grants, and
assignment eligibility. It performs no PR or Project mutations. Resolve errors
and review unavailable roster accounts before proceeding. Test Project mutations
on a controlled pilot; preflight cannot prove mutation behavior without writing.
GitHub rulesets own qualifying approvals and CI requirements. Agree on stale
approval dismissal, latest-push approval, and bypass roles before launch.
Repository operations and Project operations mint separate permission-scoped
tokens. After the Project is initially verified and bound to the database, a
Project outage cannot block new-PR ownership. Tracking errors remain unhealthy
until a full reconciliation succeeds, even if fast assignment polls are working.

## Controlled activation

Use the default lifecycle database throughout the pilot and promotion so launch,
enrollment, and fairness history remain intact. Select a few approved PRs:

```bash
./launch_review_bot.sh --lifecycle --once --apply --no-llm \
  --config "$HOME/.config/isaaclab-pr-lifecycle/lifecycle.json" \
  --only-pr 1234 --only-pr 5678
```

Replace the example PR numbers. `--only-pr` limits enrollment, assignment recovery,
labels, comments, and Project writes. All open assignments still count toward
workload. Verify assignment, human overrides, Project fields, seven-day dates,
restarts, closure, reopening, and unassignment. Backlog daily limits apply to
explicit pilot selections too. Removing the scope admits new PRs opened since the
pilot launch boundary; backlog continues at the configured daily pace.

The shipped service template is **preview only, with inference disabled**:

```bash
install -d -m 700 "$HOME/.config/systemd/user"
install -m 600 isaaclab-pr-lifecycle.service "$HOME/.config/systemd/user/isaaclab-pr-lifecycle.service"
systemctl --user daemon-reload
systemctl --user enable --now isaaclab-pr-lifecycle.service
loginctl enable-linger "$USER"
```

For live operation, use a systemd drop-in that clears `ExecStart` and repeats the
template command with `--apply`, initially retaining the pilot's `--only-pr`
scope. Restart only the lifecycle unit. Enable inference separately after model
evaluation by removing `--no-llm` and providing its key. Never enable the superseded
Isaac Lab Actions prototype alongside this worker.

After the one-shot pilot is approved, this is the unscoped live drop-in:

```ini
[Service]
ExecStart=
ExecStart=/usr/bin/env bash ${ISAACLAB_LIFECYCLE_DIR}/launch_review_bot.sh --lifecycle --watch --apply --no-llm --poll-interval 10 --reconcile-interval 60 --config %h/.config/isaaclab-pr-lifecycle/lifecycle.json
```

Install it with `systemctl --user edit isaaclab-pr-lifecycle.service`, then run
`systemctl --user daemon-reload` and restart that unit. Keep `--only-pr` in the
drop-in while still piloting; remove it for general new-PR coverage.

On the first live run, the worker persists the launch boundary before polling.
Every subsequently opened PR, including drafts, is eligible for prompt ownership.
Each fast poll retries unassigned new PRs and uncertain assignment intents. The
tracking pass enrolls PRs in the Project, applies classification/queue labels,
sets dates, and advances the bounded backlog batch. If inference is enabled,
the advisory brief follows asynchronously. Restarting reuses the same boundary,
budgets, enrollment dates, and allocation history.

The process assigns a chauffeur, not two reviewers. The chauffeur obtains the
qualifying approvals and follows up on tests and author changes. GitHub rulesets
enforce approvals and CI. The worker never merges, approves, closes for age, or
selects a release milestone.

## Monitor, back up, and recover

The private default report is
`~/.local/state/isaaclab-pr-lifecycle/report.json`. It records last successful
reconciliation, errors, warnings, budgets, assignment attempts, poll duration, and
the in-flight advisory PR. Check it without credentials or network access:

```bash
.venv/bin/python pr_lifecycle.py --healthcheck
journalctl --user -u isaaclab-pr-lifecycle.service -f
```

Health exits nonzero for a missing, failed, or stale reconciliation; the default
age limit is five minutes. Connect it to the host's monitor, including an external
host-down check. A functioning process alone is insufficient. Review queued and
overdue work regularly; reminders, author follow-up, approval collection, and
explicit dispositions remain the chauffeur's responsibility.

Back up daily and before upgrades, then retain a copy off-host:

```bash
.venv/bin/python pr_lifecycle.py \
  --backup-state "$HOME/.local/state/isaaclab-pr-lifecycle/backups/queue-$(date -u +%Y%m%dT%H%M%SZ).sqlite3"
```

This uses SQLite's online backup API and verifies integrity, including older WAL
databases. It works while the
worker is active and refuses to overwrite an existing backup. Copying just the
live `.sqlite3` file can capture an inconsistent database or omit older WAL transactions.

To restore, stop the lifecycle unit, create a new database from a verified backup
using `--state BACKUP --backup-state RESTORED`, point the stopped service at
`--state RESTORED`, and restart. Keep the failed state as a recovery copy. Never
start both databases against the queue. The tests restore admission budgets,
enrollment times, and pending assignment history while recovering a lost response.
Rollback code and state together only when schema compatibility requires it;
ordinarily keep current state to preserve deadlines and avoid duplicate allocation.
