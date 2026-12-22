# Contribution process clearance

`process_clearance.py` runs independently of model code reviews and PR queue
assignments. By default it watches newly opened, ready-for-review PRs. It detects
restricted additions, publishes a `Contribution policy`
check on the PR head, and maintains one separate conversation comment beginning
with **🚨 Process clearance needed** and a GitHub CAUTION callout. The comment
lists affected categories and files. Ordinary PRs get a passing check without
an extra comment. A previously flagged PR's comment changes to a green result
when its additions are cleared or removed.

## Maintainer interaction

After completing the applicable internal processes, post a new PR comment:

```text
/process-complete
```

This single attestation clears all currently flagged categories except
AI-generated assets. The user must be an active member of the `isaac-sim`
GitHub organization with Write, Maintain, or Admin access to the repository.
The PR author can also clear the PR if they meet those requirements. Outside
collaborators, read-only members, and bots cannot clear it. Membership and
repository permissions are checked through GitHub,
including private organization membership.

**Do not post internal process links, reference numbers, or documents.** The
bot never requests or publishes them. The attestation records the approver,
command comment, reviewed revision, and fingerprints of the restricted changes.
It confirms that the required processes were followed; it does not perform them.

Other commands, with the same authorization requirements:

| Command | Meaning |
| --- | --- |
| `/process-not-needed <category> <brief public reason>` | Dismiss one false-positive category: `assets`, `dependencies`, `checkpoints`, `datasets`, or `ai_assets`. Describe the detection mistake without revealing internal information. |
| `/process-revoke` | Cancel all earlier clearance. A later valid attestation is needed to clear the PR again. |

Commands must be standalone, new comments. Edited commands are rejected.
Deleting or editing a clearance comment invalidates that clearance. Deleting a
revocation does not restore an earlier clearance. Removing the approver's
organization membership or write access invalidates their clearance at the next
verification. Unchanged PRs are reverified hourly; PR updates trigger another
evaluation.

Unrelated file changes preserve existing clearance. Changes to flagged file
content invalidate its category's clearance. Hunk position changes alone do not.
The bot conservatively includes all changed lines in each flagged file, so an
unrelated edit within that same file may require confirmation again. Clearance
is never inferred from a label, ordinary approving review, or model response.

AI-generated assets cannot be released. `/process-complete` cannot clear that
restriction. Remove the asset, or use the false-positive command only when the
AI provenance detection is wrong. The bot cannot determine asset provenance
from appearance; human provenance verification remains necessary.

## Detection and failures

The worker combines deterministic file and resource checks, dependency-manifest
comparison, and a separate structured model scan. It inspects PR titles and
descriptions too. It checks hosted resource references and downloader code as
well as committed artifacts. Adding an asset reference is not automatically an
asset release: task migrations and references already present in removed code,
unchanged diff context, or the previous version of a changed Python file are
excluded. Documentation code examples do not introduce assets; embedded new
media can. A new external asset needs a concrete new path or URL as evidence,
and committed asset files remain checked directly.

Dependency manifests and lockfiles are compared
by normalized package name against the PR's merge base. Only new package names,
including newly resolved transitive packages, require dependency clearance.
Version constraints, Git revisions, source URLs, hashes, and archive URLs for
existing packages do not. Package archives in lockfiles are never scanned as
assets or datasets. The model receives the existing package inventory and cannot
flag an inventoried package as a new dependency. Dynamic or unsupported manifest formats
conservatively require dependency review.

Model findings can add categories, never remove deterministic findings or grant
clearance. Their evidence must quote an added line in the exact inspected file.
The model receives patches and PR text as untrusted data; PR code is never
checked out, imported, installed, or executed by the worker.

Incomplete file lists, missing or truncated patches, oversized patches, model
failures, and failed authorization verification block the check. A clearance
command cannot bypass a failed scan. Scan results are cached by policy,
head/base revisions, and PR text. Changes to the scanner or model configuration
invalidate cached scans and prior fingerprints conservatively.

