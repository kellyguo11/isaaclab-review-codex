# Copyright (c) 2022-2026, The Isaac Lab Project Developers (https://github.com/isaac-sim/IsaacLab/blob/main/CONTRIBUTORS.md).
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

"""Exercise clearance through the worker's GitHub and inference boundaries."""

from __future__ import annotations

import base64
import copy
import json
import sys
from types import SimpleNamespace

import pytest

import local_review_bot as bot
import process_clearance as policy


class GitHub:
    """In-memory GitHub transport; policy decisions are made by the production worker."""

    def __init__(self):
        self.pr = {
            "number": 42,
            "title": "Add robot",
            "body": "",
            "head": {"sha": "head1"},
            "base": {"sha": "base"},
            "changed_files": 1,
            "state": "open",
            "draft": False,
            "user": {"login": "author"},
            "html_url": "https://github.com/isaac-sim/IsaacLab/pull/42",
            "updated_at": "2026-12-21T00:00:00Z",
        }
        self.files = [self.file("assets/robot.usd")]
        self.comments = []
        self.checks = []
        self.writes = []
        self.manifests = {"pyproject.toml?ref=base": ""}
        self.members = {"maintainer": ("active", "write")}
        self.semantic = []
        self.model_failure = False
        self.comments_unavailable = False
        self.move_head = False
        self.clock = 10

    @staticmethod
    def file(path, patch="+robot contents", **values):
        return {
            "filename": path,
            "status": "added",
            "patch": patch,
            "sha": "blob1",
            "additions": sum(line.startswith("+") for line in patch.splitlines()),
            "deletions": sum(line.startswith("-") for line in patch.splitlines()),
            **values,
        }

    def command(self, body="/process-complete", login="maintainer", **values):
        self.clock += 1
        created = f"2026-12-21T00:00:{self.clock:02}Z"
        comment = {
            "id": len(self.comments) + 1,
            "body": body,
            "user": {"type": "User", "login": login},
            "created_at": created,
            "updated_at": created,
            "html_url": "https://github.com/isaac-sim/IsaacLab/pull/42#issuecomment-123",
            **values,
        }
        self.comments.append(comment)
        return comment

    def request(self, path, token, method="GET", payload=None, **options):
        if method != "GET":
            self.writes.append((method, path, copy.deepcopy(payload)))
        if "/check-runs" in path:
            if method == "GET":
                return {"check_runs": copy.deepcopy(self.checks)}
            if method == "POST":
                check = {"id": len(self.checks) + 1, "app": {"slug": "isaaclab-review-bot"}, **payload}
                self.checks.append(check)
            else:
                check = next(item for item in self.checks if item["id"] == int(path.rsplit("/", 1)[1]))
                check.update(payload)
            return copy.deepcopy(check)
        if "/compare/" in path:
            return {"merge_base_commit": {"sha": "base"}}
        if method == "POST" and path.endswith("/comments"):
            comment = self.command(payload["body"], "isaaclab-review-bot[bot]")
            comment["user"]["type"] = "Bot"
            return copy.deepcopy(comment)
        if method == "PATCH" and "/issues/comments/" in path:
            comment = next(item for item in self.comments if item["id"] == int(path.rsplit("/", 1)[1]))
            self.clock += 1
            comment.update(payload, updated_at=f"2026-12-21T00:00:{self.clock:02}Z")
            return copy.deepcopy(comment)
        if path.rsplit("/", 1)[0].endswith("/pulls"):
            return copy.deepcopy({**self.pr, "changed_files": len(self.files)})
        if "/memberships/" in path:
            return {"state": self.members.get(path.rsplit("/", 1)[1], ("none", "read"))[0]}
        if path.endswith("/permission"):
            return {"permission": self.members.get(path.split("/")[-2], ("none", "read"))[1]}
        if "/contents/" in path:
            name = path.split("/contents/", 1)[1]
            return {"encoding": "base64", "content": base64.b64encode(self.manifests[name].encode()).decode()}
        raise AssertionError((method, path, payload))

    def listing(self, path, token):
        if path.endswith("/files"):
            return copy.deepcopy(self.files)
        if path.endswith("/comments"):
            if self.comments_unavailable:
                raise RuntimeError("Comments are unavailable")
            return copy.deepcopy(self.comments)
        raise AssertionError(path)

    def inference(self, url, token, **kwargs):
        if self.model_failure:
            raise RuntimeError("Inference unavailable")
        if self.move_head:
            self.pr["head"]["sha"] = "new-head-during-scan"
        return {"choices": [{"message": {"content": json.dumps({"findings": self.semantic})}}]}


