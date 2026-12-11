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
import urllib.error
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
        "requested_reviewers": [],
        "requested_teams": [],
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
        self.root = "/repos/isaac-sim/IsaacLab"
        self.review_requests = []
        self.reviews = {}

    participants = lifecycle.GitHub.participants

    def listing(self, path):
        number = int(path.split("/")[-2])
        return copy.deepcopy(self.reviews.get(number, []))

    def request(self, path, method="GET", payload=None):
        number = int(path.split("/")[-2])
        pr = self.pulls[number]
        self.review_requests.append((number, method, path, payload))
        if path.endswith("assignees") and method == "DELETE":
            pr["assignees"] = [item for item in pr["assignees"] if item["login"] not in payload["assignees"]]
        else:
            raise AssertionError((path, method))
        return copy.deepcopy(pr)

    def graphql(self, query, **variables):
        assert "requestReviewsByLogin" in query and variables["write"] and not variables["use_project_token"]
        pr = next(pr for pr in self.pulls.values() if pr["node_id"] == variables["pull"])
        self.review_requests.append((pr["number"], "POST", "graphql", variables))
        reviewers = {r["login"] for r in pr["requested_reviewers"]} if "union:true" in query else set()
        pr["requested_reviewers"] = [{"login": login} for login in sorted(reviewers | set(variables["reviewers"]))]
        return {"requestReviewsByLogin": {"pullRequest": {"id": pr["node_id"]}}}

    def check_project(self):
        pass

    def refresh_project_items(self, records):
        pass

    def refresh_week_view(self, now):
        pass

    def priority(self, pr, record):
        if pr["number"] in self.projects:
            return self.projects[pr["number"]]["priority"]
        return record.get("priority") if record.get("priority_initialized") else lifecycle.seed_priority(pr)

    def open_pulls(self):
        return [copy.deepcopy(pr) for pr in self.pulls.values() if pr["state"] == "open"]

    def eligible_chauffeurs(self, roster=()):
        return {"alice", "bob"}

    def pull(self, number):
        return copy.deepcopy(self.pulls[number])

    def files(self, number):
        return [{"filename": "source/isaaclab_newton/isaaclab_newton/sensors/contact.py"}]

    def workflow_facts(self, pulls):
        return {
            pr["number"]: {
                "head": pr["head"]["sha"],
                "draft": pr["draft"],
                "review_decision": "REVIEW_REQUIRED",
                "merge_state": "BLOCKED",
                "mergeable": "MERGEABLE",
                "checks": "PENDING",
                **self.pulls[pr["number"]].get("workflow", {}),
            }
            for pr in pulls
        }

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
        pr["labels"] = copy.deepcopy(self.pulls[pr["number"]]["labels"])
        self.touch(pr["number"])

    def brief(self, pr, body):
        self.writes.append(("brief", pr["number"]))
        self.briefs[pr["number"]] = body
        self.touch(pr["number"])

    def project(self, pr, record, config):
        self.writes.append(("project", pr["number"]))
        record.setdefault("item_id", f"ITEM_{pr['number']}")
        record.setdefault("priority", lifecycle.seed_priority(pr))
        record["priority_initialized"] = True
        self.projects[pr["number"]] = {
            "state": pr["state"],
            "enrolled_at": record.get("enrolled_at"),
            "deadline_at": record.get("deadline_at"),
            "priority": record["priority"],
        }


@pytest.fixture
def queue(tmp_path):
    config = json.loads(Path(__file__).with_name("lifecycle.json").read_text())
    config["chauffeurs"] = ["Alice", "Bob"]
    config["auto_enroll_backlog"] = False
    config["backlog_prs_per_day"] = 2
    config["max_backlog_assignments_per_poll"] = 100
    config["max_work_priority"] = "P3"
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


def test_only_shepherd_is_requested_and_human_reviewers_survive_pushes_completion_and_handoffs(queue):
    api = ProjectGitHub([pull(1, author="Dave", assignees=("Alice", "Bob"))])
    api.pulls[1]["requested_reviewers"] = [{"login": "Carol"}, {"login": "Eve"}]
    api.pulls[1]["requested_teams"] = [{"slug": "isaac-lab-core-team"}]
    assert not run(api, queue)["errors"]
    assert api.pulls[1]["assignees"] == [{"login": "Alice"}]
    assert api.field_values["Dedicated reviewers"]["text"] == "Alice, Carol, Eve"
    assert {r["login"] for r in api.pulls[1]["requested_reviewers"]} == {"Alice", "Carol", "Eve"}
    assert api.pulls[1]["requested_teams"] == [{"slug": "isaac-lab-core-team"}]
    requests = [call for call in api.review_requests if call[2] == "graphql"]
    assert len(requests) == 1 and requests[0][3]["reviewers"] == ["Alice"]
    assert api.review_requests[0][1] == "POST"
    assert next(i for i, call in enumerate(api.review_requests) if call[2].endswith("assignees")) > 0
    api.pulls[1]["requested_reviewers"].append({"login": "Frank"})
    assert not run(api, queue)["errors"]
    assert api.field_values["Dedicated reviewers"]["text"] == "Alice, Carol, Eve, Frank"
    api.reviews[1] = [{"user": {"login": login, "type": "User"}, "state": "APPROVED"} for login in ("Alice", "Carol")]
    api.pulls[1]["requested_reviewers"] = [{"login": "Eve"}, {"login": "Frank"}]
    calls = len(api.review_requests)
    assert not run(api, queue)["errors"]
    api.pulls[1]["head"]["sha"] = "next-head"
    assert not run(api, queue)["errors"]
    assert len(api.review_requests) == calls
    assert api.field_values["Dedicated reviewers"]["text"] == "Alice, Carol, Eve, Frank"
    api.pulls[1]["assignees"] = [{"login": "Erin"}]
    assert not run(api, queue)["errors"]
    assert api.field_values["Dedicated reviewers"]["text"] == "Erin, Carol, Eve, Frank"
    assert {r["login"] for r in api.pulls[1]["requested_reviewers"]} == {"Erin", "Eve", "Frank"}
    api.pulls[1]["draft"] = True
    calls = len(api.review_requests)
    assert not run(api, queue)["errors"]
    assert "Dedicated reviewers" not in api.field_values and len(api.review_requests) == calls


def test_shepherd_chooses_additional_reviewers_and_existing_change_requests_are_preserved(queue):
    api = FakeGitHub([pull(1, assignees=("Alice", "Bob"))])
    api.pulls[1]["requested_reviewers"] = [{"login": "Eve"}, {"login": "Specialist"}]
    api.reviews[1] = [{"user": {"login": "Eve", "type": "User"}, "state": "CHANGES_REQUESTED"}]
    assert not run(api, queue)["errors"]
    assert {r["login"] for r in api.pulls[1]["requested_reviewers"]} == {"Alice", "Eve", "Specialist"}
    assert api.reviews[1][0]["state"] == "CHANGES_REQUESTED"
    api.pulls[99] = pull(99, old=True)
    api.pulls[99]["requested_reviewers"] = [{"login": "ManualReviewer"}]
    calls = len(api.review_requests)
    assert not run(api, queue)["errors"]
    assert not api.pulls[99]["assignees"]
    assert api.pulls[99]["requested_reviewers"] == [{"login": "ManualReviewer"}]
    assert len(api.review_requests) == calls


def test_author_assignee_is_replaced_by_a_non_author_shepherd_without_selecting_a_second_reviewer(queue):
    api = ProjectGitHub([pull(1, author="Alice", assignees=("Alice",))])
    assert not run(api, queue)["errors"]
    assert api.pulls[1]["assignees"] == [{"login": "Bob"}]
    assert api.field_values["Dedicated reviewers"]["text"] == "Bob"
    assert {item["login"] for item in api.pulls[1]["requested_reviewers"]} == {"Bob"}
    calls = len(api.review_requests)
    assert not run(api, queue)["errors"]
    assert len(api.review_requests) == calls and api.assignments == [(1, "Bob")]