Automatic detection is not proof that every undeclared resource was found.
Constructed URLs and opaque downloader code can evade semantic classification;
asset provenance requires human review. Keep normal review requirements.

## Deployment

The gate is a separate process using the review bot's existing App credentials
and inference configuration. The normal reviewer does not request its extra
permissions. Preview is the default, and performs no GitHub writes or durable
clearance-state updates:

```bash
uv sync --locked
./launch_review_bot.sh --process-clearance --pr 1234
```

Before enabling publication:

1. Grant the `isaaclab-review-bot` GitHub App **Checks: Read and write**.
   Keep **Organization members: Read**, **Contents: Read**, **Issues: Write**,
   and **Pull requests: Write** available. Approve the App installation's new
   permissions in `isaac-sim` if GitHub requests it. The worker requests
   repository-scoped tokens with those permissions; it does not request
   Contents write, Projects access, or repository administration.
2. Deploy this revision to the checkout configured by `ISAACLAB_REVIEW_BOT_DIR`
   in the owner-only `~/.config/isaaclab-review-bot/environment` file. Run a
   single evaluated PR with `--apply` to register the check:

   ```bash
   ./launch_review_bot.sh --process-clearance --pr 1234 --apply
   ```

3. Add **Contribution policy** as a required status check to the existing
   `main/develop` ruleset (ID `16056339`), which covers `main`, `develop`, and
   `release/*`. Preserve its existing checks, approvals, and bypass settings. Select
   **isaaclab-review-bot** as its expected GitHub App source. Restrict ruleset
   bypass privileges; an advisory comment or a non-required check does not
   enforce merging. Configure this in GitHub settings using repository admin
   access. The worker deliberately cannot weaken branch protections.
4. Install and start the independent service from the deployed checkout:

   ```bash
   install -m 644 isaaclab-process-clearance.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now isaaclab-process-clearance.service
   journalctl --user -u isaaclab-process-clearance.service -n 30 --no-pager
   ```

The initial watch run records a persistent intake cutoff and leaves **all existing
PRs alone**, including records left by earlier backlog-scanning versions. Only PRs
opened after that cutoff are evaluated automatically. New drafts wait until they
are marked ready. Updates to older PRs do not enroll them. Restarts preserve the
cutoff; eligible new PRs opened while the worker was offline are picked up later.
Use `--pr NUMBER` to explicitly evaluate an older PR. Subsequent polls skip
unchanged eligible PRs until verification is due. Preview watch mode also persists
the intake cutoff but never clearance decisions or GitHub writes.

Before requiring the check globally, explicitly evaluate or exempt older PRs:
their missing check would otherwise block merging. A stopped worker cannot grant
checks to new heads, but cannot revoke an already passing check while offline.

The default state file is
`~/.local/state/isaaclab-review-bot/process-clearance.json` (or under
`XDG_STATE_HOME`). It is saved atomically with owner-only permissions and has a
single-worker lock. Keep it on persistent storage and back it up with the
reviewer state. State loss conservatively requires new attestations. Use
`--state-file` to isolate another instance; do not run multiple publishing
instances against the same repository.

Merge queues need explicit integration before use: this worker publishes checks
on PR heads and does not yet evaluate synthetic merge-group commits. Requiring
this check on a merge queue without that integration will block the queue.

GitHub references:
[check-run permissions](https://docs.github.com/en/rest/checks/runs#create-a-check-run),
[required checks and expected App sources](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets),
[organization membership API](https://docs.github.com/en/rest/orgs/members#get-organization-membership-for-a-user).

## Validation

```bash
uv run python -m pytest -q
uv run ruff check .
uv run ruff format --check process_clearance.py test_process_clearance.py local_review_bot.py test_local_review_bot.py test_launch_review_bot.py
bash -n launch_review_bot.sh
git diff --check
```