@pytest.fixture
def worker(monkeypatch):
    github = GitHub()
    runtime = SimpleNamespace(
        repository="isaac-sim/IsaacLab", review_models=("model1", "model2"), inference_api_key="key"
    )
    provider = SimpleNamespace(get_token=lambda write: "app-write" if write else "app-read")
    monkeypatch.setattr(policy.review, "_github_json", github.request)
    monkeypatch.setattr(policy.review, "_github_paginate", github.listing)
    monkeypatch.setattr(policy.review, "_request_json", github.inference)
    gate = policy.Gate(runtime, provider, {"repository": runtime.repository, "pulls": {}})
    return gate, github


def test_all_categories_block_with_separate_warning_even_when_model_reports_nothing(worker):
    gate, github = worker
    github.files += [
        github.file("policies/walk.pt", patch=""),
        github.file("data/demo.hdf5", patch=""),
        github.file("requirements.txt", patch="+new-library>=1"),
    ]
    github.manifests["requirements.txt?ref=head1"] = "new-library>=1"
    ordinary = github.command("Regular review: no blocking issues", login="isaaclab-review-bot[bot]")
    ordinary["user"]["type"] = "Bot"
    result = gate.evaluate(42, apply=True)

    assert result["conclusion"] == "failure"
    assert "## 🚨 Process clearance needed" in result["comment"]
    assert "> [!CAUTION]" in result["comment"]
    assert all(
        f"**{name}**" in result["comment"] for name in ("Assets", "Python dependencies", "Checkpoints", "Datasets")
    )
    assert "/process-complete\n" in result["comment"]
    assert github.comments[0]["body"] == "Regular review: no blocking issues"
    assert len(github.comments) == 2
    assert github.checks[-1]["conclusion"] == "failure"


@pytest.mark.parametrize(
    "login,member,permission,expected",
    [
        ("outsider", "none", "write", "failure"),
        ("reader", "active", "read", "failure"),
        ("invited", "pending", "write", "failure"),
        ("author", "active", "write", "success"),
    ],
)
def test_only_internal_writers_can_clear_including_pr_author(worker, login, member, permission, expected):
    gate, github = worker
    gate.evaluate(42, apply=True)
    github.members[login] = (member, permission)
    github.command(login=login)
    assert gate.evaluate(42, apply=True)["conclusion"] == expected


def test_one_confirmation_clears_multiple_categories_and_survives_restart_and_unrelated_push(worker, tmp_path):
    gate, github = worker
    github.files.append(github.file("policies/walk.pt", patch=""))
    gate.evaluate(42, apply=True)
    github.command()
    result = gate.evaluate(42, apply=True)
    assert result["conclusion"] == "success"
    assert "Cleared by @maintainer" in result["comment"]
    assert len([comment for comment in github.comments if policy.MARKER in comment["body"]]) == 1

    state_path = tmp_path / "state.json"
    bot._save_private_json(state_path, gate.state)
    gate = policy.Gate(gate.runtime, gate.provider, json.loads(state_path.read_text()))
    github.pr["head"]["sha"] = "head2"
    github.files.append(github.file("tests/test_robot.py", "+assert robot.is_valid()"))
    assert gate.evaluate(42, apply=True)["conclusion"] == "success"

    github.files[0]["patch"] = "+replacement robot contents"
    github.pr["head"]["sha"] = "head3"
    result = gate.evaluate(42, apply=True)
    assert result["conclusion"] == "failure"
    assert "**Assets** — 🔴 Clearance needed" in result["comment"]
    assert "**Checkpoints** — ✅ Cleared" in result["comment"]


@pytest.mark.parametrize("change", ["delete", "edit", "lose-membership"])
def test_deleted_or_edited_clearance_and_departed_approver_reblock(worker, change):
    gate, github = worker
    gate.evaluate(42, apply=True)
    command = github.command()
    assert gate.evaluate(42, apply=True)["conclusion"] == "success"
    if change == "delete":
        github.comments.remove(command)
    elif change == "edit":
        command["updated_at"] = "2026-12-21T00:00:40Z"
    else:
        github.members["maintainer"] = ("none", "write")
    assert gate.evaluate(42, apply=True)["conclusion"] == "failure"


def test_binary_resource_replacement_requires_new_clearance(worker):
    gate, github = worker
    github.files = [github.file("assets/model.usdc", patch="")]
    gate.evaluate(42, apply=True)
    github.command()
    assert gate.evaluate(42, apply=True)["conclusion"] == "success"
    github.files[0]["sha"] = "replacement-blob"
    github.pr["head"]["sha"] = "head2"
    assert gate.evaluate(42, apply=True)["conclusion"] == "failure"