def test_lost_review_request_response_preserves_assignees_and_retries_without_duplicate_notifications(queue):
    class LostResponse(FakeGitHub):
        lose_review_response = True

        def graphql(self, query, **variables):
            response = super().graphql(query, **variables)
            if self.lose_review_response:
                self.lose_review_response = False
                raise RuntimeError("Review request response lost")
            return response

    api = LostResponse([pull(1, assignees=("Alice", "Bob"))])
    api.pulls[1]["requested_reviewers"] = [{"login": "Unrelated"}]
    assert any("response lost" in error for error in run(api, queue)["errors"])
    assert api.pulls[1]["assignees"] == [{"login": "Alice"}, {"login": "Bob"}]
    assert {item["login"] for item in api.pulls[1]["requested_reviewers"]} == {"Alice", "Unrelated"}
    calls = len(api.review_requests)
    assert not run(api, queue)["errors"]
    assert len(api.review_requests) == calls
    assert not run(api, queue, now=NOW + dt.timedelta(minutes=6))["errors"]
    assert api.pulls[1]["assignees"] == [{"login": "Alice"}]
    assert len([call for call in api.review_requests if call[1] == "POST"]) == 1


def test_tracking_requests_can_service_new_pr_assignments_without_recursing_or_assigning_twice(queue, monkeypatch):
    api = lifecycle.GitHub("isaac-sim/IsaacLab", SimpleNamespace(get_token=lambda **kwargs: "app-token"), "PVT_test")
    queue[1].set_meta("project_id", api.project_id)
    pr = pull(1)
    assignments = []
    polls = []

    def listing(path, token, **kwargs):
        if path.endswith("assignees"):
            return [{"login": "Alice"}, {"login": "Bob"}]
        return [copy.deepcopy(pr)]

    def request(path, token, method="GET", payload=None, **kwargs):
        if method == "POST":
            assignments.append(payload["assignees"])
            pr["assignees"] = [{"login": login} for login in payload["assignees"]]
        return copy.deepcopy(pr)

    monkeypatch.setattr(lifecycle.review, "_github_paginate", listing)
    monkeypatch.setattr(lifecycle.review, "_github_json", request)
    monkeypatch.setattr(
        lifecycle.review, "_request_json", lambda *args, **kwargs: {"data": {"viewer": {"login": "bot"}}}
    )

    def poll():
        polls.append(run(api, queue, full_reconciliation=False))

    api.assignment_poll = poll
    assert api.graphql("query { viewer { login } }") == {"viewer": {"login": "bot"}}
    assert api.graphql("query { viewer { login } }") == {"viewer": {"login": "bot"}}
    assert len(polls) == 2 and all(not result["errors"] for result in polls)
    assert assignments == [["Alice"]]
    assert not queue[1].allocations(pending=True)


def test_controlled_backlog_admission_persistent_deadline_and_closure(queue):
    api = FakeGitHub([pull(1, old=True), pull(2)])
    first = run(api, queue)
    assert not first["errors"]
    assert api.assignments == [(2, "Alice")]
    assert not queue[1].pull(1).get("enrolled_at")
    assert api.projects[1]["deadline_at"] == "2026-10-08T12:00:00+00:00"

    api.pulls[1]["labels"].append({"name": "lifecycle:enroll"})
    admission = NOW + dt.timedelta(days=1)
    run(api, queue, now=admission)
    assert api.assignments[-1] == (1, "Bob")
    assert lifecycle.timestamp(queue[1].pull(1)["enrolled_at"]) == admission
    assert "overdue" in label_names(api, 1)
    run(api, queue, now=admission + dt.timedelta(days=7))
    assert "overdue" in label_names(api, 1)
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


def test_drafts_are_tracked_without_assignments_reviews_or_triage_and_assign_when_ready(queue, monkeypatch):
    class DraftGitHub(ProjectGitHub):
        def open_pulls(self):
            prs = super().open_pulls()
            for pr in prs:
                if pr["draft"]:
                    for key in ("additions", "deletions", "changed_files"):
                        pr.pop(key)
            return prs

        def files(self, number):
            assert not self.pulls[number]["draft"], "Draft tracking fetched files for active work"
            return super().files(number)

    monkeypatch.setattr(
        lifecycle.review, "_request_json", lambda *args, **kwargs: pytest.fail("Draft entered model triage")
    )
    pr = pull(1)
    pr["draft"] = True
    api = DraftGitHub([pr])
    first = run(api, queue, llm=True)
    assert not first["errors"]
    assert not api.assignments and not queue[1].allocations() and not api.review_requests
    assert api.status == "Draft" and first["items"][0]["weight"] == 0
    deadline = queue[1].pull(1)["deadline_at"]
    api.pulls[1]["draft"] = False
    ready = run(api, queue, full_reconciliation=False)
    assert not ready["errors"] and api.assignments == [(1, "Alice")]
    assert queue[1].pull(1)["deadline_at"] == deadline
    assert not run(api, queue)["errors"]
    assert not run(api, queue, full_reconciliation=False)["errors"]
    assert api.assignments == [(1, "Alice")] and len(queue[1].allocations()) == 1


def test_assigned_and_pending_drafts_do_not_consume_capacity_or_recent_fair_share(queue):
    queue[0]["max_active_weight"] = 1
    assigned = pull(90, old=True, lines=2000, assignees=("Alice",))
    pending = pull(91, old=True, lines=2000)
    assigned["draft"] = pending["draft"] = True
    api = FakeGitHub([assigned, pending, pull(92, old=True, assignees=("Bob",)), pull(1)])
    allocated = queue[1].reserve(90, "Alice", 5, NOW)
    queue[1].finish(allocated, "assigned")
    queue[1].reserve(91, "Alice", 5, NOW)
    first = run(api, queue, full_reconciliation=False)
    assert not first["errors"] and api.assignments == [(1, "Alice")]
    assert not first["items"][0]["capacity_overflow"]
    api.pulls[1]["draft"] = True
    api.pulls[92]["state"] = "closed"
    api.pulls[2] = pull(2)
    queue[1].set_meta("cursor", "0")
    assert not run(api, queue, full_reconciliation=False)["errors"]
    assert api.assignments[-1] == (2, "Alice")


def test_backlog_drafts_do_not_take_intake_slots_and_keep_pacing_when_ready(queue):
    queue[0].update(auto_enroll_backlog=True, backlog_prs_per_day=1)
    draft = pull(1, old=True, labels=("priority:P0", "lifecycle:enroll"))
    draft["draft"] = True
    api = FakeGitHub([draft, pull(2, old=True, labels=("priority:P1",))])
    assert not run(api, queue)["errors"]
    assert api.assignments == [(2, "Alice")]
    assert not queue[1].pull(1).get("enrolled_at")
    assert queue[1].meta("backlog-admissions:2026-11-30") == "1"
    assert queue[1].meta("backlog-assignments:2026-11-30") == "1"
    api.pulls[1]["draft"] = False
    assert not run(api, queue)["errors"] and len(api.assignments) == 1
    assert not run(api, queue, now=NOW + dt.timedelta(days=1))["errors"]
    assert [number for number, _ in api.assignments] == [2, 1]


@pytest.mark.parametrize("old,draft_read", [(False, 1), (False, 2), (True, 1)])
def test_becoming_draft_before_assignment_cancels_pending_intent(queue, old, draft_read):
    class BecomingDraft(FakeGitHub):
        reads = 0

        def pull(self, number):
            self.reads += 1
            if self.reads >= draft_read:
                self.pulls[number]["draft"] = True
            return super().pull(number)

    queue[0]["auto_enroll_backlog"] = True
    api = BecomingDraft([pull(1, old=old, labels=("priority:P0",))])
    queue[1].reserve(1, "Alice", 1, NOW)
    result = run(api, queue)
    assert not result["errors"]
    assert not api.assignments and not queue[1].allocations(pending=True)
    assert not queue[1].allocations() and not api.review_requests
    assert queue[1].meta("backlog-admissions:2026-11-30") is None


