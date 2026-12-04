# Copyright (c) 2022-2026, The Isaac Lab Project Developers (https://github.com/isaac-sim/IsaacLab/blob/main/CONTRIBUTORS.md).
# All rights reserved.
#
# SPDX-License-Identifier: BSD-3-Clause

"""Queue behavior at the worker boundary, with real durable SQLite state."""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import pr_lifecycle as lifecycle

NOW = dt.datetime(2026, 11, 30, 12, tzinfo=dt.timezone.utc)
RUNTIME = SimpleNamespace(review_models=("first", "fallback"), inference_api_key="test-key")


def pull(number, *, old=False, author="contributor", lines=50, assignees=(), labels=()):
    return {
        "number": number,
        "node_id": f"PR_{number}",
        "state": "open",
        "merged_at": None,
        "title": "fix: repair sensor reset",
        "body": "Correct reset behavior.",
        "draft": False,
        "created_at": "2026-10-01T12:00:00Z" if old else "2026-11-30T11:00:00Z",
        "updated_at": "2026-11-30T11:00:00Z",
        "head": {"sha": f"head-{number}"},
        "html_url": f"https://github.com/isaac-sim/IsaacLab/pull/{number}",
        "user": {"login": author},
        "assignees": [{"login": name} for name in assignees],
        "labels": [{"name": name} for name in labels],
        "additions": lines,
        "deletions": 0,
        "changed_files": 1,
    }


class FakeGitHub:
    """The external GitHub service; queue policy and persistence remain production code."""

    def __init__(self, pulls):
        self.pulls = {pr["number"]: copy.deepcopy(pr) for pr in pulls}
        self.writes = []
        self.assignments = []
        self.briefs = {}
        self.projects = {}
        self.discussion = []
        self.lose_response = False
        self.revision = 0
        self.project_id = "PVT_test"

    def check_project(self):
        pass

    def open_pulls(self):
        return [copy.deepcopy(pr) for pr in self.pulls.values() if pr["state"] == "open"]

    def eligible_chauffeurs(self):
        return {"alice", "bob"}

    def pull(self, number):
        return copy.deepcopy(self.pulls[number])

    def files(self, number):
        return [{"filename": "source/isaaclab_newton/isaaclab_newton/sensors/contact.py"}]

    def context(self, pr):
        return {
            "url": pr["html_url"],
            "title": pr["title"],
            "body": pr["body"],
            "head": pr["head"]["sha"],
            "files": [{"path": self.files(pr["number"])[0]["filename"], "patch": "+changed"}],
            "discussion": copy.deepcopy(self.discussion),
            "reviews": [],
            "context_limited": False,
        }

    def touch(self, number):
        self.revision += 1
        self.pulls[number]["updated_at"] = (NOW + dt.timedelta(seconds=self.revision)).isoformat()

    def assign(self, number, login):
        self.writes.append(("assign", number, login))
        self.assignments.append((number, login))
        self.pulls[number]["assignees"].append({"login": login})
        self.touch(number)
        if self.lose_response:
            self.lose_response = False
            raise RuntimeError("Assignment response lost")
        return self.pull(number)

    def set_labels(self, pr, add, remove):
        if not add and not remove:
            return
        self.writes.append(("labels", pr["number"], add, remove))
        labels = {item["name"] for item in self.pulls[pr["number"]]["labels"]}
        self.pulls[pr["number"]]["labels"] = [{"name": name} for name in (labels | add) - remove]
        self.touch(pr["number"])

    def brief(self, pr, body):
        self.writes.append(("brief", pr["number"]))
        self.briefs[pr["number"]] = body
        self.touch(pr["number"])

    def project(self, pr, record, config):
        self.writes.append(("project", pr["number"]))
        self.projects[pr["number"]] = {"state": pr["state"], "enrolled_at": record["enrolled_at"]}


@pytest.fixture
def queue(tmp_path):
    config = json.loads(Path(__file__).with_name("lifecycle.json").read_text())
    config["chauffeurs"] = ["Alice", "Bob"]
    config["auto_enroll_backlog"] = False
    config["max_backlog_assignments_per_poll"] = 100
    state = lifecycle.Store(tmp_path / "lifecycle.sqlite3", config["repository"])
    state.set_meta("launch_at", "2026-11-29T12:00:00+00:00")
    yield config, state
    state.close()