def test_ai_assets_cannot_be_cleared_as_process_complete_and_false_positive_is_audited(worker):
    gate, github = worker
    github.pr["body"] = "This robot asset was AI-generated."
    gate.evaluate(42, apply=True)
    github.command()
    result = gate.evaluate(42, apply=True)
    assert result["conclusion"] == "failure"
    assert "🚫 Release prohibited" in result["comment"]

    github.command("/process-not-needed ai_assets These are manually authored assets; the declaration was mistaken.")
    assert gate.evaluate(42, apply=True)["conclusion"] == "success"
    revoke = github.command("/process-revoke")
    assert gate.evaluate(42, apply=True)["conclusion"] == "failure"
    github.comments.remove(revoke)
    assert gate.evaluate(42, apply=True)["conclusion"] == "failure"


def test_false_positive_dismissal_does_not_waive_other_processes(worker):
    gate, github = worker
    github.pr["body"] = "This robot asset was AI-generated."
    gate.evaluate(42, apply=True)
    github.command("/process-not-needed ai_assets The mesh was manually authored.")
    result = gate.evaluate(42, apply=True)
    assert result["conclusion"] == "failure"
    assert "**Assets** — 🔴 Clearance needed" in result["comment"]
    assert "Detection dismissed by @maintainer" in result["comment"]
    github.command()
    # A generic completion must preserve an earlier provenance dismissal.
    assert gate.evaluate(42, apply=True)["conclusion"] == "success"


@pytest.mark.parametrize("failure", ["missing-patch", "truncated-patch", "missing-files", "model-error"])
def test_incomplete_scans_fail_closed_and_cannot_be_dismissed(worker, failure):
    gate, github = worker
    gate.evaluate(42, apply=True)
    github.pr["head"]["sha"] = "head2"
    if failure == "missing-patch":
        github.files = [github.file("download_resources.py", "", additions=1)]
    elif failure == "truncated-patch":
        github.files[0]["additions"] = 2
    elif failure == "missing-files":
        original = github.listing
        gate.listing = lambda path: [] if path.endswith("/files") else original(path, "token")
    else:
        github.model_failure = True
    github.command("/process-not-needed Already processed")
    result = gate.evaluate(42, apply=True)
    assert result["conclusion"] == "failure"
    assert "could not complete" in result["comment"]
    assert github.checks[-1]["conclusion"] == "failure"


def test_push_during_scan_never_publishes_success(worker):
    gate, github = worker
    github.move_head = True
    github.files = [github.file("src/ordinary.py", "+print('hello')")]
    with pytest.raises(RuntimeError, match="changed during the scan"):
        gate.evaluate(42, apply=True)
    assert not any(payload.get("conclusion") == "success" for _, _, payload in github.writes)


def test_unreadable_commands_revoke_existing_success_without_duplicating_notice(worker):
    gate, github = worker
    gate.evaluate(42, apply=True)
    github.command()
    assert gate.evaluate(42, apply=True)["conclusion"] == "success"
    comment_count = len(github.comments)
    github.comments_unavailable = True
    assert gate.evaluate(42, apply=True)["conclusion"] == "failure"
    assert github.checks[-1]["conclusion"] == "failure"
    assert len(github.comments) == comment_count


def test_stale_commands_and_edits_do_not_clear_new_findings(worker):
    gate, github = worker
    github.command()
    result = gate.evaluate(42, apply=True)
    assert result["conclusion"] == "failure"
    assert "predates this scan" in result["comment"]
    github.command(updated_at="2026-12-21T00:00:40Z")
    assert gate.evaluate(42, apply=True)["conclusion"] == "failure"
    github.command()
    assert gate.evaluate(42, apply=True)["conclusion"] == "success"


def test_model_supplements_rules_with_downloader_evidence_but_cannot_invent_evidence(worker):
    gate, github = worker
    github.files = [github.file("download.py", '+download("training trajectories", bucket)')]
    github.semantic = [
        {
            "category": "datasets",
            "path": "download.py",
            "evidence": '+download("training trajectories", bucket)',
            "package": "",
        }
    ]
    assert gate.evaluate(42, apply=True)["conclusion"] == "failure"
    assert "**Datasets**" in github.comments[-1]["body"]
    github.pr["head"]["sha"] = "head2"
    github.semantic[0]["evidence"] = "invented finding"
    result = gate.evaluate(42, apply=True)
    assert "could not complete" in result["comment"]