def test_current_round_counts_come_before_effort_and_exclude_earlier_rounds_and_closed_prs(queue):
    queue[0]["max_work_priority"] = "P1"
    for number in (90, 91, 92):
        reservation = queue[1].reserve(number, "Bob", 5, NOW - dt.timedelta(days=1))
        queue[1].finish(reservation, "assigned")
    api = FakeGitHub(
        [
            *(pull(number, assignees=("Alice",)) for number in (80, 81, 82)),
            pull(83, lines=2000, assignees=("Bob",)),
            pull(1),
        ]
    )
    result = run(api, queue, full_reconciliation=False)
    assert not result["errors"]
    assert api.assignments == [(1, "Bob")]
    api.pulls[1]["state"] = "closed"
    for number in (70, 71, 72):
        api.pulls[number] = pull(number, old=True, assignees=("Bob",))
    api.pulls[2] = pull(2)
    assert not run(api, queue, full_reconciliation=False)["errors"]
    assert api.assignments[-1] == (2, "Bob")


def test_legacy_assignments_consume_effort_capacity_but_closed_prs_do_not(queue):
    legacy = [
        pull(number, old=True, assignees=(login,), lines=200)
        for login, numbers in (("Alice", (10, 11, 12)), ("Bob", (20, 21, 22)))
        for number in numbers
    ]
    api = FakeGitHub([*legacy, pull(1, old=True, labels=("lifecycle:enroll",))])
    run(api, queue)
    assert not api.assignments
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
    assert {"bug", "sensors", "newton"} <= label_names(api, 1)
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
    assert {"feature", "docs", "physx", "priority:P0"} <= label_names(api, 1)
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
        self.adapter = lifecycle.GitHub("isaac-sim/IsaacLab", None, "PVT_test")
        self.adapter.fields = {
            "Created": {"id": "Created", "name": "Created", "dataType": "CREATED"},
            "PR author": {"id": "PR author", "name": "PR author", "dataType": "TEXT"},
            "Reviewers": {"id": "Reviewers", "name": "Reviewers", "dataType": "REVIEWERS"},
            "Dedicated reviewers": {"id": "Dedicated reviewers", "name": "Dedicated reviewers", "dataType": "TEXT"},
            "Deadline": {"id": "Deadline", "name": "Deadline", "dataType": "DATE"},
            "Overdue": {
                "id": "Overdue",
                "name": "Overdue",
                "options": [{"id": "OVERDUE", "name": "Overdue", "color": "RED"}],
            },
            "Priority": {
                "id": "Priority",
                "name": "Priority",
                "options": [{"id": name, "name": name} for name in ("P0", "P1", "P2", "P3")],
            },
            "Status": {
                "id": "Status",
                "name": "Status",
                "options": [
                    {"id": value, "name": value}
                    for value in (
                        "Unassigned",
                        "Draft",
                        "Requested change",
                        "CI failure",
                        "Pending reviews",
                        "CI running",
                        "Merge conflict",
                        "Checking",
                        "Merge blocked",
                        "Blocked",
                        "Ready to merge",
                        "Merged",
                        "Closed",
                    )
                ],
            },
        }
        self.adapter.graphql = self.graphql

    def graphql(self, query, **variables):
        if "requestReviewsByLogin" in query:
            return super().graphql(query, **variables)
        if "fields(first:100)" in query:
            assert variables.get("write") is True, "Workflow settings require the Project write grant"
            return {
                "node": {
                    "fields": {"nodes": list(self.adapter.fields.values())},
                    "workflows": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                }
            }
        if "addProjectV2ItemById" in query:
            self.added += 1
            self.missing = False
            return {"addProjectV2ItemById": {"item": {"id": "ITEM_new"}}}
        if "nodes(ids:$ids)" in query:
            return {"nodes": [self.graphql("query item", id=id_)["node"] for id_ in variables["ids"]]}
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
            self.field_values.pop(variables["field"], None)
        elif "updateProjectV2ItemFieldValue" in query:
            value = variables["value"]
            self.field_values[variables["field"]] = {
                "field": {"id": variables["field"]},
                **(
                    {"text": value["text"]}
                    if "text" in value
                    else {"date": value["date"]}
                    if "date" in value
                    else {"optionId": value["singleSelectOptionId"]}
                ),
            }
        return {}

    def project(self, pr, record, config):
        self.adapter.project(pr, record, config)

    def refresh_project_items(self, records):
        self.adapter.refresh_project_items(records)

    def priority(self, pr, record):
        return self.adapter.priority(pr, record)


def test_deleted_project_item_recovers_on_next_poll(queue):
    api = ProjectGitHub([pull(1, assignees=("Alice",))], missing=True)
    queue[1].save(
        1, {"enrolled_at": NOW.isoformat(), "item_id": "ITEM_deleted", "priority": "P0", "priority_initialized": True}
    )
    assert run(api, queue)["errors"]
    result = run(api, queue)
    assert not result["errors"]
    assert api.added == 1
    assert queue[1].pull(1)["item_id"] == "ITEM_new"
    assert api.field_values["Priority"]["optionId"] == "P0"


def test_overdue_flag_preserves_stage_and_deadline_and_clears_on_resolution(queue):
    api = ProjectGitHub([pull(1, assignees=("Alice",))])
    assert not run(api, queue)["errors"]
    deadline = queue[1].pull(1)["deadline_at"]
    due = lifecycle.timestamp(deadline)
    assert not run(api, queue, now=due)["errors"]
    assert "Overdue" not in api.field_values
    result = run(api, queue, now=due + dt.timedelta(seconds=1))
    assert not result["errors"]
    assert api.field_values["Overdue"]["optionId"] == "OVERDUE"
    assert api.status == "Pending reviews" and result["items"][0]["overdue"]
    assert "overdue" in label_names(api, 1)
    api.pulls[1]["head"]["sha"] = "new-head"
    api.pulls[1]["assignees"] = [{"login": "Bob"}]
    api.pulls[1]["workflow"] = {"checks": "FAILURE"}
    assert not run(api, queue, now=due + dt.timedelta(hours=1))["errors"]
    assert api.status == "Pending reviews" and api.field_values["Overdue"]["optionId"] == "OVERDUE"
    assert queue[1].pull(1)["deadline_at"] == deadline
    api.pulls[1].update(state="closed", merged_at=None)
    assert not run(api, queue, now=due + dt.timedelta(hours=2))["errors"]
    assert api.status == "Closed" and "Overdue" not in api.field_values
    assert "overdue" not in label_names(api, 1)
    api.pulls[1].update(state="open", merged_at=None)
    assert not run(api, queue, now=due + dt.timedelta(hours=3))["errors"]
    assert api.field_values["Overdue"]["optionId"] == "OVERDUE"
    assert queue[1].pull(1)["deadline_at"] == deadline
    api.pulls[1].update(state="closed", merged_at=(due + dt.timedelta(hours=4)).isoformat())
    assert not run(api, queue, now=due + dt.timedelta(hours=4))["errors"]
    assert api.status == "Merged" and "Overdue" not in api.field_values
    assert "overdue" not in label_names(api, 1)