def run(api, queue, *, now=NOW, apply=True, llm=False, backlog_limit=0, **kwargs):
    config, state = queue
    return lifecycle.reconcile(
        api, state, config, RUNTIME, now=now, apply=apply, use_llm=llm, backlog_limit=backlog_limit, **kwargs
    )


def label_names(api, number):
    return {item["name"] for item in api.pulls[number]["labels"]}


def test_controlled_backlog_admission_persistent_deadline_and_closure(queue):
    api = FakeGitHub([pull(1, old=True), pull(2)])
    first = run(api, queue)
    assert not first["errors"]
    assert api.assignments == [(2, "Alice")]
    assert not queue[1].pull(1).get("enrolled_at")
    assert 1 not in api.projects

    api.pulls[1]["labels"].append({"name": "lifecycle:enroll"})
    admission = NOW + dt.timedelta(days=1)
    run(api, queue, now=admission)
    assert api.assignments[-1] == (1, "Bob")
    assert lifecycle.timestamp(queue[1].pull(1)["enrolled_at"]) == admission
    assert "overdue" not in label_names(api, 1)
    run(api, queue, now=admission + dt.timedelta(days=7))
    assert "overdue" not in label_names(api, 1)
    run(api, queue, now=admission + dt.timedelta(days=7, seconds=1))
    assert "overdue" in label_names(api, 1)
    api.pulls[1]["state"] = "closed"
    run(api, queue, now=admission + dt.timedelta(days=8))
    assert "overdue" not in label_names(api, 1)
    assert api.projects[1]["state"] == "closed"
    api.pulls[1]["state"] = "open"
    run(api, queue, now=admission + dt.timedelta(days=9))
    assert lifecycle.timestamp(queue[1].pull(1)["enrolled_at"]) == admission
    assert "overdue" in label_names(api, 1)


def test_new_prs_exclude_authors_and_assign_even_when_capacity_is_full(queue):
    api = FakeGitHub([pull(1, author="ALICE", lines=2000), pull(2), pull(3, lines=2000), pull(4), pull(5)])
    result = run(api, queue)
    assert not result["errors"]
    assert api.assignments == [(1, "Bob"), (2, "Alice"), (3, "Alice"), (4, "Bob"), (5, "Alice")]
    assert "lifecycle:queued" not in label_names(api, 5)
    assert 5 in api.projects
    assert [item["weight"] for item in queue[1].allocations()] == [5, 1, 5, 1, 1]


def test_recent_fair_share_prevents_fast_chauffeur_receiving_everything(queue):
    for number, login in ((90, "Alice"), (91, "Bob")):
        reservation = queue[1].reserve(number, login, 5, NOW - dt.timedelta(days=1))
        queue[1].finish(reservation, "assigned")
    api = FakeGitHub([pull(80, old=True, lines=2000, assignees=("Alice",)), pull(1), pull(2)])
    run(api, queue)
    assert api.assignments == [(1, "Bob"), (2, "Alice")]


def test_legacy_assignments_consume_effort_capacity_but_closed_prs_do_not(queue):
    legacy = [
        pull(number, old=True, assignees=(login,), lines=200)
        for login, numbers in (("Alice", (10, 11, 12)), ("Bob", (20, 21, 22)))
        for number in numbers
    ]
    api = FakeGitHub([*legacy, pull(1, old=True, labels=("lifecycle:enroll",))])
    run(api, queue)
    assert not api.assignments
    assert "lifecycle:queued" in label_names(api, 1)
    api.pulls[10].update(state="closed", merged_at=NOW.isoformat())
    run(api, queue)
    assert api.assignments == [(1, "Alice")]


def test_preview_simulates_the_batch_without_writing_or_consuming_allocations(queue):
    api = FakeGitHub([pull(1), pull(2), pull(3, lines=2000), pull(4, lines=2000)])
    result = run(api, queue, apply=False)
    assert [item["chauffeur"] for item in result["items"]] == ["Alice", "Bob", "Alice", "Bob"]
    assert not api.writes
    assert not queue[1].allocations()
    assert not queue[1].pull(1).get("enrolled_at")
    applied = run(api, queue)
    assert [item["chauffeur"] for item in applied["items"]] == ["Alice", "Bob", "Alice", "Bob"]