@pytest.mark.parametrize(
    "previous,current",
    [
        ("numpy>=1", "numpy>=2"),
        ("numpy @ git+https://example.com/numpy.git@old", "numpy @ git+https://example.com/numpy.git@new"),
    ],
)
def test_new_dependencies_detected_without_blocking_existing_package_updates(worker, previous, current):
    gate, github = worker
    github.pr["title"] = "Update dependency"
    github.files = [
        github.file(
            "pyproject.toml",
            f"-dependencies = {json.dumps([previous])}\n+dependencies = {json.dumps([current])}",
            status="modified",
        )
    ]
    github.manifests = {
        "pyproject.toml?ref=base": "[project]\ndependencies = " + json.dumps([previous]),
        "pyproject.toml?ref=head1": "[project]\ndependencies = " + json.dumps([current]),
    }
    assert gate.evaluate(42, apply=True)["conclusion"] == "success"
    assert not github.comments

    github.pr["head"]["sha"] = "head2"
    github.files[0]["patch"] = '-dependencies = ["numpy>=1"]\n+dependencies = ["numpy>=2", "new-package"]'
    github.manifests["pyproject.toml?ref=head2"] = '[project]\ndependencies = ["numpy>=2", "new-package"]'
    result = gate.evaluate(42, apply=True)
    assert result["conclusion"] == "failure"
    assert "**Python dependencies**" in result["comment"]


def test_dry_run_never_writes_github_or_claims_clearance(worker):
    gate, github = worker
    result = gate.evaluate(42)
    assert result["conclusion"] == "failure"
    assert github.writes == []


def test_checkpoint_and_dataset_code_names_do_not_count_as_artifacts(worker):
    gate, github = worker
    github.files = [
        github.file("changelog.d/checkpoint-loading.fixed.rst", "+* Fixed playback of the published checkpoint."),
        github.file("scripts/dataset_export.py", "+def export_samples():\n+    pass"),
    ]
    assert gate.evaluate(42, apply=True)["conclusion"] == "success"
    assert not github.comments

    github.pr["head"]["sha"] = "head2"
    github.files.append(
        github.file(
            "scripts/resources.py",
            '+DATA = "https://huggingface.co/datasets/example/demonstrations"\n'
            '+MODEL = "https://example.com/checkpoints/released-model"',
        )
    )
    result = gate.evaluate(42, apply=True)
    assert result["conclusion"] == "failure"
    assert set(gate.state["pulls"]["42"]["snapshot"]) == {"datasets", "checkpoints"}


def test_lockfile_version_and_git_pin_updates_only_gate_new_package_names(worker):
    gate, github = worker
    old = '[[package]]\nname = "fovi"\nversion = "2.7.0"\nsource = { git = "https://example.com/fovi?rev=old" }\nsdist = {url = "https://example.com/fovi-2.7.0.tar.gz"}\n'
    new = old.replace("2.7.0", "2.7.1").replace("?rev=old", "?rev=new")
    github.pr.update(title="Bump fovi to 2.7.1", body="Existing fovi dependency updated to 2.7.1.")
    github.files = [
        github.file("uv.lock", '+sdist = {url = "https://example.com/fovi-2.7.1.tar.gz"}', status="modified")
    ]
    github.manifests.update({"uv.lock?ref=base": old, "uv.lock?ref=head1": new})
    # Even a model misclassification in the description cannot make an existing package new.
    github.semantic = [
        {
            "category": "dependencies",
            "path": policy.DESCRIPTION_PATH,
            "evidence": "Existing fovi dependency updated to 2.7.1.",
            "package": "fovi",
        }
    ]
    assert gate.evaluate(42, apply=True)["conclusion"] == "success"
    assert not github.comments

    github.pr["head"]["sha"] = "head2"
    github.manifests["uv.lock?ref=head2"] = new + '\n[[package]]\nname = "new-lib"\nversion = "1.0"\n'
    github.files[0] = github.file("uv.lock", '+name = "new-lib"\n+version = "1.0"', status="modified")
    result = gate.evaluate(42, apply=True)
    assert result["conclusion"] == "failure"
    assert set(gate.state["pulls"]["42"]["snapshot"]) == {"dependencies"}
    assert any(item["evidence"] == "new-lib" for item in gate.state["pulls"]["42"]["findings"])