def test_project_status_ignores_ci_reruns_and_preserves_reviews_readiness_and_manual_block(queue, monkeypatch):
    api = ProjectGitHub([pull(1, assignees=("Alice",))], status="CI failure")
    api.field_values["PR author"] = {"field": {"id": "PR author"}, "text": "incorrect-author"}
    state = queue[1]
    state.save(
        1,
        {"item_id": "ITEM_1", "enrolled_at": NOW.isoformat(), "status": "CI failure", "status_head": "head-1"},
    )
    workflow_facts = api.workflow_facts
    graphql = api.adapter.graphql
    status_writes = []

    def read_workflow(pulls):
        if api.pulls[1].get("workflow") is None:
            raise RuntimeError("Temporary GitHub outage")
        return workflow_facts(pulls)

    def track_writes(query, **variables):
        if variables.get("field") == "Status":
            status_writes.append(variables["value"]["singleSelectOptionId"])
        return graphql(query, **variables)

    monkeypatch.setattr(api, "workflow_facts", read_workflow)
    monkeypatch.setattr(api.adapter, "graphql", track_writes)
    stages = [
        (None, "Merge blocked"),  # Retire a saved CI stage even during an API outage.
        ({}, "Pending reviews"),
        (None, "Pending reviews"),
        ({"checks": "FAILURE"}, "Pending reviews"),
        ({"checks": "PENDING", "merge_state": "UNKNOWN", "mergeable": "UNKNOWN"}, "Pending reviews"),
        ({"review_decision": "CHANGES_REQUESTED", "checks": "FAILURE"}, "Requested change"),
        (None, "Requested change"),
        ({"review_decision": "APPROVED", "checks": "FAILURE"}, "Merge blocked"),
        ({"review_decision": "APPROVED", "checks": "PENDING"}, "Merge blocked"),
        ({"review_decision": "APPROVED", "checks": "FAILURE", "merge_state": "CLEAN"}, "Merge blocked"),
        (None, "Merge blocked"),
        ({"review_decision": "APPROVED", "checks": "SUCCESS", "merge_state": "BLOCKED"}, "Merge blocked"),
        ({"review_decision": "APPROVED", "checks": "SUCCESS", "merge_state": "CLEAN"}, "Ready to merge"),
        (None, "Ready to merge"),
        (
            {"review_decision": "APPROVED", "checks": "SUCCESS", "merge_state": "UNKNOWN", "mergeable": "UNKNOWN"},
            "Ready to merge",
        ),
        ({"review_decision": "APPROVED", "checks": "SUCCESS", "merge_state": "BEHIND"}, "Merge blocked"),
        ({"review_decision": "APPROVED", "checks": "SUCCESS", "merge_state": "CLEAN"}, "Ready to merge"),
        ({"mergeable": "CONFLICTING", "merge_state": "DIRTY"}, "Pending reviews"),
        ({"review_decision": "APPROVED", "mergeable": "CONFLICTING", "merge_state": "DIRTY"}, "Merge conflict"),
        ({"review_decision": "APPROVED", "checks": "SUCCESS", "merge_state": "CLEAN"}, "Ready to merge"),
    ]
    previous = api.status
    for offset, (facts, expected) in enumerate(stages):
        api.pulls[1]["workflow"] = facts
        writes_before = len(status_writes)
        result = run(api, queue, now=NOW + dt.timedelta(minutes=offset))
        assert bool(result["errors"]) == (facts is None)
        assert api.status == expected
        assert result["items"][0]["status"] == expected
        assert status_writes[writes_before:] == ([expected] if expected != previous else [])
        assert api.field_values["PR author"]["text"] == "contributor"
        previous = expected
    # A new commit invalidates old readiness, even if GitHub returns stale green facts.
    api.pulls[1]["head"]["sha"] = "new-head"
    api.pulls[1]["workflow"] = {"head": "head-1", "review_decision": "APPROVED", "checks": "SUCCESS"}
    assert not run(api, queue, now=NOW + dt.timedelta(minutes=20))["errors"]
    assert api.status == "Pending reviews"
    api.pulls[1]["workflow"] = None
    assert run(api, queue, now=NOW + dt.timedelta(minutes=21))["errors"]
    assert api.status == "Pending reviews"
    api.status = "Blocked"  # A shepherd records an external dependency.
    api.pulls[1]["workflow"] = {"review_decision": "APPROVED", "checks": "SUCCESS", "merge_state": "CLEAN"}
    run(api, queue, now=NOW + dt.timedelta(minutes=22))
    assert api.status == "Blocked"
    # A restart preserves a manual hold even when GitHub reports readiness.
    run(api, queue, now=NOW + dt.timedelta(minutes=23))
    assert state.pull(1)["manual_blocked"]
    assert api.status == "Blocked"
    api.status = "Pending reviews"  # The shepherd releases the hold.
    run(api, queue, now=NOW + dt.timedelta(minutes=24))
    assert api.status == "Ready to merge"
    api.pulls[1].update(state="closed", merged_at=NOW.isoformat())
    run(api, queue, now=NOW + dt.timedelta(minutes=25))
    assert api.status == "Merged"
    api.pulls[1].update(state="open", merged_at=None, draft=True)
    run(api, queue, now=NOW + dt.timedelta(minutes=26))
    assert api.status == "Draft"


def test_uncertain_project_status_write_does_not_become_a_permanent_manual_hold(queue, monkeypatch):
    api = ProjectGitHub([pull(1, assignees=("Alice",))])
    api.pulls[1]["workflow"] = {"review_decision": "APPROVED", "checks": "SUCCESS", "merge_state": "BLOCKED"}
    graphql = api.adapter.graphql
    lose_response = True

    def uncertain(query, **variables):
        nonlocal lose_response
        result = graphql(query, **variables)
        if variables.get("field") == "Status" and lose_response:
            lose_response = False
            raise RuntimeError("Status response lost")
        return result

    monkeypatch.setattr(api.adapter, "graphql", uncertain)
    assert run(api, queue)["errors"]
    assert api.status == "Merge blocked"
    api.pulls[1]["workflow"]["merge_state"] = "CLEAN"
    assert not run(api, queue, now=NOW + dt.timedelta(minutes=1))["errors"]
    assert api.status == "Ready to merge"
    assert not queue[1].pull(1).get("manual_blocked")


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


def test_backlog_inventory_can_be_prioritized_without_bulk_assignment_or_resetting_opening_deadlines(queue):
    queue[0].update(max_work_priority="P1", auto_enroll_backlog=True)
    api = FakeGitHub([pull(number, old=True) for number in range(1, 16)])
    run(api, queue, full_reconciliation=False)
    assert not api.projects
    result = run(api, queue)
    assert not result["errors"]
    assert len(api.projects) == 4
    assert not api.assignments
    assert not queue[1].meta("backlog-admissions:2026-11-30")
    assert all(not queue[1].pull(number).get("enrolled_at") for number in api.projects)
    assert all(item["deadline_at"] == "2026-10-08T12:00:00+00:00" for item in api.projects.values())
    for _ in range(3):
        run(api, queue)
    assert len(api.projects) == 15
    api.projects[1]["priority"] = "P1"
    result = run(api, queue)
    assert not result["errors"]
    assert api.assignments == [(1, "Alice")]
    assert result["backlog_admissions_today"] == 1
    assert api.projects[1]["deadline_at"] == "2026-10-08T12:00:00+00:00"
    assert all("overdue" in label_names(api, number) for number in range(2, 16))
    api.pulls[2]["labels"].append({"name": "overdue"})
    api.pulls[2]["state"] = "closed"
    run(api, queue)
    assert api.projects[2]["state"] == "closed"
    assert "overdue" not in label_names(api, 2)
    api.pulls[2]["state"] = "open"
    run(api, queue)
    assert api.projects[2]["state"] == "open" and api.projects[2]["deadline_at"] == "2026-10-08T12:00:00+00:00"
    assert "overdue" in label_names(api, 2)