@pytest.mark.parametrize("merged", [False, True])
def test_lost_assignment_response_recovers_after_restart_without_duplicate_allocation(queue, tmp_path, merged):
    api = FakeGitHub([pull(1)])
    api.lose_response = True
    assert run(api, queue)["errors"]
    assert len(queue[1].allocations(pending=True)) == 1
    if merged:
        api.pulls[1].update(state="closed", merged_at=NOW.isoformat())
    with contextlib.closing(lifecycle.Store(tmp_path / "lifecycle.sqlite3", queue[0]["repository"])) as restarted:
        run(api, (queue[0], restarted))
        assert len(restarted.allocations()) == 1
        assert not restarted.allocations(pending=True)
        assert restarted.meta("cursor") == "1"
    assert api.assignments == [(1, "Alice")]


def test_model_failure_and_persistent_budget_do_not_block_queue_management(queue, monkeypatch):
    calls = []
    queue[0]["max_model_calls_per_day"] = 1

    def fail(*args, **kwargs):
        calls.append(kwargs["payload"])
        raise RuntimeError("Provider unavailable")

    monkeypatch.setattr(lifecycle.review, "_request_json", fail)
    api = FakeGitHub([pull(1)])
    result = run(api, queue, llm=True)
    assert result["warnings"] and not result["errors"]
    assert api.assignments == [(1, "Alice")]
    assert {"type:bug", "area:sensors", "backend:newton", "priority:proposed:P2"} <= label_names(api, 1)
    run(api, queue, llm=True)
    assert len(calls) == 1
    assert queue[1].meta("model-calls:2026-11-30") == "1"


def model_proposal(url):
    return {
        "summary": "Repair sensor reset.",
        "type": "bug",
        "areas": ["sensors"],
        "backends": ["newton"],
        "priority": "P1",
        "effort": 2,
        "disposition": "close",
        "confidence": 0.9,
        "rationale": "Maintainer should confirm the intended scope.",
        "evidence": [url],
    }


def test_llm_caching_advisory_disposition_and_human_overrides(queue, monkeypatch):
    api = FakeGitHub([pull(1)])
    calls = []

    def completion(*args, **kwargs):
        calls.append(kwargs["payload"])
        return {"choices": [{"message": {"content": json.dumps(model_proposal(api.pulls[1]["html_url"]))}}]}

    monkeypatch.setattr(lifecycle.review, "_request_json", completion)
    run(api, queue, llm=True)
    run(api, queue, llm=True)
    assert len(calls) == 1
    assert calls[0]["max_tokens"] == 8192
    assert api.pulls[1]["state"] == "open"  # A model's close recommendation is advisory.
    assert "Triage proposal" in api.briefs[1]
    api.pulls[1]["labels"] = [
        {"name": name}
        for name in ("type:feature", "area:docs", "backend:physx", "priority:P0", "priority:proposed:P3", "effort:1")
    ]
    api.discussion.append({"url": api.pulls[1]["html_url"] + "#issuecomment-1", "body": "Human follow-up"})
    api.touch(1)
    result = run(api, queue, llm=True)
    assert len(calls) == 2
    assert {"type:feature", "area:docs", "backend:physx", "priority:P0", "priority:proposed:P3"} <= label_names(api, 1)
    assert result["items"][0]["weight"] == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("evidence", ["https://unseen.example/claim"]),
        ("effort", True),
        ("chauffeur", "attacker"),
        ("confidence", float("nan")),
    ],
)
def test_untrusted_model_output_is_validated_locally(queue, field, value):
    api = FakeGitHub([pull(1)])
    context = api.context(api.pulls[1])
    proposal = {**model_proposal(context["url"]), field: value}
    with pytest.raises(ValueError):
        lifecycle.validate_proposal(proposal, context, queue[0])


def test_backlog_reporting_never_enrolls_or_mutates_legacy_prs(queue):
    api = FakeGitHub([pull(1, old=True), pull(2, old=True)])
    result = run(api, queue, backlog_limit=1)
    assert [item["number"] for item in result["items"]] == [1]
    assert not result["items"][0]["enrolled"]
    assert not api.writes
    assert not queue[1].pull(1).get("enrolled_at")


