# PR lifecycle worker

`pr_lifecycle.py` manages the Isaac Lab PR queue independently of the reviewer.
It shares the GitHub App and inference clients. Keep its checkout, environment,
database, and restart cycle separate from the running reviewer.

The organization board is [Isaac Lab PR Queue](https://github.com/orgs/isaac-sim/projects/21).
Saved views include [High priority](https://github.com/orgs/isaac-sim/projects/21/views/2)
and [Overdue](https://github.com/orgs/isaac-sim/projects/21/views/3), plus
[No drafts](https://github.com/orgs/isaac-sim/projects/21/views/4).
Use [This week](https://github.com/orgs/isaac-sim/projects/21/views/5) for PRs opened
in the current calendar week, and [Drafts](https://github.com/orgs/isaac-sim/projects/21/views/6)
for open drafts only.
The main queue shows open PRs; merged and closed PRs disappear automatically.

## Policy

- Live automatic ownership coverage starts **December 1, 2026 at 00:00 Pacific**
  (`2026-12-01T08:00:00Z`). Open, ready PRs from that date receive a shepherd
  regardless of Priority, including the December catch-up batch. December drafts
  become eligible when marked ready. PRs opened before that date retain paced
  P0/P1 backlog intake. The original service launch remains in the audit history;
  this explicit backdating does not reset allocations, deadlines, or daily budgets.
- PRs opened after the persisted launch boundary enter automatically. Earlier
  PRs enter gradually: **five admissions and at most five assignment attempts per
  UTC day** by default. Restarts and deployments preserve both budgets.
- Existing backlog is also added to the Project as a tracking inventory, at
  most four new rows per full pass, with already-assigned PRs shown first. This
  does not assign people or enroll active work. Deadlines still reflect opening
  plus seven days, including overdue backlog. It lets
  maintainers prioritize directly in the board before admitting work.
- New, unassigned PRs that are ready for review use a **10-second assignment poll**.
  Drafts are tracked but receive no automatic assignee or review requests and
  consume no workload, recent fair-share weight, or triage budget. A new PR
  becomes eligible on the first poll after it leaves draft. Assignment runs before
  backlog size scans, classification, or Project updates. It does not wait for
  inference or an available effort slot. Prefer someone within effort capacity;
  if everyone is full, choose the least-loaded eligible shepherd and report
  `capacity_overflow`. Never assign the author; preserve a single manual assignee.
  GitHub outages, permission failures, or a roster with no eligible non-author
  can prevent assignment; these remain visible errors or warnings and are retried.
- `lifecycle:enroll` prioritizes a maintainer's backlog selections within that
  daily budget. Otherwise the worker selects confirmed priority, then oldest
  backlog PRs. Set `auto_enroll_backlog` to `false` for selection by label only;
  set `backlog_prs_per_day` to `0` to pause all further backlog intake and
  automatic backlog assignment attempts. Existing enrolled items remain tracked.
- There is **no PR-count cap**. December-and-later assignments balance the
  number of open, non-draft PRs in that intake cohort first, across all priorities.
  Pre-December assignments stay with their owners and do not skew this round's
  counts. Older backlog assignments balance the whole open assigned queue.
  Current cohort effort, recent allocation history over 14 days, and round robin
  break count ties. Drafts contribute no count, effort, or recent fair-share
  weight; unconfirmed reservations count once until resolved.
- The separate active-work budget for admitting older backlog remains six effort
  points per shepherd by default for P0/P1 work. Lower-priority PRs still count
  toward ownership balancing. New December-and-later PRs receive owners even
  when the active-work budget is full. Human effort labels override size estimates.
- A fresh December balancing round archives previous cohort allocation rows
  for audit and seeds a baseline from the current open December assignments.
  It preserves enrollment, deadlines, launch coverage, and daily backlog budgets.
  All December shepherds can change to balance this cohort; pre-December owners
  remain untouched. Unassigned older backlog keeps paced intake.

- At most three backlog assignment attempts occur per tracking pass, including
  backlog recovery retries. New PRs bypass that throttle and the daily backlog
  budget. Closed PRs consume no active workload. Authors are excluded. Multiple
  assignees are consolidated into one shepherd, whose review is requested
  automatically. The shepherd chooses and requests any additional reviewers.
- A refused or uncertain assignment does not stop other PRs. Pending intents
  remain durable until GitHub confirms the outcome or they can be cancelled.
  Only App-eligible roster members receive automatic assignments.
  GitHub's App-visible assignee discovery can omit valid repository writers.
  For configured roster members missing from that list, the worker checks their
  repository permissions with the same App and includes verified Write/Admin
  users. These checks are cached with discovery for one hour. Every assignment
  still requires GitHub to confirm the requested person in the response; a
  definitive refusal removes them from consideration until the next refresh.
- One **Deadline** is exactly seven days after the PR originally opened,
  including backlog that has not entered active work. Pushes, stage changes,
  handoffs, reopening, and deployment do not reset it. Existing enrollment-based
  deadlines migrate to this opening-based rule on the next tracking pass. The
  old `overdue_days` policy key is removed. Release milestones remain human-controlled.
- The model proposes classification, priority, effort, and disposition. It cannot
  select people, confirm priority, close, approve, merge, or execute PR content.
  Confirm priority in the Project's Priority field. Before a PR is imported,
  exactly one `priority:P0` through `priority:P3` label seeds that field.
  Once the row exists, edit Priority in the Project. Proposed priority stays in
  the advisory report and never promotes work past the cutoff.
  Prompt, vocabulary, and model changes invalidate advisory caches.
- The PR's native **Assignees** field identifies its shepherd. The worker adds
  one assignee and preserves manual handoffs. When several people are assigned,
  it keeps one non-author shepherd, requests their review, and removes redundant
  assignees. Former coassignees are not automatically made reviewers.
  The shepherd review must be confirmed or already completed before redundant assignees are removed. There is
  no separate owner or shepherd field. The policy's existing
  `chauffeurs` key names the shepherd roster.

## The board

Show **Title · Created · PR author · Assignees · Dedicated reviewers · Priority · Status · Deadline · Overdue**.
The linked PR supplies its title, URL, and assignee. The worker synchronizes the
PR author text field from the PR author's GitHub login, independently of its shepherd.
Group or filter by Assignees to review each shepherd's queue; sort by Deadline
to find the next merge-or-close decisions. A red **Overdue**
flag beside Deadline highlights missed deadlines in every saved view, while
Status continues to show the review or CI stage. The saved **Overdue** view uses
`is:open overdue:Overdue` to collect these PRs. Passive backlog can be overdue;
the flag does not enroll it or trigger bulk assignment.

The **PR queue** view uses `is:open`. The **No drafts** view uses
`is:open -is:draft`; marking a PR ready for review brings it into that view
automatically. Other saved views also exclude merged PRs. Completed rows remain
in the Project's underlying history and private queue state.

Saved views use **Created, descending**, so the newest PRs appear first. Created
is GitHub's native PR opening date, independent of when it entered the Project.
It appears immediately after Title in every view, including Drafts, so older drafts
are easy to spot. The Overdue flag marks opening-based deadlines missed after seven days.
The **This week** view includes open PRs created since Monday, including drafts.
Week boundaries use `America/Los_Angeles`; the service advances the saved date
filter on the first tracking pass each Monday. **Drafts** uses `is:open is:draft`.
Native view sorting persists independently of the service. To configure sorting
on a newly provisioned view, select **View → Sort by → Created**, choose descending,
and save the view. Setup and weekly refresh preserve saved sorting.

## Labels

Labels describe the PR's purpose using short names, with a ceiling of six per PR.
Simpler PRs have fewer labels. Examples include `bug`, `feature`, `docs`, `refactor`,
`test`, `chore`, `perf`, `assets`, `tasks`, `sensors`, `control`, `rl`, `mimic`,
`teleop`, `sim`, `ci`, `core`, `newton`, `physx`, and `ovphysx`.

Keep one change type, up to two main topics, and one relevant backend category.
The title's stated purpose and current changed-file ownership select the topics;
incidental documentation, changelog fragments, and broad core paths do not
accumulate a label for every touched directory. Cross-backend physics work uses
`physics`; a backend label replaces the generic `sim` label. Existing descriptive
human classifications take precedence over inference. The worker retains their
ownership across polls and corrects its own labels when the PR's purpose changes.

`overdue`, CI controls, explicit effort overrides, confirmed priority hints, and
merge/security controls take precedence within the six-label budget. Existing
CI trigger names such as `ci:run-docker` stay intact. If more than six operational
controls exist, the worker reports the conflict and preserves them for a maintainer.
Status, assignment, enrollment, and proposed priority belong in the Project or
private state; `lifecycle:enrolled`, `lifecycle:queued`, `priority:proposed:*`, and
placeholder classification labels are removed. A consumed `lifecycle:enroll`
request is removed after its admission has been saved.

This cleanup also covers passive backlog without enrolling or assigning it,
fetching uncached file lists, or consuming triage budgets. Old long names and
`type:`, `area:`, and `backend:` labels are consolidated into the short names.
Each changed PR uses one label replacement, after refreshing its current labels
to retain newly added controls. Replacements are spaced at least 1.2 seconds
apart; unchanged PRs need no label request. Lost responses are reconciled before
another write.

## Drafts

Draft PRs stay visible with Status **Draft**, their author, original opening-based
Deadline, Priority, and automatic Overdue flag. They receive no new automatic
assignee, reviewer requests, or advisory model work. Their estimated future size
does not count toward a shepherd's active workload or recent fair-share total.
Draft backlog does not consume daily admission or assignment slots.

PRs opened after launch enter the fast assignment path as soon as they become
ready for review. Older backlog retains its normal priority and daily intake
limits after leaving draft. An existing assignee can remain when a ready PR
returns to draft; its workload becomes zero immediately on the next poll.
Manual ownership is preserved. Assignment intents still awaiting confirmation
are cancelled when the PR is observed in draft, then reconsidered when ready.

## Reviewers

The worker requests a review from the PR's shepherd only. The shepherd is
responsible for finding and requesting a second reviewer and any specialists.
The worker never selects those people, prunes human review requests, or changes
team requests. Former coassignees do not automatically become reviewers.

The **Dedicated reviewers** text field shows the shepherd first, followed by
human-requested reviewers. It initially contains only the shepherd until people
request additional reviews. A selected human reviewer remains displayed after
they submit a review. Drafts and unassigned backlog have no active reviewers
displayed. The native Reviewers field remains hidden in saved views because it
also includes unrelated historical reviews.

An existing single human assignee is preserved. Multiple assignees are reduced
to the previous shepherd when still assigned, or the first non-author human
assignee. An author-only assignment is replaced by an eligible shepherd from
the configured assignment roster. No ownership map or automated reviewer pool
is used for review requests.

Repository ruleset 16056339 still requires two approvals overall, including one
from `isaac-lab-core-team`, on main, develop, and release branches. The shepherd
must recruit reviewers who satisfy those requirements. The service preserves
GitHub's approval gates, team requests, submitted reviews, and unresolved change
requests. It uses an additive `requestReviewsByLogin` update containing only
the shepherd. An already completed shepherd review is not requested again on
every poll or push. Lost responses are reconciled before retrying.

Unassigned backlog receives no review requests before active intake. Each full
pass processes up to two participant updates, prioritizing multiple assignees.
The cache tracks assignee and reviewer changes so a human's second-reviewer
request appears automatically in the Project. Failed updates wait five minutes
before retrying. A deployment can import verified cleanup results without
changing enrollment or backlog budgets.

## Priority and active work

| Priority | Meaning |
| --- | --- |
| P0 | Urgent: critical fixes and release blockers. |
| P1 | High: work that should move next. |
| P2 | Normal: the default for work without a confirmed priority. |
| P3 | Low: work that can wait while higher priorities are handled. |

The initial policy sets `"max_work_priority": "P1"`: only P0 and P1 enter new
backlog work, receive automatic backlog assignments, or consume lifecycle model
triage calls. P0 runs before P1, then age and the existing intake budgets apply.
Use P2 to include normal work, P3 to include all rated work, or P0 for urgent-only
operation. Change the private policy JSON and restart only the lifecycle worker.

New PRs always receive a shepherd, enter tracking, and receive their resolution
deadline regardless of priority. Lower-priority new or already-enrolled PRs keep
their owner, Status, and Deadline. They remain tracked, including closure and
overdue updates, while active lifecycle triage and backlog assignment wait.
Lowering priority never extends or pauses the deadline: the shepherd still owes
a merge-or-close decision. The independently running code reviewer keeps its own
policy; this cutoff controls the lifecycle queue and advisory triage.
If Project reads fail, new PR ownership continues while active backlog work and
lifecycle triage pause until authoritative priorities can be read again.

Set backlog Priority to P0 or P1 in the board to select it for paced intake.
Deadline and Overdue describe age, independently of active intake. For a PR not yet
imported, a confirmed `priority:P0` or `priority:P1` label seeds that choice.
An enrollment label does not bypass the
cutoff or daily limits. Missing confirmed priority starts at P2; conflicting
confirmed labels defer intake until corrected. A model's proposed P0 is not a
confirmed P0.

Once a PR appears in the inventory, **the Project's Priority field is authoritative**. Board changes
are read before selecting work on the next full tracking pass, normally within
a minute. The worker does not overwrite human edits or mirror later label edits
into the board. Clearing Priority defers work until it is rated again. Original
priority labels are intake hints; use the field after enrollment. A recreated
Project item retains its saved priority.
Preview reads the current field when a Project is configured; without a connected
Project it uses confirmed intake labels and saved priorities.

Filter the board with `is:open priority:P0,P1` to focus on high-priority work,
optionally adding `-is:draft`, and save the view. GitHub supports
[comma-separated values for one field](https://docs.github.com/en/issues/planning-and-tracking-with-projects/customizing-views-in-your-project/filtering-projects).
Keep the main queue available for ownership, lower-priority work, and deadlines.

## Status

One Status field reports the last confirmed stage, with reviews ahead of CI and
merge gates:

| Status | Meaning / shepherd action |
| --- | --- |
| Merged / Closed | GitHub records the final disposition. |
| Unassigned | No owner yet; assignment will retry. |
| Draft | The author needs to make the PR ready. |
| Requested change | A qualifying review requests changes; follow up with the author. |
| Pending reviews | Obtain the required reviews and approvals. |
| Merge conflict | Approvals are satisfied; arrange conflict resolution with the author. |
| Ready to merge | GitHub reports approved reviews and a clean merge gate. |
| Merge blocked | Approvals are satisfied; CI or another GitHub merge gate remains. |
| Blocked | A shepherd has recorded an external dependency or manual hold. |

Reviews, CI, and mergeability are refreshed every full tracking pass, including
when the PR's head and `updated_at` have not changed. Full passes start at most
once a minute and can take longer for a large queue or recovery. New-PR assignment
polls continue between API requests during long full passes, without waiting for
Project migration or review cleanup to finish.
Workflow facts are read in batches of 20 to stay below GitHub's query execution
timeout; existing Project items use batches of 50. Unchanged tracked items need
no individual Project request or field write.
The worker uses GitHub's effective review decision and the current head's check
rollup. Requested changes and missing approvals take precedence over CI and merge
gates. After approval, an unresolved merge gate produces Merge blocked (or Merge
conflict for a confirmed conflict). CI failures, pending checks, and reruns all
remain Merge blocked. A clean gate with no failed or pending checks produces
Ready to merge. Individual CI runs never publish their own Status; their details
remain in GitHub's checks.

Temporary API failures, missing responses, and mergeability recalculation retain
the last confirmed stage for the same head instead of publishing Checking and
then reverting it. API failures still appear in the worker's report and health
checks. A new commit invalidates the saved stage: without fresh current-head
facts, an assigned PR starts at Pending reviews. Unknown or stale facts never
promote a PR to Ready to merge. Checking, CI failure, and CI running remain legacy
Project options and are no longer published. Saved CI stages normalize once to
Merge blocked. Only review and merge stage changes write Status; other details
stay on the linked PR.

For an external dependency, set Status to **Blocked**. A manual hold survives
polls and restarts; change Status to another option to release it. Automatic
Merge blocked states clear when GitHub's gate clears. Closing or merging always
wins over a hold. Other statuses are maintained automatically. Project edits to
Deadline are restored from the saved deadline; normal workflow does not extend it.

Deadline is the target for a human merge-or-close decision. Once the saved deadline
has passed, the next full tracking pass sets the red Overdue flag and adds the
`overdue` PR label. Merging or closing clears both; reopening after the original
deadline restores them. The worker does not grant approval, merge, or close a PR.
The shepherd requests reviewers, collects approvals, follows up on the author
and CI, and makes sure the final decision happens by that date. GitHub rulesets
remain the merge authority.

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
policy file deliberately, including `max_work_priority`; the worker rejects
incomplete or obsolete policies.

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

The App needs organization Projects read/write permission,
accepted by the `isaac-sim` installation, plus the existing repository Contents
read, Issues write, and Pull requests write permissions. The installation tokens
remain scoped to `isaac-sim/IsaacLab`.
Explicit `--setup-project --apply` also requests repository Contents write for
creating the repository link, including when resuming an unlinked Project.
The App must grant that permission during setup; normal worker tokens continue
to request Contents read only. Workflow-settings queries use the Project write
grant even though those queries make no changes.

An organization admin can enable **Organization permissions → Projects → Read
and write** in the [GitHub App settings](https://github.com/organizations/isaac-sim/settings/apps/isaaclab-review-bot/permissions)
and approve the change in the [installation settings](https://github.com/organizations/isaac-sim/settings/installations).
Updating only the App declaration is insufficient: the installation must accept
the new grant. Existing reviewer operation does not need this Project grant.

Preview the schema without credentials or starting the queue:

```bash
uv run python pr_lifecycle.py --setup-project
```

After the grant is accepted, create or resume setup:

```bash
./launch_review_bot.sh --lifecycle --setup-project --apply
```

This creates **Isaac Lab PR Queue**, linked to `isaac-sim/IsaacLab`, or resumes an
open organization Project with that exact title. It prints the actual **url**
and **id**, plus a **view_url** for its seven-column table and **overdue_view_url**;
put the `PVT_...` ID in the private environment as `PR_LIFECYCLE_PROJECT_ID`.
It creates the Status, Priority, and Overdue options and Deadline field
without enrolling, assigning, labeling, or commenting on any PR. Repeating setup
recovers partial creation and preserves options on an existing populated board.
If multiple same-title boards exist, set the intended Project ID explicitly.
Once created, find the board in [the organization's Projects](https://github.com/orgs/isaac-sim/projects)
or follow the printed URL. No board exists merely because the worker is checked out.

For a manually created Project, the required fields are:

| Field | Type/options |
| --- | --- |
| Created | GitHub's native Created field; the PR's opening date |
| PR author | Text; synchronized from the PR author's GitHub login |
| Dedicated reviewers | Shepherd first, then human-requested reviewers; review history stays on the PR |
| Deadline | Date |
| Priority | Single select: P0, P1, P2, P3 |
| Overdue | Single select: Overdue (red); blank when on time or resolved |
| Status | Single select: Unassigned, Draft, Requested change, CI failure, Pending reviews, CI running, Merge conflict, Checking, Merge blocked, Blocked, Ready to merge, Merged, Closed |

Setup saves a **PR queue** table view showing Title, Created, PR author, Assignees,
Dedicated reviewers, Priority, Status, Deadline, and Overdue, filtered to `is:open`.
It reuses the first view on an empty board; on populated
boards it creates or updates its named view. It also creates or updates the
**Overdue**, **No drafts**, **This week**, and **Drafts** views and adds PR author,
Dedicated reviewers, Overdue, and Created to other
saved views. It preserves their layouts and filters while excluding merged PRs.
The worker never edits milestones. A database is
bound to its repository and first live Project; changing Project requires an
explicit item migration rather than reusing stale item IDs.

Before activation, open the Project's **Workflows** menu and turn off enabled
built-in workflows listed in setup's `required_actions`. GitHub enables
[closed/merged → Done workflows by default](https://docs.github.com/en/issues/planning-and-tracking-with-projects/automating-your-project/using-the-built-in-automations).
This worker owns both paced admission and Status updates. Preflight and live
startup refuse enabled Project workflows; later checks flag them if re-enabled.
Setup leaves existing workflows intact and reports the required UI changes.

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
Every subsequently opened PR is tracked; prompt ownership starts when it is ready for review.
Each fast poll retries unassigned new PRs and uncertain assignment intents. The
tracking pass enrolls PRs in the Project, maintains the compact purpose labels,
sets dates, and advances the bounded backlog batch. If inference is enabled,
the advisory brief follows asynchronously. Restarting reuses the same boundary,
budgets, enrollment dates, and allocation history.

The process assigns one shepherd. The shepherd obtains the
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
explicit dispositions remain the shepherd's responsibility.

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