def test_priority_cutoff_gates_backlog_recovery_and_triage_but_keeps_new_pr_ownership(queue, monkeypatch):
    config, state = queue
    config.update(max_work_priority="P1", auto_enroll_backlog=True, backlog_prs_per_day=10, max_active_weight=100)
    api = FakeGitHub(
        [
            pull(1, old=True, labels=("priority:P3", "lifecycle:enroll")),
            pull(2, old=True, labels=("priority:proposed:P0",)),
            pull(3, old=True, labels=("priority:P1",)),
            pull(4, old=True, labels=("priority:P0",)),
            pull(5, labels=("priority:P3",)),
            pull(6, old=True, labels=("priority:P3",)),
        ]
    )
    state.save(6, {"enrolled_at": NOW.isoformat(), "is_backlog": True})
    state.reserve(6, "Alice", 1, NOW)
    triaged = []

    def triage(api, store, config, runtime, pr, record, now):
        triaged.append(pr["number"])
        return {}

    monkeypatch.setattr(lifecycle, "triage_update", triage)
    result = run(api, queue, llm=True)
    assert not result["errors"]
    assert [number for number, _ in api.assignments] == [5, 4, 3]
    assert triaged == [4, 3]
    assert result["backlog_admissions_today"] == 2
    assert not state.pull(1).get("enrolled_at") and not state.pull(2).get("enrolled_at")
    assert not state.allocations(pending=True)
    assert api.projects[5] and api.projects[6]
    assert all(item["priority_deferred"] for item in result["items"] if item["number"] in {5, 6})
    assert not run(api, queue, full_reconciliation=False)["errors"]
    # Losing the authoritative board pauses priority work while new ownership continues.
    api.pulls[7] = pull(7, labels=("priority:P0",))
    api.pulls[8] = pull(8, old=True, labels=("priority:P0",))

    def unavailable(records):
        raise RuntimeError("Project unavailable")

    monkeypatch.setattr(api, "refresh_project_items", unavailable)
    result = run(api, queue, llm=True)
    assert result["errors"]
    assert [number for number, _ in api.assignments] == [5, 4, 3, 7]
    assert not state.pull(8).get("enrolled_at")
    assert triaged == [4, 3]


def test_board_priority_edits_control_work_without_resetting_deadline_or_being_overwritten(queue, monkeypatch):
    queue[0].update(max_work_priority="P1", max_active_weight=1)
    api = ProjectGitHub(
        [
            pull(1, old=True, labels=("priority:P1", "lifecycle:enroll")),
            pull(2, old=True, assignees=("Alice", "Bob"), lines=2000, labels=("priority:P3",)),
        ]
    )
    triaged = []

    def triage(api, store, config, runtime, pr, record, now):
        triaged.append(pr["number"])
        return {}

    monkeypatch.setattr(lifecycle, "triage_update", triage)
    assert not run(api, queue, only_prs={1})["errors"]
    assert len(api.assignments) == 1
    record = queue[1].pull(1)
    original_deadline = record["deadline_at"]
    api.field_values["Priority"]["optionId"] = "P3"
    api.pulls[1]["assignees"] = []
    preview = run(api, queue, apply=False, only_prs={1})
    assert preview["items"][0]["priority"] == "P3" and preview["items"][0]["priority_deferred"]
    assert len(api.assignments) == 1
    result = run(api, queue, only_prs={1}, llm=True, now=NOW + dt.timedelta(minutes=1))
    assert not result["errors"]
    assert result["items"][0]["priority"] == "P3" and result["items"][0]["priority_deferred"]
    assert not triaged and len(api.assignments) == 1
    assert api.field_values["Priority"]["optionId"] == "P3"
    api.field_values["Priority"]["optionId"] = "P0"
    assert not run(api, queue, only_prs={1}, llm=True, now=NOW + dt.timedelta(minutes=2))["errors"]
    assert triaged == [1] and len(api.assignments) == 2
    assert queue[1].pull(1)["priority"] == "P0"
    # Clearing the board priority defers work until a human prioritizes it again.
    del api.field_values["Priority"]
    api.pulls[1]["assignees"] = []
    assert not run(api, queue, only_prs={1}, llm=True, now=NOW + dt.timedelta(minutes=3))["errors"]
    assert len(api.assignments) == 2 and triaged == [1]
    assert "Priority" not in api.field_values
    assert queue[1].pull(1)["priority"] is None
    assert queue[1].pull(1)["deadline_at"] == original_deadline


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


@pytest.mark.parametrize("permission", ["write", "read", None])
def test_missing_discovery_entry_uses_verified_roster_access_and_honors_assignment_refusals(
    queue, monkeypatch, permission
):
    api = FakeGitHub([pull(1, author="Bob"), pull(2)])
    adapter = lifecycle.GitHub("isaac-sim/IsaacLab", None, None)
    assign = api.assign
    discovery_reads = []
    permission_reads = []
    attempts = []
    refuse_alice = False

    def listing(path):
        assert path == f"{adapter.root}/assignees"
        discovery_reads.append(path)
        return [{"login": "Bob"}]

    def request(path, method="GET", payload=None):
        if method == "GET":
            assert path == f"{adapter.root}/collaborators/Alice/permission"
            permission_reads.append("Alice")
            if permission is None:
                raise RuntimeError("Permission lookup returned 404") from urllib.error.HTTPError(
                    path, 404, "Not Found", None, None
                )
            return {"permission": permission, "user": {"login": "Alice"}}
        assert method == "POST" and path.endswith("/assignees")
        number = int(path.split("/")[-2])
        login = payload["assignees"][0]
        attempts.append((number, login))
        if refuse_alice and login == "Alice":
            return api.pull(number)  # GitHub can ignore an invalid assignee in a successful response.
        return assign(number, login)

    monkeypatch.setattr(adapter, "listing", listing)
    monkeypatch.setattr(adapter, "request", request)
    monkeypatch.setattr(api, "eligible_chauffeurs", adapter.eligible_chauffeurs)
    monkeypatch.setattr(api, "assign", adapter.assign)
    result = run(api, queue, full_reconciliation=False)
    assert not result["errors"]
    assert api.assignments == ([(1, "Alice"), (2, "Bob")] if permission == "write" else [(2, "Bob")])
    assert not run(api, queue, full_reconciliation=False)["errors"]
    assert len(discovery_reads) == 1 and permission_reads == ["Alice"]
    if permission == "write":
        api.pulls[1]["state"] = "closed"
        api.pulls[3] = pull(3)
        refuse_alice = True
        assert run(api, queue, full_reconciliation=False)["errors"]
        assert not queue[1].allocations(pending=True)
        assert not run(api, queue, full_reconciliation=False)["errors"]
        assert api.assignments[-1] == (3, "Bob")
        assert attempts.count((3, "Alice")) == 1
        assert permission_reads == ["Alice"]
        assert len(queue[1].allocations()) == 3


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
    assert result["warnings"]
    assert result["errors"] == ["#90 reviewers: Metadata temporarily unavailable"]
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
    queue[0]["max_work_priority"] = "P1"
    api = FakeGitHub(
        [pull(1, labels=("priority:P3",)), pull(2, labels=("priority:P1",)), pull(3, labels=("priority:P0",))]
    )
    api.pulls[0] = {**pull(0, labels=("priority:P0",)), "draft": True}
    runtime = SimpleNamespace(
        **vars(RUNTIME), repository=queue[0]["repository"], client_id="app", private_key_path=tmp_path / "key"
    )
    monkeypatch.setattr(lifecycle.bot, "GitHubAppTokenProvider", lambda *args, **kwargs: None)
    monkeypatch.setattr(lifecycle, "GitHub", lambda *args, **kwargs: api)

    def completion(*args, **kwargs):
        entered.set()
        assert release.wait(5), "Test did not release the model request"
        return {"choices": [{"message": {"content": json.dumps(model_proposal(api.pulls[3]["html_url"]))}}]}

    monkeypatch.setattr(lifecycle.review, "_request_json", completion)
    first = run(api, queue)
    with contextlib.closing(lifecycle.TriageWorker(runtime, queue[0], tmp_path / "lifecycle.sqlite3")) as worker:
        try:
            worker.start(queue[1], first["items"], NOW)
            assert entered.wait(5), "Model request did not start"
            assert worker.number == 3
            api.pulls[4] = pull(4)
            run(api, queue)
            assert api.assignments == [(1, "Alice"), (2, "Bob"), (3, "Alice"), (4, "Bob")]
            assert not worker.future.done()
        finally:
            release.set()
        worker.future.result(timeout=5)
        assert not worker.collect(queue[1], NOW)
    assert queue[1].pull(3)["enrolled_at"] == "2026-11-30T11:00:00Z"
    assert queue[1].pull(3)["priority"] == "P0"
    run(api, queue)
    assert "Triage proposal" in api.briefs[3]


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
        ("max_work_priority", "P9"),
    ],
)
def test_invalid_policy_is_rejected_before_startup(queue, field, value):
    with pytest.raises(ValueError):
        lifecycle.validate_config({**queue[0], field: value})