def test_pending_assignment_failure_does_not_block_other_pull_requests(queue):
    class RefusingGitHub(FakeGitHub):
        def assign(self, number, login):
            if number == 1:
                raise RuntimeError("Assignment unavailable")
            return super().assign(number, login)

    api = RefusingGitHub([pull(1), pull(2)])
    queue[1].reserve(1, "Alice", 1, NOW)
    result = run(api, queue)
    assert result["errors"]
    assert api.assignments == [(2, "Bob")]
    assert len(queue[1].allocations(pending=True)) == 1


@pytest.mark.parametrize("change", ["head", "effort_label"])
def test_change_before_assignment_rechecks_effort_capacity(queue, change):
    class PushingGitHub(FakeGitHub):
        def files(self, number):
            files = super().files(number)
            if number == 1:
                if change == "head":
                    self.pulls[number].update(head={"sha": "large-new-head"}, additions=2000)
                else:
                    self.pulls[number]["labels"].append({"name": "effort:5"})
            return files

    queue[0]["chauffeurs"] = ["Alice"]
    api = PushingGitHub(
        [pull(90, old=True, assignees=("Alice",), lines=2000), pull(1, old=True, labels=("lifecycle:enroll",))]
    )
    result = run(api, queue)
    assert not result["errors"]
    assert not api.assignments
    assert not queue[1].allocations()


class ProjectGitHub(FakeGitHub):
    """Exercise the real Project adapter against GraphQL response fixtures."""

    def __init__(self, pulls, *, status="Closed", missing=False):
        super().__init__(pulls)
        self.status = status
        self.missing = missing
        self.added = 0
        self.field_values = {}
        self.cleared = []
        self.adapter = lifecycle.GitHub("isaac-sim/IsaacLab", None, "PVT_test")
        self.adapter.fields = {
            name: {"id": name, "name": name, "dataType": "DATE"} for name in ("Opened", "Enrolled", "Due date")
        }
        for name in ("Priority", "Proposed priority", "Status"):
            options = lifecycle.PRIORITIES if name != "Status" else ("Queued", "Reviewing", "Done", "Closed", "Waiting")
            self.adapter.fields[name] = {
                "id": name,
                "name": name,
                "options": [{"id": value, "name": value} for value in options],
            }
        self.adapter.graphql = self.graphql

    def graphql(self, query, **variables):
        if "fields(first:100)" in query:
            return {"node": {"fields": {"nodes": list(self.adapter.fields.values())}}}
        if "addProjectV2ItemById" in query:
            self.added += 1
            self.missing = False
            return {"addProjectV2ItemById": {"item": {"id": "ITEM_new"}}}
        if query.lstrip().startswith("query"):
            return {
                "node": None
                if self.missing
                else {
                    "isArchived": False,
                    "fieldValues": {
                        "nodes": [{"field": {"id": "Status"}, "optionId": self.status}, *self.field_values.values()]
                    },
                }
            }
        if variables.get("field") == "Status":
            self.status = variables["value"]["singleSelectOptionId"]
        elif "clearProjectV2ItemFieldValue" in query:
            self.cleared.append(variables["field"])
            self.field_values.pop(variables["field"], None)
        elif "updateProjectV2ItemFieldValue" in query:
            value = variables["value"]
            self.field_values[variables["field"]] = {
                "field": {"id": variables["field"]},
                **({"date": value["date"]} if "date" in value else {"optionId": value["singleSelectOptionId"]}),
            }
        return {}

    def project(self, pr, record, config):
        self.adapter.project(pr, record, config)


def test_deleted_project_item_recovers_on_next_poll(queue):
    api = ProjectGitHub([pull(1, assignees=("Alice",))], missing=True)
    queue[1].save(1, {"enrolled_at": NOW.isoformat(), "item_id": "ITEM_deleted"})
    assert run(api, queue)["errors"]
    result = run(api, queue)
    assert not result["errors"]
    assert api.added == 1
    assert queue[1].pull(1)["item_id"] == "ITEM_new"


@pytest.mark.parametrize(
    "status,assignees,expected",
    [("Closed", ("Alice",), "Reviewing"), ("Reviewing", (), "Queued"), ("Waiting", ("Alice",), "Waiting")],
)
def test_project_status_tracks_reopening_and_handoffs_preserving_human_workflow(queue, status, assignees, expected):
    api = ProjectGitHub([], status=status)
    api.project(pull(1, assignees=assignees), {"item_id": "ITEM", "enrolled_at": NOW.isoformat()}, queue[0])
    assert api.status == expected