def test_watch_only_admits_new_ready_prs_and_preserves_boundary_on_restart(worker, monkeypatch, tmp_path):
    gate, github = worker
    state_file = tmp_path / "watch.json"
    # Migrate state produced by the old backlog-scanning worker without enrolling those PRs.
    bot._save_private_json(state_file, {"repository": gate.runtime.repository, "pulls": {"42": {}}})
    github.pr["created_at"] = "2000-01-01T00:00:00Z"
    gate.runtime.client_id = "client"
    gate.runtime.private_key_path = tmp_path / "key.pem"
    original_listing = github.listing

    def listing(path, token):
        if "/pulls?state=open" in path:
            return [copy.deepcopy(github.pr)]
        return original_listing(path, token)

    monkeypatch.setattr(policy.review, "_github_paginate", listing)
    monkeypatch.setattr(policy.bot, "_load_configuration", lambda: gate.runtime)
    monkeypatch.setattr(policy.bot, "_reject_personal_github_credentials", lambda: None)
    monkeypatch.setattr(policy.bot, "GitHubAppTokenProvider", lambda *args, **kwargs: gate.provider)
    monkeypatch.setattr(sys, "argv", ["process_clearance.py", "--watch", "--apply", "--state-file", str(state_file)])
    polls = 0

    def advance(_):
        nonlocal polls
        polls += 1
        if polls == 1:
            assert not github.writes
            github.pr.update(number=43, created_at="2099-01-01T00:00:00Z", draft=True)
        elif polls == 2:
            assert not github.writes
            github.pr["draft"] = False
        else:
            raise KeyboardInterrupt

    monkeypatch.setattr(policy.time, "sleep", advance)
    with pytest.raises(KeyboardInterrupt):
        policy.main()
    saved = json.loads(state_file.read_text())
    boundary = saved["watch_started_at"]
    assert "43" in saved["pulls"] and saved["pulls"]["42"] == {}
    assert github.checks[-1]["conclusion"] == "failure"
    github.writes.clear()

    def stop(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(policy.time, "sleep", stop)
    with pytest.raises(KeyboardInterrupt):
        policy.main()
    assert not github.writes
    assert json.loads(state_file.read_text())["watch_started_at"] == boundary


def test_corrected_asset_path_in_documentation_is_not_an_asset_release(worker):
    gate, github = worker
    path = "docs/schema_cfgs.rst"
    reference = "{ISAACLAB_NUCLEUS_DIR}/Robots/FrankaEmika/franka_panda.usda"
    github.files = [github.file(path, '+usd_path=f"' + reference + '",', status="modified")]
    github.semantic = [{"category": "assets", "path": path, "evidence": reference, "package": ""}]
    assert gate.evaluate(42, apply=True)["conclusion"] == "success"
    assert not github.comments

    # Embedding new media is a release, rather than an example reference.
    github.pr["head"]["sha"] = "head2"
    image = "https://example.com/new-illustration.png"
    github.files[0] = github.file(path, "+.. image:: " + image, status="modified")
    github.semantic = [{"category": "assets", "path": path, "evidence": image, "package": ""}]
    assert gate.evaluate(42, apply=True)["conclusion"] == "failure"


@pytest.mark.parametrize("source", ["removed-config", "retained-config"])
def test_reusing_existing_assets_does_not_require_release_clearance(worker, source):
    gate, github = worker
    path = "tasks/pour_cfg.py"
    old = 'CUPS = "Contrib/MPM/Pour/franka_pour_cups.usda"\nTABLE = f"{ISAAC_NUCLEUS_DIR}/Props/Mounts/SeattleLabTable/table_instanceable.usd"'
    cups = "{ISAACLAB_NUCLEUS_DIR}/Contrib/MPM/Pour/franka_pour_cups.usda"
    table = "{ISAAC_NUCLEUS_DIR}/Props/Mounts/SeattleLabTable/table_instanceable.usd"
    current = '+cups = f"' + cups + '"\n+table = f"' + table + '"'
    github.files = [github.file(path, current, status="added" if source == "removed-config" else "modified")]
    if source == "removed-config":
        github.files.append(
            github.file("tasks/old_cfg.py", "\n".join("-" + line for line in old.splitlines()), status="removed")
        )
    else:
        github.manifests[path + "?ref=base"] = old
    github.semantic = [
        {"category": "assets", "path": path, "evidence": value, "package": ""} for value in [cups, table]
    ]
    assert gate.evaluate(42, apply=True)["conclusion"] == "success"
    assert not github.comments

    # A genuinely new asset on the same server still requires clearance.
    github.pr["head"]["sha"] = "head2"
    new_cup = "{ISAACLAB_NUCLEUS_DIR}/Contrib/MPM/Pour/new_cup.usda"
    github.files[0] = github.file(path, '+cups = f"' + new_cup + '"', status=github.files[0]["status"])
    github.semantic = [{"category": "assets", "path": path, "evidence": new_cup, "package": ""}]
    assert gate.evaluate(42, apply=True)["conclusion"] == "failure"