def test_label_updates_recover_lost_responses_and_preserve_current_ci_controls(monkeypatch):
    api = lifecycle.GitHub("isaac-sim/IsaacLab", None, None)
    labels = {"old", "ci:run-docker"}
    creation_attempts = []
    applied = ["old", "ci:run-docker"]
    replacements = []
    monkeypatch.setattr(
        api, "listing", lambda path: [{"name": name} for name in (labels if path == f"{api.root}/labels" else applied)]
    )

    def request(path, method="GET", payload=None):
        if path.endswith("/labels") and "name" in payload:
            creation_attempts.append(payload["name"])
            if payload["name"] in labels:
                raise RuntimeError("Label already exists")
            labels.add(payload["name"])
            raise RuntimeError("Label creation response lost")
        assert method == "PUT"
        replacements.append(payload)
        applied[:] = payload["labels"]
        raise RuntimeError("Label replacement response lost")

    monkeypatch.setattr(api, "request", request)
    with pytest.raises(RuntimeError, match="response lost"):
        api.set_labels(pull(1), {"overdue"}, {"old"})
    with pytest.raises(RuntimeError, match="replacement response lost"):
        api.set_labels(pull(1), {"overdue"}, {"old"})
    api.set_labels(pull(1), {"overdue"}, {"old"})
    assert creation_attempts == ["overdue"]
    assert len(replacements) == 1
    assert set(applied) == {"overdue", "ci:run-docker"}


def test_labels_describe_the_main_purpose_with_a_six_label_ceiling_and_stable_ownership(queue):
    class BroadGitHub(FakeGitHub):
        def files(self, number):
            return [
                {"filename": path}
                for path in (
                    "source/isaaclab_newton/physics.py",
                    "source/isaaclab_ov/physics.py",
                    "source/isaaclab_isaacsim/physics.py",
                    "source/isaaclab/isaaclab/sensors/camera.py",
                    "source/isaaclab_teleop/xr.py",
                    "source/isaaclab_tasks/task.py",
                    "docs/guide.rst",
                    "docs/api.rst",
                    "docs/install.rst",
                )
            ]

    axes = {
        "type": ["type:needs-triage"],
        "area": ["area:" + name for name in queue[0]["areas"]],
        "backend": ["backend:" + name for name in queue[0]["backends"]],
    }
    pr = pull(
        1,
        labels=(
            "documentation",
            "isaac-lab",
            "lifecycle:enrolled",
            "priority:proposed:P2",
            "dev team",
            "ci:run-docker",
            "ci:run-ovstage",
            *(label for names in axes.values() for label in names),
        ),
    )
    pr["title"] = "Fix teleoperation camera capture"
    api = BroadGitHub([pr])
    queue[1].save(1, {"owned_axes": axes})
    now = NOW + dt.timedelta(days=8)
    assert not run(api, queue, now=now)["errors"]
    assert label_names(api, 1) == {"bug", "teleop", "sensors", "overdue", "ci:run-docker", "ci:run-ovstage"}
    api.writes.clear()
    assert not run(api, queue, now=now)["errors"]
    assert not any(write[0] == "labels" for write in api.writes)
    api.pulls[1]["title"] = "Fix the Newton contact sensor"
    assert not run(api, queue, now=now)["errors"]
    assert "newton" in label_names(api, 1) and "teleop" not in label_names(api, 1)
    api.pulls[1]["title"] = "Fix physics backend defaults"
    assert not run(api, queue, now=now)["errors"]
    assert "physics" in label_names(api, 1)
    assert not label_names(api, 1) & {"newton", "physx", "ovphysx"}


def test_backlog_gets_short_context_labels_without_admission_or_file_fetches(queue):
    class PassiveGitHub(FakeGitHub):
        def files(self, number):
            raise AssertionError("Passive label cleanup fetched uncached files")

    pr = pull(
        1,
        old=True,
        labels=(
            "documentation",
            "asset",
            "isaac-lab",
            "infrastructure",
            "isaac-mimic",
            "isaac-sim",
            "enhancement",
            "ci:run-docker",
        ),
    )
    pr["title"] = "Add a teleoperation camera"
    unspecified = pull(2, old=True, labels=("enhancement", "isaac-mimic"))
    unspecified["title"] = "Integration"
    api = PassiveGitHub([pr, unspecified])
    assert not run(api, queue)["errors"]
    assert label_names(api, 1) == {"feature", "teleop", "sensors", "overdue", "ci:run-docker"}
    assert label_names(api, 2) == {"feature", "mimic", "overdue"}
    api.writes.clear()
    assert not run(api, queue)["errors"]
    assert label_names(api, 2) == {"feature", "mimic", "overdue"}
    assert not any(write[0] == "labels" for write in api.writes)
    assert not api.assignments and not queue[1].allocations()
    assert not queue[1].pull(1).get("enrolled_at")
    assert queue[1].meta("backlog-admissions:2026-11-30") is None


def test_excess_operational_controls_are_reported_without_removing_them(queue):
    controls = {f"ci:manual-{index}" for index in range(6)} | {"ci-arm-only"}
    api = FakeGitHub([pull(1, labels=controls)])
    result = run(api, queue)
    assert any("More than six operational labels" in error for error in result["errors"])
    assert controls <= label_names(api, 1)
    assert not any(write[0] == "labels" for write in api.writes)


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
    assert not any(name.startswith("backend:") for name in label_names(api, 1))
    queue[0]["areas"]["new-area"] = "^new/"
    run(api, queue, llm=True)
    assert len(calls) == 3
    assert queue[1].pull(1)["triage_model"] == "first"


def test_project_has_one_fixed_deadline_across_policy_changes_and_reopening(queue):
    api = ProjectGitHub([])
    api.adapter.check_project()
    pr = pull(1, labels=("priority:P1", "priority:proposed:P0"))
    record = {"item_id": "ITEM"}
    api.project(pr, record, queue[0])
    assert api.field_values["Deadline"]["date"] == "2026-12-07"
    assert record["deadline_at"] == "2026-12-07T11:00:00+00:00"
    record["enrolled_at"] = NOW.isoformat()
    api.project(pr, record, queue[0])
    assert api.field_values == {
        "PR author": {"field": {"id": "PR author"}, "text": "contributor"},
        "Deadline": {"field": {"id": "Deadline"}, "date": "2026-12-07"},
        "Priority": {"field": {"id": "Priority"}, "optionId": "P1"},
    }
    deadline = record["deadline_at"]
    record["deadline_at"] = "2027-01-01T00:00:00+00:00"
    pr.update(state="closed", merged_at=None)
    api.project(pr, record, queue[0])
    assert api.status == "Closed"
    pr.update(state="open", head={"sha": "new-push"}, assignees=[{"login": "Bob"}])
    api.project(pr, record, queue[0])
    assert record["deadline_at"] == deadline
    assert api.field_values["Deadline"]["date"] == "2026-12-07"
    api.adapter.fields["Deadline"]["dataType"] = "TEXT"
    with pytest.raises(ValueError, match="date field"):
        api.adapter.check_project(force=True)