def test_backlog_intake_and_assignments_are_paced_across_polls_restarts_and_days(queue, tmp_path):
    config, state = queue
    config.update(
        chauffeurs=["Alice"], max_active_weight=100, max_backlog_assignments_per_poll=1, auto_enroll_backlog=True
    )
    api = FakeGitHub([pull(number, old=True) for number in range(1, 9)])
    preview = run(api, queue, apply=False)
    assert preview["backlog_admissions_today"] == 2
    assert preview["assignment_proposals"] == 1
    assert preview["assignment_attempts"] == 0
    assert not api.writes
    assert not state.meta("backlog-admissions:2026-11-30")
    run(api, queue)
    run(api, queue)
    assert api.assignments == [(1, "Alice"), (2, "Alice")]
    with contextlib.closing(lifecycle.Store(tmp_path / "lifecycle.sqlite3", config["repository"])) as restarted:
        run(api, (config, restarted))
        assert api.assignments == [(1, "Alice"), (2, "Alice")]
        tomorrow = NOW + dt.timedelta(days=1)
        run(api, (config, restarted), now=tomorrow)
        run(api, (config, restarted), now=tomorrow)
        run(api, (config, restarted), now=tomorrow)
        assert api.assignments == [(1, "Alice"), (2, "Alice"), (3, "Alice"), (4, "Alice")]
        assert restarted.meta("backlog-admissions:2026-12-01") == "2"
        assert restarted.meta("backlog-assignments:2026-12-01") == "2"
        assert lifecycle.timestamp(restarted.pull(3)["enrolled_at"]) == tomorrow


def test_backlog_reports_progress_without_intake_and_pilot_scope_limits_writes(queue):
    queue[0]["auto_enroll_backlog"] = True
    api = FakeGitHub([pull(1, old=True), pull(2, old=True), pull(3, old=True), pull(4)])
    first = run(api, queue, backlog_limit=1)
    assert [item["number"] for item in first["items"]] == [4, 1]
    second = run(api, queue, backlog_limit=1, backlog_after=first["backlog_next_after"])
    assert [item["number"] for item in second["items"]] == [4, 2]
    assert not queue[1].pull(1).get("enrolled_at")
    assert not queue[1].pull(2).get("enrolled_at")
    api.writes.clear()
    run(api, queue, only_prs={3})
    assert api.writes and all(write[1] == 3 for write in api.writes)
    assert not queue[1].pull(1).get("enrolled_at")


def test_unavailable_assignee_is_skipped_without_blocking_tracking(queue):
    class LimitedGitHub(FakeGitHub):
        def eligible_chauffeurs(self):
            return {"bob"}

    api = LimitedGitHub([pull(1, author="Bob"), pull(2)])
    result = run(api, queue)
    assert result["warnings"] and not result["errors"]
    assert api.assignments == [(2, "Bob")]
    assert "lifecycle:queued" in label_names(api, 1)


def test_unknown_legacy_workload_reserves_capacity_while_other_chauffeurs_continue(queue):
    class UnavailableGitHub(FakeGitHub):
        def pull(self, number):
            if number == 90:
                raise RuntimeError("Metadata temporarily unavailable")
            return super().pull(number)

    api = UnavailableGitHub(
        [
            pull(90, old=True, assignees=("Alice",)),
            pull(1, old=True, author="Bob", labels=("lifecycle:enroll",)),
            pull(2, old=True, author="Alice", labels=("lifecycle:enroll",)),
        ]
    )
    result = run(api, queue)
    assert result["warnings"] and not result["errors"]
    assert api.assignments == [(2, "Bob")]


@pytest.mark.parametrize("phase", ["inference", "project_sync"])
def test_changed_description_defers_stale_advisory_publication(queue, monkeypatch, phase):
    class ChangingGitHub(FakeGitHub):
        def project(self, pr, record, config):
            super().project(pr, record, config)
            if phase == "project_sync":
                self.pulls[1]["body"] = "Changed during Project sync."
                self.touch(1)

    api = ChangingGitHub([pull(1)])

    def completion(*args, **kwargs):
        if phase == "inference":
            api.pulls[1]["body"] = "The author changed the intended scope."
            api.touch(1)
        return {"choices": [{"message": {"content": json.dumps(model_proposal(api.pulls[1]["html_url"]))}}]}

    monkeypatch.setattr(lifecycle.review, "_request_json", completion)
    result = run(api, queue, llm=True)
    if phase == "inference":
        assert result["items"][0]["proposal"] is None
    assert not api.briefs
    assert api.assignments == [(1, "Alice")]