def test_deadlines_migrate_to_opening_plus_seven_days_and_preview_never_enrolls(queue):
    api = FakeGitHub([pull(1), pull(2, old=True, labels=("lifecycle:enroll",))])
    preview = run(api, queue, apply=False)
    assert not preview["errors"]
    assert not queue[1].pull(1).get("deadline_at")
    assert not queue[1].pull(2).get("deadline_at")
    run(api, queue)
    assert queue[1].pull(1)["deadline_at"] == "2026-12-07T11:00:00+00:00"
    assert queue[1].pull(2)["deadline_at"] == "2026-10-08T12:00:00+00:00"
    record = queue[1].pull(2)
    record["deadline_at"] = "2027-01-01T00:00:00+00:00"
    queue[1].save(2, record)
    api.pulls[3] = pull(3)
    result = run(api, queue, now=NOW + dt.timedelta(days=8))
    assert not result["errors"]
    assert queue[1].pull(1)["deadline_at"] == "2026-12-07T11:00:00+00:00"
    assert queue[1].pull(3)["deadline_at"] == "2026-12-07T11:00:00+00:00"
    assert queue[1].pull(2)["deadline_at"] == "2026-10-08T12:00:00+00:00"
    assert "overdue" in label_names(api, 1)
    assert "overdue" in label_names(api, 3)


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


def test_workflow_fetch_batches_repository_reads_and_rejects_stale_check_results(monkeypatch):
    repository = SimpleNamespace(get_token=lambda **kwargs: "repository-token")

    def project_token(**kwargs):
        raise AssertionError("Review/CI tracking unnecessarily required Project access")

    api = lifecycle.GitHub(
        "isaac-sim/IsaacLab", repository, "PVT_test", project_provider=SimpleNamespace(get_token=project_token)
    )
    batches = []

    def request(url, token, *, payload, **kwargs):
        assert url == "https://api.github.com/graphql" and token == "repository-token"
        ids = payload["variables"]["ids"]
        batches.append(ids)
        nodes = []
        for id_ in ids:
            number = int(id_.removeprefix("PR_"))
            nodes.append(
                None
                if number == 2
                else {
                    "id": id_,
                    "isDraft": False,
                    "reviewDecision": "APPROVED",
                    "mergeStateStatus": "CLEAN",
                    "mergeable": "MERGEABLE",
                    "headRefOid": f"head-{number}",
                    "commits": {
                        "nodes": [
                            {
                                "commit": {
                                    "oid": "old-head" if number == 1 else f"head-{number}",
                                    "statusCheckRollup": {"state": "SUCCESS"},
                                }
                            }
                        ]
                    },
                }
            )
        return {"data": {"nodes": nodes}}

    monkeypatch.setattr(lifecycle.review, "_request_json", request)
    pulls = [pull(number, assignees=("Alice",)) for number in range(1, 53)]
    facts = api.workflow_facts(pulls)
    assert [len(batch) for batch in batches] == [20, 20, 12]
    assert set(facts) == set(range(3, 53))
    assert lifecycle.workflow_status(pulls[0], {"workflow": facts.get(1, {})}) == "Pending reviews"
    assert lifecycle.workflow_status(pulls[2], {"workflow": facts[3]}) == "Ready to merge"


def test_workflow_read_failure_still_assigns_new_pr_and_reports_health_error(queue):
    class UnavailableWorkflow(ProjectGitHub):
        def workflow_facts(self, pulls):
            raise RuntimeError("Review API unavailable")

    api = UnavailableWorkflow([pull(1)])
    result = run(api, queue)
    assert api.assignments and api.assignments[0][0] == 1
    assert api.status == "Pending reviews"
    assert any("Review/CI status unavailable" in error for error in result["errors"])


def test_project_refresh_batches_unchanged_items_including_removed_items(queue, monkeypatch):
    adapter = ProjectGitHub([]).adapter
    records = [
        {"item_id": f"ITEM_{number}", "enrolled_at": NOW.isoformat(), "deadline_at": "2026-12-07T12:00:00+00:00"}
        for number in range(1, 53)
    ]
    calls = []

    def graphql(query, **variables):
        assert "nodes(ids:$ids)" in query, "An unchanged item made an individual Project request"
        calls.append(variables["ids"])
        return {
            "nodes": [
                None
                if id_ == "ITEM_1"
                else {
                    "id": id_,
                    "isArchived": False,
                    "fieldValues": {
                        "nodes": [
                            {"field": {"id": "Status"}, "optionId": "Unassigned"},
                            {"field": {"id": "PR author"}, "text": "contributor"},
                            {"field": {"id": "Deadline"}, "date": "2026-12-07"},
                            {"field": {"id": "Priority"}, "optionId": "P2"},
                        ]
                    },
                }
                for id_ in variables["ids"]
            ]
        }

    monkeypatch.setattr(adapter, "graphql", graphql)
    adapter.refresh_project_items(records)
    assert [len(batch) for batch in calls] == [50, 2]
    with pytest.raises(RuntimeError, match="removed"):
        adapter.project(pull(1), records[0], queue[0])
    assert "item_id" not in records[0]
    for number, record in enumerate(records[1:], 2):
        adapter.project(pull(number), record, queue[0])
    assert len(calls) == 2