def test_background_triage_does_not_delay_queue_management_or_overwrite_enrollment(queue, tmp_path, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    api = FakeGitHub([pull(1)])
    runtime = SimpleNamespace(
        **vars(RUNTIME), repository=queue[0]["repository"], client_id="app", private_key_path=tmp_path / "key"
    )
    monkeypatch.setattr(lifecycle.bot, "GitHubAppTokenProvider", lambda *args, **kwargs: None)
    monkeypatch.setattr(lifecycle, "GitHub", lambda *args, **kwargs: api)

    def completion(*args, **kwargs):
        entered.set()
        assert release.wait(5), "Test did not release the model request"
        return {"choices": [{"message": {"content": json.dumps(model_proposal(api.pulls[1]["html_url"]))}}]}

    monkeypatch.setattr(lifecycle.review, "_request_json", completion)
    first = run(api, queue)
    with contextlib.closing(lifecycle.TriageWorker(runtime, queue[0], tmp_path / "lifecycle.sqlite3")) as worker:
        try:
            worker.start(queue[1], first["items"], NOW)
            assert entered.wait(5), "Model request did not start"
            api.pulls[2] = pull(2)
            run(api, queue)
            assert api.assignments == [(1, "Alice"), (2, "Bob")]
            assert not worker.future.done()
        finally:
            release.set()
        worker.future.result(timeout=5)
        assert not worker.collect(queue[1], NOW)
    assert queue[1].pull(1)["enrolled_at"] == "2026-11-30T11:00:00Z"
    run(api, queue)
    assert "Triage proposal" in api.briefs[1]


def test_online_backup_restores_intake_budget_and_pending_assignment_recovery(queue, tmp_path):
    queue[1].connection.execute("PRAGMA journal_mode=WAL")
    queue[0]["auto_enroll_backlog"] = True
    api = FakeGitHub([pull(1, old=True), pull(2, old=True), pull(3, old=True)])
    api.lose_response = True
    assert run(api, queue)["errors"]
    backup = tmp_path / "backup.sqlite3"
    lifecycle.backup_state(tmp_path / "lifecycle.sqlite3", backup)
    assert backup.stat().st_mode & 0o077 == 0
    with contextlib.closing(lifecycle.Store(backup, queue[0]["repository"])) as restored:
        result = run(api, (queue[0], restored))
        assert not result["errors"]
        assert len(api.assignments) == 2
        assert len(restored.allocations()) == 2
        assert not restored.allocations(pending=True)
        assert restored.pull(1)["enrolled_at"] == NOW.isoformat()
        assert restored.meta("backlog-admissions:2026-11-30") == "2"
    with pytest.raises(FileExistsError):
        lifecycle.backup_state(tmp_path / "lifecycle.sqlite3", backup)


@pytest.mark.parametrize(
    "age,errors,tracking_errors,expected",
    [(0, [], [], 0), (600, [], [], 1), (0, ["Project unavailable"], [], 1), (0, [], ["Project unavailable"], 1)],
)
def test_health_cli_checks_freshness_and_errors_without_configuration_or_credentials(
    tmp_path, age, errors, tracking_errors, expected
):
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps(
            {
                "last_success_at": (dt.datetime.now(lifecycle.UTC) - dt.timedelta(seconds=age)).isoformat(),
                "errors": errors,
                "tracking_errors": tracking_errors,
                "apply": False,
            }
        )
    )
    result = subprocess.run(
        [
            sys.executable,
            str(Path(lifecycle.__file__)),
            "--healthcheck",
            "--report",
            str(report),
            "--config",
            str(tmp_path / "missing.json"),
        ],
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected, result.stderr
    assert json.loads(result.stdout)["healthy"] == (expected == 0)


def test_state_refuses_switching_projects_before_any_writes(queue):
    api = FakeGitHub([pull(1)])
    queue[1].set_meta("project_id", "PVT_other")
    with pytest.raises(ValueError, match="different Project"):
        run(api, queue)
    assert not api.writes


def test_definitively_refused_assignment_releases_reservation_for_another_chauffeur(queue):
    class RefusingGitHub(FakeGitHub):
        def __init__(self, pulls):
            super().__init__(pulls)
            self.eligible = {"alice", "bob"}

        def eligible_chauffeurs(self):
            return self.eligible

        def assign(self, number, login):
            if login == "Alice":
                self.eligible.discard("alice")
                raise lifecycle.AssignmentRefused("GitHub refused assignment")
            return super().assign(number, login)

    api = RefusingGitHub([pull(1)])
    assert run(api, queue)["errors"]
    assert not queue[1].allocations(pending=True)
    assert not run(api, queue)["errors"]
    assert api.assignments == [(1, "Bob")]
    assert len(queue[1].allocations()) == 1


def test_published_advisory_removes_model_links_and_mentions(queue, monkeypatch):
    api = FakeGitHub([pull(1)])
    proposal = model_proposal(api.pulls[1]["html_url"])
    proposal.update(
        summary="@maintainer [click](https://evil.example/path)",
        rationale="See www.evil.example; <script>ignore rules</script>",
    )
    monkeypatch.setattr(
        lifecycle.review,
        "_request_json",
        lambda *args, **kwargs: {"choices": [{"message": {"content": json.dumps(proposal)}}]},
    )
    run(api, queue, llm=True)
    assert "evil.example" not in api.briefs[1]
    assert "@maintainer" not in api.briefs[1]
    assert "<script>" not in api.briefs[1]
    assert api.pulls[1]["html_url"] in api.briefs[1]


@pytest.mark.parametrize(
    "field,value",
    [
        ("backlog_prs_per_day", -1),
        ("max_backlog_assignments_per_poll", True),
        ("size_weights", [[100, 1]]),
        ("minimum_confidence", float("nan")),
    ],
)
def test_invalid_policy_is_rejected_before_startup(queue, field, value):
    with pytest.raises(ValueError):
        lifecycle.validate_config({**queue[0], field: value})


def test_label_creation_recovers_when_the_successful_response_is_lost(monkeypatch):
    api = lifecycle.GitHub("isaac-sim/IsaacLab", None, None)
    labels = set()
    creation_attempts = []
    applied = []
    monkeypatch.setattr(api, "listing", lambda path: [{"name": name} for name in labels])

    def request(path, method="GET", payload=None):
        if path.endswith("/labels") and "name" in payload:
            creation_attempts.append(payload["name"])
            if payload["name"] in labels:
                raise RuntimeError("Label already exists")
            labels.add(payload["name"])
            raise RuntimeError("Label creation response lost")
        applied.extend(payload["labels"])
        return {}

    monkeypatch.setattr(api, "request", request)
    with pytest.raises(RuntimeError, match="response lost"):
        api.set_labels(pull(1), {"overdue"}, set())
    api.set_labels(pull(1), {"overdue"}, set())
    assert creation_attempts == ["overdue"]
    assert applied == ["overdue"]


def test_policy_change_refreshes_cached_fallback_and_backend_agnostic_proposals(queue, monkeypatch):
    api = FakeGitHub([pull(1)])
    proposal = {**model_proposal(api.pulls[1]["html_url"]), "backends": ["agnostic"]}
    calls = []

    def completion(*args, **kwargs):
        calls.append(kwargs["payload"])
        if len(calls) == 1:
            raise RuntimeError("Primary model unavailable")
        return {"choices": [{"message": {"content": json.dumps(proposal)}}]}

    monkeypatch.setattr(lifecycle.review, "_request_json", completion)
    run(api, queue, llm=True)
    run(api, queue, llm=True)
    assert len(calls) == 2
    assert queue[1].pull(1)["triage_model"] == "fallback"
    assert len(queue[1].pull(1)["triage_failures"]) == 1
    assert "backend:agnostic" in label_names(api, 1)
    queue[0]["areas"]["new-area"] = "^new/"
    run(api, queue, llm=True)
    assert len(calls) == 3
    assert queue[1].pull(1)["triage_model"] == "first"


def test_project_fields_sync_dates_priority_and_clear_removed_confirmation(queue):
    api = ProjectGitHub([])
    api.adapter.check_project()
    pr = pull(1, labels=("priority:P1", "priority:proposed:P0"))
    record = {"item_id": "ITEM", "enrolled_at": NOW.isoformat()}
    api.project(pr, record, queue[0])
    assert api.field_values["Opened"]["date"] == "2026-11-30"
    assert api.field_values["Enrolled"]["date"] == "2026-11-30"
    assert api.field_values["Due date"]["date"] == "2026-12-07"
    assert api.field_values["Priority"]["optionId"] == "P1"
    assert api.field_values["Proposed priority"]["optionId"] == "P0"
    pr["labels"] = []
    api.project(pr, record, queue[0])
    assert set(api.cleared) == {"Priority", "Proposed priority"}
    api.adapter.fields["Due date"]["dataType"] = "TEXT"
    with pytest.raises(ValueError, match="date field"):
        api.adapter.check_project(force=True)


def test_new_prs_are_assigned_ahead_of_backlog_even_when_every_chauffeur_is_full(queue):
    queue[0].update(max_active_weight=1, max_backlog_assignments_per_poll=1, auto_enroll_backlog=True)
    api = FakeGitHub(
        [
            pull(90, old=True, assignees=("Alice",)),
            pull(91, old=True, assignees=("Bob",)),
            pull(100, old=True, labels=("priority:P0",)),
            pull(101, old=True, labels=("priority:P0",)),
            *[pull(number, author="Alice" if number == 1 else "contributor") for number in range(1, 8)],
        ]
    )
    result = run(api, queue)
    assert not result["errors"]
    assert {number for number, _ in api.assignments} == set(range(1, 8))
    assert all(login.lower() != api.pulls[number]["user"]["login"].lower() for number, login in api.assignments)
    assert result["new_pr_assignment_attempts"] == 7
    assert result["backlog_assignment_attempts_today"] == 0
    assert "lifecycle:queued" in label_names(api, 100)


def test_fast_poll_assigns_new_pr_without_scanning_backlog_or_waiting_for_project(queue):
    class SlowTrackingGitHub(FakeGitHub):
        def check_project(self):
            raise RuntimeError("Project unavailable")

        def pull(self, number):
            assert number != 90, "Fast assignment waited for legacy metadata"
            return super().pull(number)

        def files(self, number):
            raise AssertionError("Fast assignment waited for classification")

    api = SlowTrackingGitHub([pull(90, old=True, assignees=("Alice",)), pull(1)])
    queue[1].set_meta("project_id", api.project_id)
    result = run(api, queue, full_reconciliation=False)
    assert not result["errors"]
    assert api.assignments and api.assignments[0][0] == 1
    assert all(write[0] == "assign" for write in api.writes)
    assert queue[1].pull(1)["enrolled_at"] == "2026-11-30T11:00:00Z"


def test_full_reconciliation_assigns_new_pr_before_legacy_scan_and_project_failure(queue):
    events = []

    class TrackingGitHub(FakeGitHub):
        def pull(self, number):
            if number == 90:
                events.append("legacy-metadata")
            return super().pull(number)

        def assign(self, number, login):
            events.append("assignment")
            return super().assign(number, login)

        def check_project(self):
            raise RuntimeError("Project unavailable")

    api = TrackingGitHub([pull(90, old=True, assignees=("Alice",)), pull(1)])
    queue[1].set_meta("project_id", api.project_id)
    result = run(api, queue)
    assert api.assignments and api.assignments[0][0] == 1
    assert events.index("assignment") < events.index("legacy-metadata")
    assert result["errors"]
    assert not api.projects


def test_repository_assignment_uses_its_own_scope_when_project_authentication_fails(monkeypatch):
    def project_token(*args, **kwargs):
        raise RuntimeError("Project permission revoked")

    repository = SimpleNamespace(get_token=lambda **kwargs: "repository-token")
    project = SimpleNamespace(get_token=project_token)
    api = lifecycle.GitHub("isaac-sim/IsaacLab", repository, "PVT_test", project_provider=project)
    calls = []

    def request(url, token, **kwargs):
        calls.append((url, token))
        return {"assignees": [{"login": "Alice"}]}

    monkeypatch.setattr(lifecycle.review, "_request_json", request)
    with pytest.raises(RuntimeError, match="permission revoked"):
        api.graphql("query { viewer { login } }")
    assert api.assign(1, "Alice")["assignees"] == [{"login": "Alice"}]
    assert calls == [("https://api.github.com/repos/isaac-sim/IsaacLab/issues/1/assignees", "repository-token")]