def test_project_setup_resumes_partial_creation_and_preserves_populated_status_options(monkeypatch):
    api = lifecycle.GitHub("isaac-sim/IsaacLab", None, None)
    created = False
    fields = [
        {
            "id": "STATUS",
            "name": "Status",
            "options": [{"id": "TODO", "name": "Todo", "color": "GRAY", "description": ""}],
        },
        {"id": "TITLE", "name": "Title", "dataType": "TITLE"},
        {"id": "ASSIGNEES", "name": "Assignees", "dataType": "ASSIGNEES"},
        {"id": "REVIEWERS", "name": "Reviewers", "dataType": "REVIEWERS"},
        {"id": "CREATED", "name": "Created", "dataType": "CREATED"},
    ]
    writes = []
    lose_response = True
    populated = False
    linked = []
    workflow = {"name": "Item closed", "enabled": True}
    views = [
        {
            "id": "VIEW",
            "name": "View 1",
            "number": 1,
            "layout": "BOARD_LAYOUT",
            "filter": "",
            "configuration": {"visibleFields": {"nodes": [{"id": "TITLE"}]}},
        }
    ]

    def graphql(query, *, write=False, **variables):
        nonlocal created, lose_response
        if write and query.lstrip().startswith("mutation"):
            writes.append(query)
        if "organization(login:" in query:
            return {
                "organization": {
                    "id": "ORG",
                    "projectsV2": {
                        "nodes": [{"id": "PVT_test", "title": "Isaac Lab PR Queue", "closed": False}]
                        if created
                        else [],
                        "pageInfo": {"hasNextPage": False},
                    },
                },
                "repository": {"id": "REPO"},
            }
        if "createProjectV2(input:" in query:
            assert variables == {"owner": "ORG", "repository": "REPO", "title": "Isaac Lab PR Queue"}
            created = True
            raise RuntimeError("Create response lost")
        if "linkProjectV2ToRepository" in query:
            assert variables == {"project": "PVT_test", "repository": "REPO"}
            linked.append({"id": "REPO"})
            return {}
        if "updateProjectV2Field" in query:
            field = next(field for field in fields if field["id"] == variables["field"])
            field["options"] = [{"id": value.get("id", value["name"]), **value} for value in variables["options"]]
            return {}
        if "createProjectV2Field" in query:
            if "options" in variables:
                fields.append(
                    {
                        "id": variables["name"].upper(),
                        "name": variables["name"],
                        "options": [{"id": value["name"], **value} for value in variables["options"]],
                    }
                )
                return {}
            fields.append(
                {
                    "id": {"Deadline": "DATE", "PR author": "AUTHOR", "Dedicated reviewers": "PAIR"}[variables["name"]],
                    "name": variables["name"],
                    "dataType": variables["type"],
                }
            )
            if variables["name"] == "Deadline" and lose_response:
                lose_response = False
                raise RuntimeError("Field response lost")
            return {}
        if "views(first:100" in query:
            return {"node": {"views": {"nodes": views, "pageInfo": {"hasNextPage": False}}}}
        if "createProjectV2View" in query:
            number = len(views) + 1
            views.append(
                {
                    "id": f"VIEW_{number}",
                    "name": variables.get("name", "PR queue"),
                    "number": number,
                    "layout": "TABLE_LAYOUT",
                    "filter": "",
                    "configuration": {"visibleFields": {"nodes": [{"id": id_} for id_ in variables["fields"]]}},
                }
            )
            return {"createProjectV2View": {"projectV2View": views[-1]}}
        if "updateProjectV2View" in query:
            view = next(view for view in views if view["id"] == variables["view"])
            view.update(
                filter=variables.get("filter", ""),
                configuration={"visibleFields": {"nodes": [{"id": id_} for id_ in variables["fields"]]}},
            )
            if 'name:"PR queue"' in query:
                view.update(name="PR queue", layout="TABLE_LAYOUT")
            return {}
        return {
            "repository": {"id": "REPO"},
            "node": {
                "id": "PVT_test",
                "url": "https://github.com/orgs/isaac-sim/projects/42",
                "closed": False,
                "owner": {"login": "isaac-sim"},
                "items": {"totalCount": int(populated)},
                "repositories": {"nodes": linked},
                "fields": {"nodes": fields},
                "workflows": {"nodes": [workflow], "pageInfo": {"hasNextPage": False}},
            },
        }

    monkeypatch.setattr(api, "graphql", graphql)
    with pytest.raises(RuntimeError, match="Create response lost"):
        api.setup_project()
    with pytest.raises(RuntimeError, match="Field response lost"):
        api.setup_project()
    assert {option["name"] for option in fields[0]["options"]} == set(lifecycle.STATUSES)
    writes.clear()
    plan = api.setup_project()
    assert plan["url"] == "https://github.com/orgs/isaac-sim/projects/42"
    assert plan["id"] == "PVT_test" and plan["activated"] is False
    assert linked == [{"id": "REPO"}]
    assert plan["columns"] == [
        "Title",
        "Created",
        "PR author",
        "Assignees",
        "Dedicated reviewers",
        "Priority",
        "Status",
        "Deadline",
        "Overdue",
    ]
    assert plan["priority_options"] == ["P0", "P1", "P2", "P3"]
    assert plan["view_url"] == "https://github.com/orgs/isaac-sim/projects/42/views/1"
    assert plan["required_actions"] == ["Turn off Project workflow: Item closed"]
    assert [field["id"] for field in views[0]["configuration"]["visibleFields"]["nodes"]] == [
        "TITLE",
        "CREATED",
        "AUTHOR",
        "ASSIGNEES",
        "PAIR",
        "PRIORITY",
        "STATUS",
        "DATE",
        "OVERDUE",
    ]
    overdue = next(field for field in fields if field["name"] == "Overdue")
    assert overdue["options"] == [{"id": "Overdue", "name": "Overdue", "color": "RED", "description": ""}]
    assert views[1]["filter"] == "is:open overdue:Overdue"
    assert views[0]["filter"] == "is:open"
    assert views[2]["name"] == "No drafts" and views[2]["filter"] == "is:open -is:draft"
    assert views[3]["name"] == "This week" and views[3]["filter"].startswith("is:open created:>=")
    assert views[4]["name"] == "Drafts" and views[4]["filter"] == "is:open is:draft"
    assert plan["overdue_view_url"].endswith("/views/2")
    assert plan["no_drafts_view_url"].endswith("/views/3")
    assert plan["this_week_view_url"].endswith("/views/4")
    assert plan["drafts_view_url"].endswith("/views/5")
    writes.clear()
    api.setup_project()
    assert not writes
    with pytest.raises(ValueError, match="Turn off Project workflows"):
        api.check_project()
    workflow["enabled"] = False
    api.check_project()
    # An existing populated board keeps the identities and values of its older options.
    populated = True
    fields[0]["options"] = [{"id": "MANUAL", "name": "External hold", "color": "GRAY", "description": ""}]
    priority = next(field for field in fields if field["name"] == "Priority")
    priority["options"] = [{"id": "PRIORITY-P0", "name": "P0", "color": "RED", "description": "urgent"}]
    overdue["options"][0]["color"] = "GRAY"
    api.setup_project()
    assert fields[0]["options"][0]["id"] == "MANUAL"
    assert priority["options"][0]["id"] == "PRIORITY-P0"
    assert {option["name"] for option in priority["options"]} == {"P0", "P1", "P2", "P3"}
    assert overdue["options"][0]["color"] == "RED" and overdue["options"][0]["id"] == "Overdue"
    views[0]["name"] = "Human view"
    views[0]["filter"] = "priority:P0"
    views[0]["configuration"]["visibleFields"]["nodes"] = [{"id": "TITLE"}]
    view = api.setup_project()
    assert views[0]["name"] == "Human view" and views[0]["filter"] == "priority:P0 -is:merged"
    assert views[0]["configuration"]["visibleFields"]["nodes"] == [
        {"id": "TITLE"},
        {"id": "CREATED"},
        {"id": "AUTHOR"},
        {"id": "PAIR"},
        {"id": "OVERDUE"},
    ]
    assert view["view_url"].endswith("/views/6")
    writes.clear()
    api.setup_project()
    assert not writes


@pytest.mark.parametrize(
    "before,after,previous_monday,next_monday",
    [
        ("2026-12-07T07:59:59Z", "2026-12-07T08:00:00Z", "2026-11-30", "2026-12-07"),
        ("2026-03-09T06:59:59Z", "2026-03-09T07:00:00Z", "2026-03-02", "2026-03-09"),
    ],
)
def test_week_view_advances_at_local_monday_without_rewriting_other_views_or_every_poll(
    monkeypatch, before, after, previous_monday, next_monday
):
    api = lifecycle.GitHub("isaac-sim/IsaacLab", None, "PVT_test")
    views = [
        {"id": "WEEK", "name": "This week", "filter": "is:open created:>=2000-01-01"},
        {"id": "DRAFTS", "name": "Drafts", "filter": "is:open is:draft"},
    ]
    reads = []
    writes = []

    def graphql(query, **variables):
        if query.lstrip().startswith("query"):
            reads.append(variables)
            return {"node": {"views": {"nodes": views, "pageInfo": {"hasNextPage": False}}}}
        writes.append(variables)
        next(view for view in views if view["id"] == variables["view"])["filter"] = variables["filter"]
        return {}

    monkeypatch.setattr(api, "graphql", graphql)
    api.refresh_week_view(lifecycle.timestamp(before))
    assert views[0]["filter"] == f"is:open created:>={previous_monday}"
    assert views[1]["filter"] == "is:open is:draft"
    api.refresh_week_view(lifecycle.timestamp(before) - dt.timedelta(hours=2))
    assert len(reads) == len(writes) == 1
    api.refresh_week_view(lifecycle.timestamp(after))
    assert views[0]["filter"] == f"is:open created:>={next_monday}" and len(writes) == 2
    restarted = lifecycle.GitHub("isaac-sim/IsaacLab", None, "PVT_test")
    monkeypatch.setattr(restarted, "graphql", graphql)
    restarted.refresh_week_view(lifecycle.timestamp(after))
    assert len(writes) == 2


def test_project_setup_plan_needs_no_credentials_and_does_not_start_queue(tmp_path):
    state = tmp_path / "never-created.sqlite3"
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("ISAACLAB_", "NVIDIA_", "GITHUB_", "GH_"))
    }
    result = subprocess.run(
        [sys.executable, str(Path(lifecycle.__file__)), "--setup-project", "--state", str(state)],
        env=env,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    assert plan["apply"] is False and plan["activated"] is False
    assert plan["deadline_field"] == {"name": "Deadline", "type": "DATE"}
    assert not state.exists()
