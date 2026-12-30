# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import os
import subprocess
from datetime import date
from unittest.mock import Mock, patch

import pytest

from plane.bgtasks.engineering import refresh_engineering, next_date
from plane.db.models import Issue, IssueLink, Project, ProjectMember, State, Label
from plane.db.models.issue import EngineeringItem

pytestmark = pytest.mark.unit
API = "/api/v1/workspaces/test-workspace/engineering/"
PR = "https://github.com/example/demo/pull/42"


@pytest.fixture
def api_token(api_token):
    # Isolate per-key rate limits, including across repeated runs against the same Redis.
    from uuid import uuid4

    api_token.token = uuid4().hex
    api_token.save(update_fields=["token"])
    return api_token


@pytest.fixture
def item(db, workspace, create_user):
    project = Project.objects.create(workspace=workspace, name="Demo", identifier="DEMO")
    ProjectMember.objects.create(project=project, member=create_user, role=15)
    for group in ("backlog", "started", "completed"):
        State.objects.create(project=project, name=group, group=group, default=group == "backlog")
    return Issue.objects.create(project=project, name="Review order", target_date=date(2096, 1, 31))


def test_calendar():
    assert next_date(date(2028, 2, 29), "yearly", 29) == date(2029, 2, 28)
    assert next_date(date(2028, 2, 29), "monthly", 31) == date(2028, 3, 31)
    assert next_date(date(2027, 12, 31), "quarterly", 31) == date(2028, 3, 31)


def test_settings(item, api_key_client):
    url = f"{API}{item.id}/"
    data = {"fields": {"Estimate": "3h"}, "cadence": "weekly"}
    assert api_key_client.patch(url, data, format="json").status_code == 200
    assert api_key_client.get(url).json()["fields"] == data["fields"]
    assert api_key_client.get(API).json()["summary"]["recurring"] == 1
    for invalid in [
        {"cadence": "sometimes"},
        {"pull_request": "https://example.com/pull/42"},
        {"complete_on_merge": True},
    ]:
        assert api_key_client.patch(url, invalid, format="json").status_code == 400
    assert api_key_client.get(url).json()["cadence"] == "weekly"


def test_permissions(item, api_key_client, client):
    assert client.get(API).status_code in (401, 403)
    assert api_key_client.get(API.replace("test-workspace", "other")).json()["results"] == []
    ProjectMember.objects.filter(project=item.project).update(role=5)
    assert api_key_client.get(API).json()["results"] == []
    assert api_key_client.patch(f"{API}{item.pk}/", {"fields": {}}, format="json").status_code == 404


def test_repeat_once(item):
    label = Label.objects.create(project=item.project, name="Operations")
    item.label_issue.create(project=item.project, label=label)
    EngineeringItem.objects.create(issue=item, cadence="monthly", fields={"x": "y"})
    refresh_engineering()
    assert Issue.objects.count() == 1
    item.state = State.objects.get(group="completed")
    item.save()
    refresh_engineering()
    refresh_engineering()
    assert Issue.objects.count() == 2
    child = EngineeringItem.objects.get(pk=item.id).successor
    assert child.target_date == date(2096, 2, 29)
    assert child.labels.get() == label
    assert child.engineering.fields == {"x": "y"}
    assert child.state.group == "backlog"


@pytest.mark.parametrize("auto", [True, False])
def test_pull(item, auto):
    EngineeringItem.objects.create(issue=item, pull_request=PR, complete_on_merge=auto)
    response = Mock(status_code=200)
    with patch("plane.bgtasks.engineering.requests.get", return_value=response) as fetch:
        response.json.return_value = {"merged": False, "state": "open"}
        refresh_engineering()
        item.refresh_from_db()
        assert item.state.group == "started"
        assert fetch.call_args.kwargs["headers"] == {}
        response.json.return_value = {"merged": True, "state": "closed"}
        refresh_engineering()
        refresh_engineering()
        assert fetch.call_count == 2
    assert IssueLink.objects.get().url == PR
    item.refresh_from_db()
    assert item.state.group == ("completed" if auto else "started")


def test_session_board(item, create_user):
    from django.test import Client

    client = Client(enforce_csrf_checks=True)
    board = API.replace("/v1", "")
    assert client.get(board).status_code in (401, 403)
    client.force_login(create_user)
    assert b"Review order" in client.get(board).content
    edit = f"{board}{item.pk}/"
    data = {"name": ["items"], "value": ["<unsafe>"], "cadence": "daily"}
    assert client.post(edit, data).status_code == 403
    data["csrfmiddlewaretoken"] = client.cookies["csrftoken"].value
    assert client.post(edit, data).status_code == 302
    assert b"&lt;unsafe&gt;" in client.get(board).content


@pytest.mark.skipif(os.getenv("RUN_ENGINEERING_MCP") != "1", reason="Requires the optional uv MCP client")
def test_local_mcp(item, api_token, live_server):
    ProjectMember.objects.filter(project=item.project).update(role=20)
    subprocess.run(
        ["uvx", "--from", "uv==0.12.21", "uv", "run", "--script", "../../tools/engineering/smoke.py"],
        check=True,
        timeout=90,
        env={
            "PATH": os.environ["PATH"],
            "HOME": os.environ["HOME"],
            "PLANE_WORKSPACE": item.workspace.slug,
            "PLANE_API_KEY": api_token.token,
            "PLANE_BASE_URL": live_server.url,
        },
    )


def test_private_token_is_scoped(item, monkeypatch):
    key = str(item.project_id).replace("-", "_").upper()
    monkeypatch.setenv(f"PLANE_GITHUB_TOKEN_{key}", "test-only")
    monkeypatch.setenv(f"PLANE_GITHUB_REPO_{key}", "example/private")
    config = EngineeringItem.objects.create(issue=item, pull_request=PR)
    with patch("plane.bgtasks.engineering.requests.get", return_value=Mock(status_code=404)) as fetch:
        refresh_engineering()
        assert fetch.call_args.kwargs["headers"] == {}
        config.pull_request = "https://github.com/example/private/pull/22"
        config.save()
        refresh_engineering()
        assert fetch.call_args.kwargs["headers"] == {"Authorization": "Bearer test-only"}
        assert not fetch.call_args.kwargs["allow_redirects"]
    assert not IssueLink.objects.exists()
    item.refresh_from_db()
    assert item.state.group == "backlog"


def test_typed_fields(item, api_key_client):
    url = f"{API}{item.pk}/"
    fields = {
        "Legacy": "text",
        "Estimate": {"type": "number", "value": 3.5},
        "Live": {"type": "boolean", "value": False},
        "Due": {"type": "date", "value": "2028-02-29"},
        "Reference": {"type": "url", "value": "https://example.org"},
    }
    assert api_key_client.patch(url, {"fields": fields}, format="json").json()["fields"] == fields
    for kind, value in [
        ("date", "2027-02-29"),
        ("number", "NaN"),
        ("boolean", "maybe"),
        ("url", "file:///tmp"),
        ("other", "x"),
    ]:
        data = {"fields": {"test": {"type": kind, "value": value}}}
        assert api_key_client.patch(url, data, format="json").status_code == 400
    assert api_key_client.get(url).json()["fields"] == fields


def test_discover(item, monkeypatch, api_key_client):
    key = str(item.project_id).replace("-", "_").upper()
    monkeypatch.setenv(f"PLANE_GITHUB_REPO_{key}", "example/demo")
    monkeypatch.setenv(f"PLANE_GITHUB_DISCOVER_{key}", "1")

    def pull(title, number=42, repo="example/demo"):
        return {"title": title, "number": number, "head": {"ref": "topic", "repo": {"full_name": repo}}}

    listing = Mock(status_code=200, links={})
    detail = Mock(status_code=200)
    detail.json.return_value = {"merged": False, "state": "open"}
    with patch(
        "plane.bgtasks.engineering.requests.get",
        side_effect=lambda url, **kw: listing if url.endswith("/pulls") else detail,
    ):
        for rows in [
            [pull("DEMO-10")],
            [pull("DEMO-1", repo="fork/demo")],
            [pull("DEMO-1 DEMO-2")],
            [pull("DEMO-1"), pull("DEMO-1", 43)],
        ]:
            listing.json.return_value = rows
            refresh_engineering()
            assert not EngineeringItem.objects.exists()
        pr = pull("Fix")
        pr["head"]["ref"] = "feature/demo-1-work"
        listing.json.return_value = [pr]
        refresh_engineering()
        config = EngineeringItem.objects.get()
        assert config.pull_request == PR and not config.complete_on_merge
        assert config.pull_state == "open"
        assert api_key_client.patch(f"{API}{item.pk}/", {"pull_request": ""}, format="json").status_code == 200
        refresh_engineering()
        config.refresh_from_db()
        assert not config.pull_request


def test_planning(item, api_key_client):
    child = Issue.objects.create(project=item.project, name="Task")
    other = Issue.objects.create(project=item.project, name="Other")

    def update(row, **patch):
        return api_key_client.patch(f"{API}{row.pk}/", patch, format="json")

    assert update(item, is_epic=True).status_code == 200
    assert update(child, epic="DEMO-1", blocked_by=["DEMO-3"]).status_code == 200
    assert api_key_client.get(f"{API}{item.pk}/").json()["members"][0]["id"] == str(child.pk)
    assert api_key_client.get(API + "?scope=blocked").json()["results"][0]["key"] == "DEMO-2"
    assert update(other, blocked_by=["DEMO-2"]).status_code == 400
    assert update(item, is_epic=False).status_code == 400
    assert update(child, is_epic=True).status_code == 400
    assert update(child, blocked_by=["DEMO-2"]).status_code == 400
    assert update(child, blocked_by=["TEST-1"]).status_code == 400
    assert update(child, blocked_by=[], epic="").status_code == 200
    assert update(item, is_epic=False).status_code == 200
    assert api_key_client.get(API).json()["summary"]["blocked"] == 0


def test_rules(item, api_key_client):
    project = item.project
    child = Issue.objects.create(project=project, name="Task")
    EngineeringItem.objects.create(issue=item, is_epic=True)
    EngineeringItem.objects.create(issue=child, epic=item)
    url = API + "rules/"

    def post(**values):
        return api_key_client.post(url, values, format="json")

    spec = {"project_id": str(project.pk), "trigger": "epic_ready", "action": "complete"}
    assert post(**spec).status_code == 404
    ProjectMember.objects.filter(project=project).update(role=20)
    assert post(**{**spec, "trigger": "blocked"}).status_code == 400
    assert post(**{**spec, "trigger": "merged"}).status_code == 400
    rule = post(**spec).json()
    assert not rule["enabled"] and rule["match_count"] == 0
    child.state = State.objects.get(group="completed")
    child.save()
    assert post(**spec).json()["preview"] == ["DEMO-1"]
    refresh_engineering()
    item.refresh_from_db()
    assert item.state.group == "backlog"
    assert post(rule_id=rule["id"], enabled=True).json()["enabled"]
    refresh_engineering()
    item.refresh_from_db()
    assert item.state.group == "completed"
    item.state = State.objects.get(group="backlog")
    item.save()
    refresh_engineering()
    item.refresh_from_db()
    assert item.state.group == "backlog"
    assert post(rule_id=rule["id"], enabled=False).json()["run_count"] == 1


def test_blockers_and_permissions(item, create_user):
    from plane.db.models.issue import EngineeringRule, IssueRelation

    blocker = Issue.objects.create(project=item.project, name="Blocker")
    IssueRelation.objects.create(project=item.project, issue=item, related_issue=blocker, relation_type="blocked_by")
    for trigger, action in [("blocked", "high"), ("cleared", "start")]:
        EngineeringRule.objects.create(
            project=item.project, trigger=trigger, action=action, created_by=create_user, enabled=True
        )
    refresh_engineering()
    item.refresh_from_db()
    assert item.priority == "none"
    ProjectMember.objects.filter(project=item.project).update(role=20)
    refresh_engineering()
    item.refresh_from_db()
    assert item.priority == "high" and item.state.group == "backlog"
    blocker.state = State.objects.get(group="completed")
    blocker.save()
    refresh_engineering()
    item.refresh_from_db()
    assert item.state.group == "started"


def test_rule_forms(item, create_user, client):
    ProjectMember.objects.filter(project=item.project).update(role=20)
    client.force_login(create_user)
    board = API.replace("/v1", "")
    response = client.post(
        board + "rules/", {"project_id": str(item.project_id), "trigger": "overdue", "action": "urgent"}, follow=True
    )
    assert response.status_code == 200 and b"Enable rule" in response.content
    response = client.post(board + str(item.pk) + "/", {"graph": "1", "blocked_by": "DEMO-1"})
    assert response.status_code == 400 and b"different active item" in response.content


def test_milestones(item, api_key_client, workspace, create_user):
    p = item.project
    spec = {"name": "Release", "project_id": str(p.pk), "start_date": "2027-01-03", "target_date": "2027-01-09"}

    def create(**kwargs):
        return api_key_client.post(API + "milestones/", {**spec, **kwargs}, format="json")

    assert create().status_code == 404
    ProjectMember.objects.filter(project=p).update(role=20)
    assert create(target_date="2027-01-02").status_code == 400
    m = create().json()
    assert create().status_code == 400
    other = Project.objects.create(workspace=workspace, name="Other", identifier="OTHER")
    ProjectMember.objects.create(project=other, member=create_user, role=20)
    n = create(project_id=str(other.pk)).json()

    def attach(pk):
        return api_key_client.post(API + "assign/", {"item_id": str(item.id), "milestone_id": pk}, format="json")

    assert attach(n["id"]).status_code == 404
    assert attach(m["id"]).status_code == 200
    url = API + "roadmap/?start=2027-01-05&end=2027-02-01"
    r = api_key_client.get(url).json()["rows"]
    assert len(r) == 2 and r[0]["members"][0]["key"] == "DEMO-1" and r[0]["left"] == 0
    ProjectMember.objects.filter(project=other).update(is_active=False)
    assert len(api_key_client.get(url).json()["rows"]) == 1
    assert create(milestone_id=m["id"], archived=True).status_code == 200
    assert api_key_client.get(url).json()["rows"] == []
    assert attach(None).status_code == 200
    assert attach(m["id"]).status_code == 404


def test_agent_claim(item, api_key_client):
    def post(**kwargs):
        return api_key_client.post(API + "agents/", {"item_id": str(item.pk), **kwargs}, format="json")

    claim = post(agent="Codex", branch="feature/one").json()
    assert not api_key_client.get(f"{API}{item.pk}/").json()["claimable"]
    assert post(agent="Claude").status_code == 400
    assert post(session_id=claim["id"], status="needs_input").status_code == 400
    assert post(session_id=claim["id"], status="needs_input", summary="Choose rollout").status_code == 200
    assert api_key_client.get(API + "agents/?scope=needs_input").json()["total"] == 1
    assert post(session_id=claim["id"], status="finished", verification="tests passed").status_code == 200
    assert post(agent="Claude").status_code == 200
    assert post(session_id=claim["id"], status="released").status_code == 400
    assert api_key_client.get(API + "agents/?scope=history").json()["results"][0]["verification"] == "tests passed"
    item.refresh_from_db()
    assert item.state.group == "started"


@pytest.mark.django_db(transaction=True)
def test_concurrent_agents(item, create_user):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from django.db import connections
    from rest_framework.exceptions import ValidationError
    from plane.api.views.planning import session_change

    gate = Barrier(2)
    slug = item.workspace.slug

    def claim(name):
        try:
            gate.wait(timeout=10)
            session_change(create_user, slug, {"agent": name, "item_id": str(item.pk)})
            return True
        except ValidationError:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, ["Codex", "Claude"])) == [False, True]
    assert item.engineering_sessions.count() == 1


def test_planning_forms(item, client, create_user):
    ProjectMember.objects.filter(project=item.project).update(role=20)
    client.force_login(create_user)
    board = API.replace("/v1", "")
    assert b"New milestone" in client.get(board + "roadmap/").content
    data = {
        "project_id": str(item.project_id),
        "name": "Pilot",
        "start_date": "2027-02-01",
        "target_date": "2027-03-01",
    }
    response = client.post(board + "milestones/", data, follow=True)
    assert response.status_code == 200 and b"Pilot" in response.content
    pk = response.context["rows"][0]["id"]
    r = client.post(board + "assign/", {"item_id": str(item.pk), "milestone_id": str(pk)}, follow=True)
    assert r.status_code == 200 and b"Pilot" in r.content
    assert client.post(board + "assign/", {"item_id": str(item.pk), "milestone_id": ""}).status_code == 302
    assert client.post(board + "agents/", {"item_id": str(item.pk), "agent": "Codex"}, follow=True).status_code == 200
    assert b"Update session" in client.get(board + "agents/").content


def test_session_owner(item, api_key_client, workspace):
    from plane.db.models import User
    from plane.db.models.issue import EngineeringSession

    other = User.objects.create(email="another@example.org", username="another")
    session = EngineeringSession.objects.create(issue=item, project=item.project, agent="Other", owner=other)

    def post(status):
        return api_key_client.post(
            API + "agents/", {"item_id": str(item.pk), "session_id": str(session.pk), "status": status}, format="json"
        )

    assert post("released").status_code == 403
    ProjectMember.objects.filter(project=item.project).update(role=20)
    assert post("finished").status_code == 403
    assert post("released").status_code == 200
    ProjectMember.objects.filter(project=item.project).update(is_active=False)
    assert api_key_client.get(API + "agents/?scope=history").json()["total"] == 0


def test_signed_hook(item, client, monkeypatch):
    import json
    import hmac
    from uuid import uuid4
    from plane.api.views.github_events import hook_secret
    from plane.db.models.issue import EngineeringDelivery

    repo = "example/demo"
    monkeypatch.setenv("PLANE_HOOKS", json.dumps({repo: str(item.project_id)}))
    ref = {"repo": {"full_name": repo}, "ref": "feature"}
    pr = dict(
        title=f"DEMO-{item.sequence_id}",
        number=42,
        updated_at="2026-12-27T00:00:00Z",
        merged=True,
        state="closed",
        head=ref,
        base=ref,
    )

    def send(valid=True):
        data = json.dumps(
            dict(repository=dict(full_name=repo, private=True), pull_request=pr, action="closed")
        ).encode()
        sig = hmac.digest(hook_secret(repo).encode(), data, "sha256").hex()
        return client.post(
            "/api/engineering/github/",
            data,
            content_type="application/json",
            HTTP_X_GITHUB_EVENT="pull_request",
            HTTP_X_GITHUB_DELIVERY=str(uuid4()),
            HTTP_X_HUB_SIGNATURE_256="sha256=" + (sig if valid else "bad"),
        )

    assert send(False).status_code == 403
    assert send().status_code == send().status_code == 204
    pr.update(updated_at="2026-12-26T00:00:00Z", merged=False, state="open")
    assert send().status_code == 204
    item.refresh_from_db()
    assert item.engineering.pull_state == "merged" and item.state.group == "backlog"
    assert EngineeringDelivery.objects.count() == IssueLink.objects.count() == 1


def test_portfolio_without_model_routes(item, api_key_client, create_user, client):
    client.force_login(create_user)
    for route in ["portfolio/", "agents/", "roadmap/", ""]:
        response = client.get(API.replace("/v1", "") + route)
        assert response.status_code == 200
        assert b"/engineering/runs/" not in response.content
        assert b"Approve &amp; run" not in response.content
    assert api_key_client.post(API + "runs/", {"action": "ask"}, format="json").status_code == 404
    ProjectMember.objects.filter(project=item.project).update(is_active=False)
    assert api_key_client.get(API + "portfolio/").json()["rows"] == []


def test_portfolio_forecast(item, api_key_client):
    from plane.db.models.issue import EngineeringMilestone
    from django.utils import timezone
    from datetime import timedelta

    today = timezone.localdate()
    m = EngineeringMilestone.objects.create(project=item.project, start_date=today, target_date=today, name="Launch")
    EngineeringItem.objects.create(issue=item, milestone=m)
    url = API + "portfolio/"
    assert api_key_client.get(url).json()["rows"][0]["forecast"] is None
    other = Issue.objects.create(project=item.project, name="Shipped", state=State.objects.get(group="completed"))
    Issue.objects.filter(pk=other.pk).update(completed_at=timezone.now())
    r = api_key_client.get(url).json()["rows"][0]
    assert r["forecast"] == (today + timedelta(days=28)).isoformat() and r["status"] == "At risk"


def test_sprint_planning(item, api_key_client):
    from django.utils import timezone
    from datetime import timedelta
    from plane.db.models.cycle import CycleIssue

    url = API + "sprints/"
    today = timezone.localdate()

    def post(action, **kwargs):
        return api_key_client.post(url, dict(action=action, project_id=str(item.project_id), **kwargs), format="json")

    def create(offset):
        return post(
            "create",
            name=f"Sprint {offset}",
            capacity=5,
            start=str(today + timedelta(days=offset)),
            end=str(today + timedelta(days=offset + 5)),
        )

    assert create(0).status_code == 404
    ProjectMember.objects.filter(project=item.project).update(role=20)
    first = create(0).json()["id"]
    assert create(2).status_code == 400
    second = create(7).json()["id"]
    args = dict(cycle_id=first, item_id=str(item.id))
    assert post("add", points=8, **args).status_code == 200
    assert post("add", points=8, **args).status_code == 400
    row = api_key_client.get(url).json()["rows"][0]
    assert row["over"] and row["chart"][-1]["remaining"] == 8
    assert post("estimate", points=3, **args).status_code == 200
    assert post("carry", target_id=first, **args).status_code == 400
    assert post("carry", target_id=second, **args).status_code == 200
    assert str(CycleIssue.objects.get(issue=item).cycle_id) == second
    old, new = api_key_client.get(url).json()["rows"]
    assert old["carried"] == 1 and new["points"] == 3 and old["points"] == 0


def test_delivery_time(item, api_key_client):
    from django.utils import timezone
    from datetime import timedelta
    from plane.db.models.issue import EngineeringSession

    url = API + "time/"

    def post(action, **kwargs):
        return api_key_client.post(url, dict(action=action, item_id=str(item.pk), **kwargs), format="json")

    start = (timezone.now() - timedelta(hours=1)).isoformat()
    entry = post("log", start=start, minutes=30).json()
    assert post("log", start=start, minutes=10).status_code == 400
    assert post("log", start=timezone.now().isoformat(), minutes=1).status_code == 400
    session = api_key_client.post(API + "agents/", dict(item_id=str(item.pk), agent="Test"), format="json").json()["id"]
    for gap, expected in [(180, 0), (40, 40)]:
        EngineeringSession.objects.filter(pk=session).update(updated_at=timezone.now() - timedelta(seconds=gap))
        assert post("pulse", session_id=session).json()["seconds"] == expected
    totals = api_key_client.get(url).json()
    assert (totals["manual"], totals["agent"], totals["total"]) == (1800, 40, 1840)
    assert post("remove", entry_id=entry["id"]).status_code == 200
    assert api_key_client.get(url).json()["manual"] == 0


def test_release_notes(item, api_key_client):
    from plane.db.models.issue import EngineeringMilestone

    url = API + "releases/"

    def post(action, **kwargs):
        return api_key_client.post(url, dict(action=action, project_id=str(item.project_id), **kwargs), format="json")

    ProjectMember.objects.filter(project=item.project).update(role=20)
    m = EngineeringMilestone.objects.create(
        project=item.project, name="Launch", start_date=date.today(), target_date=date.today()
    )
    EngineeringItem.objects.create(issue=item, milestone=m)
    rid = post("draft", milestone_id=str(m.pk), version="v1").json()["id"]
    assert post("publish", release_id=rid).status_code == 400
    item.state = State.objects.get(group="completed")
    item.save()
    assert post("publish", release_id=rid).status_code == 200
    Issue.objects.filter(pk=item.pk).update(name="Changed after release")
    args = dict(release_id=rid, environment="prod", status="succeeded")
    assert post("deployment", url="http://example.org", **args).status_code == 400
    for _ in range(2):
        assert post("deployment", url="https://example.org/run", **args).status_code == 200
    row = api_key_client.get(url).json()["rows"][0]
    assert "Review order" in row["notes"] and len(row["deployments"]) == 1


def test_visual_rule(item, api_key_client):
    from plane.db.models import Notification

    ProjectMember.objects.filter(project=item.project).update(role=20)
    Issue.objects.filter(pk=item.pk).update(priority="low", target_date=date(2020, 1, 1))

    def post(**kwargs):
        return api_key_client.post(API + "rules/", kwargs, format="json")

    spec = dict(trigger="overdue", action="high", group_filter="backlog", notify=True)
    rule = post(project_id=str(item.project_id), priority_filter="medium", **spec).json()
    assert rule["match_count"] == 0
    rid = rule["id"]
    assert post(rule_id=rid, priority_filter="low", **spec).json()["match_count"] == 1
    assert post(rule_id=rid, enabled=True).status_code == 200
    assert post(rule_id=rid, **spec).status_code == 400
    refresh_engineering()
    refresh_engineering()
    assert Notification.objects.filter(entity_identifier=item.pk).count() == 1


def test_delivery_pages(item, client, create_user):
    ProjectMember.objects.filter(project=item.project).update(role=20)
    client.force_login(create_user)
    assert (
        client.post(
            API.replace("/v1", "") + "time/",
            dict(action="log", item_id=str(item.pk), start="2020-01-01T10:30", minutes=30),
        ).status_code
        == 302
    )
    for view in ["sprints/", "time/", "releases/", ""]:
        response = client.get(API.replace("/v1", "") + view)
        assert response.status_code == 200
        assert b"Workflows" in response.content


def test_insights(item, client, create_user):
    from plane.db.models.issue import (
        IssueComment,
        EngineeringView,
        EngineeringMilestone,
        EngineeringRelease,
        IssueAssignee,
    )

    client.force_login(create_user)
    url = API.replace("/v1", "") + "insights/"
    pid = str(item.project_id)
    IssueAssignee.objects.create(project=item.project, issue=item, assignee=create_user)
    IssueComment.objects.create(
        project=item.project, issue=item, actor=create_user, comment_html="<p>Unique audit note</p>"
    )
    kit = dict(action="apply", project=pid, kit="Pilot", start="2027-01-01")
    assert client.post(url, kit).status_code == 404
    ProjectMember.objects.filter(project=item.project).update(role=20)
    for _ in range(2):
        assert client.post(url, kit).status_code == 302
    assert EngineeringItem.objects.filter(is_epic=True).count() == 3
    assert EngineeringMilestone.objects.count() == 3
    EngineeringRelease.objects.create(
        project=item.project, version="Unique version", milestone=EngineeringMilestone.objects.first()
    )
    for tab in ["today", "reports", "load", "kits", "history", "find"]:
        response = client.get(url, dict(tab=tab, project=pid))
        assert response.status_code == 200
    for q, expected in [
        ("unique", b"Unique audit note"),
        ("unique", b"Unique version"),
        ("pilot", b"Milestone"),
        ("DEMO-1", b"Review order"),
    ]:
        assert expected in client.get(url, dict(tab="find", q=q)).content
    assert b"Applied Pilot" in client.get(url, dict(tab="history")).content
    assert client.post(url, dict(action="save", name="My work", scope="mine", project=pid)).status_code == 302
    assert EngineeringView.objects.get().filters["scope"] == "mine"
    assert b"My work" in client.get(url).content
    ProjectMember.objects.filter(project=item.project).update(is_active=False)
    assert b"Unique audit note" not in client.get(url, dict(tab="find", q="Unique")).content
    assert b"Applied Pilot" not in client.get(url, dict(tab="history")).content
    assert client.post(url, dict(action="remove", name="My work")).status_code == 302
    assert not EngineeringView.objects.exists()


def test_linked_checks(item, client, create_user, monkeypatch):
    import json
    import hmac
    from plane.api.views.github_events import hook_secret
    from plane.db.models.issue import EngineeringBuild

    repo = "example/demo"
    monkeypatch.setenv("PLANE_HOOKS", json.dumps({repo: str(item.project_id)}))
    EngineeringItem.objects.create(issue=item, pull_request=PR)
    sha = "a" * 40
    run = dict(
        name="Build",
        head_sha=sha,
        head_repository=dict(full_name=repo),
        status="completed",
        conclusion="failure",
        updated_at="2026-12-27T00:00:00Z",
        pull_requests=[dict(number=42, head=dict(sha=sha, repo=dict(id=1)))],
    )

    def send():
        data = json.dumps(dict(repository=dict(id=1, full_name=repo, private=True), workflow_run=run)).encode()
        sig = hmac.digest(hook_secret(repo).encode(), data, "sha256").hex()
        return client.post(
            "/api/engineering/github/",
            data,
            content_type="application/json",
            HTTP_X_GITHUB_EVENT="workflow_run",
            HTTP_X_HUB_SIGNATURE_256="sha256=" + sig,
        )

    assert send().status_code == 204
    run.update(updated_at="2026-12-26T00:00:00Z", conclusion="success")
    assert send().status_code == 204
    assert EngineeringBuild.objects.get().status == "failure"
    run.update(pull_requests=[], name="Main branch")
    assert send().status_code == 204
    assert EngineeringBuild.objects.get(pull_request="").name == "Main branch"
    client.force_login(create_user)
    assert b"failure" in client.get(API.replace("/v1", "")).content


def test_daily_load_and_cycle(item, create_user, client):
    from datetime import timedelta
    from django.utils import timezone
    from plane.db.models.issue import IssueActivity, IssueAssignee

    client.force_login(create_user)
    url = API.replace("/v1", "") + "insights/"
    now = timezone.now()
    item.target_date = now.date()
    item.save()
    for i in (item, Issue.objects.create(project=item.project, name="Overlap", target_date=item.target_date)):
        IssueAssignee.objects.create(project=i.project, issue=i, assignee=create_user)
    assert b"Due today" in client.get(url, dict(scope="mine")).content
    assert b'class="over"' in client.get(url, dict(tab="load", capacity=1)).content
    record = IssueActivity.objects.create(
        issue=item,
        project=item.project,
        field="state",
        actor=create_user,
        new_identifier=State.objects.get(project=item.project, group="started").pk,
    )
    IssueActivity.objects.filter(pk=record.pk).update(created_at=now - timedelta(days=3))
    item.state = State.objects.get(project=item.project, group="completed")
    item.save()
    report = client.get(url, dict(tab="reports"))
    assert report.context["cycle"] == 3 and report.context["throughput"] == 1
    assert b"Review order" not in client.get(url).content


HUB = API.replace("/v1", "") + "hub/"


def test_hub_pages(item, client, create_user, monkeypatch):
    import json
    from plane.db.models.issue import EngineeringPanel, EngineeringPortal

    client.force_login(create_user)
    p = item.project
    monkeypatch.setenv("PLANE_HOOKS", json.dumps({"example/demo": str(p.pk)}))
    for page in ("dashboard", "docs", "github", "portal", "graph", "alerts"):
        response = client.get(HUB, {"page": page})
        assert response.status_code == 200 and b"commands" in response.content
    data = dict(project_id=p.pk)

    def post(action, **kw):
        return client.post(HUB, dict(**data, action=action, **kw)).status_code

    assert post("panel", name="Launch", widgets=["status", "delivery"]) == 302
    panel = EngineeringPanel.objects.get()
    assert client.get(HUB, dict(panel=panel.pk)).context["chosen"] == panel.widgets
    assert post("branch", item=item.pk) == 404
    assert post("document", url="https://appflowy.io/path", title="Brief") == 404
    ProjectMember.objects.filter(project=p).update(role=20)
    assert post("document", url="https://appflowy.io.example.org/path", title="Fake") == 400
    assert post("document", url="https://appflowy.io/path", title="Brief", item=item.pk) == 302
    assert b"Brief" in client.get(HUB, dict(page="docs")).content
    assert b"Brief" in client.get(API.replace("/v1", "")).content
    assert post("branch", item=item.pk) == 302
    assert post("connect", item=item.pk, number=11, direction="import") == 302
    assert post("publish", title="Public", viewers=create_user.email, summary="Ship", progress=40) == 400
    create_user.is_email_verified = True
    create_user.save()
    assert post("publish", title="Public", viewers=create_user.email, summary="Ship", progress=40) == 302
    url = f"/api/engineering/progress/{EngineeringPortal.objects.get().pk}/"
    page = client.get(url)
    assert b"Ship" in page.content and b"Review order" not in page.content
    assert client.post(url).status_code == 405
    client.logout()
    assert client.get(url).status_code in (401, 403)
    client.force_login(create_user)
    assert post("revoke") == 302 and client.get(url).status_code == 404


def test_notifications(item, create_user, client, monkeypatch):
    from django.utils import timezone
    from datetime import timedelta
    from plane.bgtasks.engineering_notifications import deliver
    from plane.db.models.issue import EngineeringSubscription

    create_user.is_email_verified = True
    create_user.user_timezone = "UTC"
    create_user.save()
    client.force_login(create_user)
    p = item.project
    ProjectMember.objects.filter(project=p).update(role=20)
    hook = "https://hooks.slack.com/services/TEST/TEST/PLACEHOLDER"
    for channel, frequency in (("email", "daily"), ("slack", "changes")):
        assert (
            client.post(HUB, dict(action=channel, frequency=frequency, project_id=p.pk, webhook=hook)).status_code
            == 302
        )
        sub = EngineeringSubscription.objects.get(channel=channel)
        assert hook not in sub.secret
        now = timezone.now().replace(hour=12) + timedelta(days=1)
        sub.last_sent = now - timedelta(days=2)
        sub.save()
        with (
            patch(
                "plane.bgtasks.engineering_notifications.get_email_configuration",
                return_value=("example.org", "", "", "587", "1", "0", "plane@example.org"),
            ),
            patch("plane.bgtasks.engineering_notifications.get_connection"),
            patch("plane.bgtasks.engineering_notifications.EmailMessage") as mail,
            patch(
                "plane.bgtasks.engineering_notifications.requests.post", return_value=Mock(status_code=200, text="ok")
            ) as slack,
        ):
            mail.return_value.send.return_value = 1
            deliver(sub.pk, now)
            deliver(sub.pk, now)
            assert mail.call_count == int(channel == "email")
            assert slack.call_count == int(channel == "slack")
    ProjectMember.objects.filter(project=p).update(is_active=False)
    deliver(sub.pk, now)
    assert not EngineeringSubscription.objects.filter(pk=sub.pk).exists()


def test_graph_and_triggers(item, create_user):
    from plane.api.views.hub import graph
    from plane.db.engineering import candidates
    from plane.db.models.issue import IssueRelation, EngineeringBuild, EngineeringRule
    from datetime import timedelta
    from django.utils import timezone

    p = item.project
    after = Issue.objects.create(project=p, name="Finish")
    IssueRelation.objects.create(project=p, issue=after, related_issue=item, relation_type="blocked_by")
    assert graph([item, after])["chain"] == [item, after]
    Issue.objects.filter(pk=item.pk).update(
        target_date=timezone.localdate() + timedelta(days=1), updated_at=timezone.now() - timedelta(days=20)
    )
    EngineeringItem.objects.create(issue=item, pull_request=PR)
    EngineeringBuild.objects.create(
        project=p,
        kind="check_run",
        name="Test",
        status="failure",
        observed=timezone.now(),
        sha="a" * 40,
        pull_request=PR,
    )
    for trigger in ["failed_ci", "due_soon", "stale"]:
        rule = EngineeringRule.objects.create(project=p, trigger=trigger, action="urgent", created_by=create_user)
        assert list(candidates(rule)) == [item]


def test_remote_conflicts(item, create_user):
    from plane.db.engineering_remote import process
    from plane.db.models.issue import EngineeringRemote

    ProjectMember.objects.filter(project=item.project).update(role=20)
    repo = "example/demo"
    row = EngineeringRemote.objects.create(
        issue=item,
        project=item.project,
        repository=repo,
        owner=create_user,
        number=5,
        direction="import",
        branch="plane/DEMO-1-build",
    )
    remote = {"title": "Imported", "state": "closed"}

    def dispatch(repo, action, **kwargs):
        if action == "write":
            remote.update(kwargs["values"])
        return remote.copy()

    def sync():
        process(row.pk, {repo: str(item.project_id)}, dispatch)
        row.refresh_from_db()
        item.refresh_from_db()

    sync()
    assert item.name == "Imported" and item.state.group == "completed" and row.branch_ready
    item.name = "Exported"
    item.save()
    sync()
    assert remote["title"] == "Exported"
    item.name = "Local"
    item.save()
    remote["title"] = "Other"
    sync()
    assert row.status.startswith("Conflict") and item.name == "Local" and remote["title"] == "Other"


def test_confirm_digest(item, create_user, client):
    from plane.db.models.issue import EngineeringSubscription
    from plane.license.utils.encryption import decrypt_data

    create_user.is_email_verified = False
    create_user.save()
    client.force_login(create_user)
    with patch("plane.api.views.hub.send_mail") as mail:
        assert client.post(HUB, dict(project_id=item.project_id, action="verify")).status_code == 302
        code = mail.call_args.args[-1].split()[-1]
    form = dict(project_id=item.project_id, action="email", frequency="weekly", code=code)
    assert client.post(HUB, form).status_code == 302
    assert decrypt_data(EngineeringSubscription.objects.get().secret) == create_user.email
    assert client.post(HUB, form).status_code == 400


def test_account_catalog(item, create_user, client, monkeypatch):
    from plane.db.engineering_remote import bridge, process
    from plane.db.models.issue import EngineeringRemote
    import json

    user = str(create_user.pk)
    repo = "example/future"
    monkeypatch.setenv("PLANE_GITHUB_OPERATOR", user)
    monkeypatch.setenv("PLANE_GITHUB_WORKSPACE", item.project.workspace.slug)
    ProjectMember.objects.filter(project=item.project).update(role=20)
    client.force_login(create_user)
    with patch("builtins.input", return_value=json.dumps(dict(operator=user, catalog={repo: 77}))):
        bridge()
    assert repo.encode() in client.get(HUB, dict(page="github")).content
    form = dict(action="branch", item=item.pk, project_id=item.project_id, repository=repo)
    assert client.post(HUB, form).status_code == 302
    row = EngineeringRemote.objects.get()
    assert row.repository_id == 77
    call = Mock()
    process(row.pk, {repo: 78}, call, user)
    call.assert_not_called()
    process(row.pk, {repo: 77}, call, user)
    call.assert_called_once()
    monkeypatch.setenv("PLANE_GITHUB_OPERATOR", "other")
    assert repo.encode() not in client.get(HUB, dict(page="github")).content
    assert client.post(HUB, form).status_code == 400


def test_shipping_pages(item, client, create_user):
    from plane.api.views.shipping import match_repo
    from plane.db.models.issue import EngineeringRule, EngineeringRun, EngineeringEvent, EngineeringBuild
    from plane.db.engineering import run_checked
    from django.utils import timezone

    client.force_login(create_user)
    p = item.project
    data = {"project_id": p.pk}
    assert match_repo(p, ["owner/demo"], None) == "owner/demo"
    assert match_repo(p, ["owner/demo", "other/demo"], None) is None
    assert match_repo(p, ["owner/demo"], "owner/old") is None
    assert (
        client.post(HUB, dict(data, action="template_item", kind="Bug", name="Example", priority="high")).status_code
        == 404
    )
    ProjectMember.objects.filter(project=p).update(role=20)
    EngineeringItem.objects.create(issue=item, pull_request=PR, pull_state="open")
    EngineeringBuild.objects.create(
        project=p,
        pull_request=PR,
        sha="a" * 40,
        kind="workflow_run",
        name="Build",
        status="success",
        observed=timezone.now(),
    )
    for page in ["actions", "ready", "updates", "runs", "forms"]:
        response = client.get(HUB, dict(data, page=page))
        assert response.status_code == 200
        if page == "ready":
            assert b"No current CI evidence" in response.content
    assert (
        client.post(
            HUB, dict(data, action="template_item", kind="Bug", name="Example", priority="high", answer0="<script>")
        ).status_code
        == 302
    )
    assert "&lt;script&gt;" in Issue.objects.get(name="Example").description_html
    rule = EngineeringRule.objects.create(
        project=p, created_by=create_user, trigger="overdue", action="urgent", enabled=True
    )
    Issue.objects.filter(pk=item.pk).update(target_date=date(2001, 1, 1))
    with patch("plane.db.engineering.apply_rule", side_effect=ValueError("private")):
        run_checked(rule, item.pk)
    failure = EngineeringEvent.objects.get(source="Rule failure")
    assert "private" not in failure.summary
    assert b"Retry" in client.get(HUB, dict(data, page="runs")).content
    for _ in range(2):
        assert client.post(HUB, dict(data, action="retry_rule", event=failure.pk)).status_code == 302
    assert EngineeringRun.objects.filter(rule=rule).count() == 1


def test_upstream_report():
    from plane.bgtasks.engineering import upstream_report

    get = Mock(
        side_effect=[{"tag_name": "v1.6.0"}, {"files": [{"filename": "apps/api/plane/urls.py"}], "status": "ahead"}]
    )
    assert upstream_report(get)["paths"] == ["apps/api/plane/urls.py"]
    assert (
        "Incomplete"
        in upstream_report(
            Mock(side_effect=[{"tag_name": "v1.6.0"}, {"files": [{"filename": "foo"}] * 300, "status": "ahead"}])
        )["status"]
    )


DESK = API.replace("/v1", "") + "desk/"


def test_desk_permissions_and_workflows(item, client, create_user, monkeypatch):
    from plane.db.models.issue import EngineeringPolicy, EngineeringCapacity

    monkeypatch.setenv("WEB_URL", "https://plane.example")
    client.force_login(create_user)
    p = item.project
    data = dict(project_id=p.pk)

    def post(action, **kw):
        return client.post(DESK, dict(data, action=action, **kw))

    assert post("schedule", schedule="daily").status_code == 403
    assert post("limit", limit=3).status_code == 302
    assert EngineeringCapacity.objects.get().daily_limit == 3
    ProjectMember.objects.filter(project=p).update(role=20)
    for page in ["inbox", "timeline", "capacity", "item", "roles", "reports", "calendar", "summary"]:
        r = client.get(DESK, dict(data, page=page, item=item.pk))
        assert r.status_code == 200, page
    assert post("role", name="Planner", members=[create_user.pk], grants=["classify", "report"]).status_code == 302
    assert post("role", name="Bad", members=[create_user.pk], grants=["admin"]).status_code == 400
    states = [State.objects.get(project=p, group=g).pk for g in ("backlog", "started", "completed")]
    assert post("type", name="Build", step=states).status_code == 302
    kind = next(iter(EngineeringPolicy.objects.get().workflows))
    ProjectMember.objects.filter(project=p).update(role=15)
    assert post("type", name="Build", step=states).status_code == 403
    assert post("classify", item=item.pk, type=kind).status_code == 302
    assert post("advance", item=item.pk, target=states[2]).status_code == 400
    assert post("advance", item=item.pk, target=states[1]).status_code == 302
    item.refresh_from_db()
    assert item.state_id == states[1]
    assert post("schedule", schedule="weekly").status_code == 302
    for fmt in ["csv", "pdf"]:
        response = client.get(DESK, dict(data, page="reports", download=fmt))
        assert b"Review order" in response.content if fmt == "csv" else response.content.startswith(b"%PDF")
    assert post("schedule", schedule="off").status_code == 302
    assert not EngineeringPolicy.objects.get().snapshot


def test_dependency_move(item, create_user, client):
    from plane.db.models.issue import IssueRelation

    p = item.project
    ProjectMember.objects.filter(project=p).update(role=20)
    client.force_login(create_user)
    child = Issue.objects.create(project=p, name="Release", start_date=date(2096, 2, 1), target_date=date(2096, 2, 3))
    IssueRelation.objects.create(project=p, issue=child, related_issue=item, relation_type="blocked_by")
    data = dict(project_id=p.pk, action="move", item=item.pk, date="2096-02-10")
    preview = client.post(DESK, data)
    assert len(preview.context["changes"]) == 2
    assert client.post(DESK, dict(data, confirm="fake")).status_code == 400
    assert client.post(DESK, dict(data, confirm=preview.context["signature"])).status_code == 302
    child.refresh_from_db()
    assert child.target_date == date(2096, 2, 13)
    assert client.post(DESK, dict(data, confirm=preview.context["signature"])).status_code == 400
    IssueRelation.objects.create(project=p, issue=item, related_issue=child, relation_type="blocked_by")
    assert client.post(DESK, data).status_code == 400


def test_desk_import(item, create_user, monkeypatch):
    from plane.db.engineering_remote import ingest

    ProjectMember.objects.filter(project=item.project).update(role=20)
    monkeypatch.setenv("PLANE_GITHUB_OPERATOR", str(create_user.pk))
    monkeypatch.setenv("PLANE_GITHUB_WORKSPACE", item.workspace.slug)
    batch = dict(
        project=str(item.project_id),
        code="DEMO",
        repository="demo/test",
        repo_id=77,
        issues=[[1, 23, item.name], [2, 24, "New bug"]],
        commits=[[item.sequence_id, "a" * 40]],
    )
    ingest(batch)
    ingest(batch)
    assert Issue.objects.filter(project=item.project).count() == 2
    assert IssueLink.objects.filter(project=item.project).count() == 3


def test_desk_calendar(item, create_user):
    from plane.bgtasks.desk_calendar import sync
    from plane.db.models.issue import EngineeringCalendar
    from plane.license.utils.encryption import encrypt_data

    row = EngineeringCalendar.objects.create(project=item.project, owner=create_user, credential=encrypt_data("test"))
    with (
        patch("plane.bgtasks.desk_calendar.exchange", return_value={"access_token": "test"}),
        patch("plane.bgtasks.desk_calendar.requests.request") as send,
    ):
        send.return_value.json.return_value = {"id": "calendar-id"}
        sync(row)
        sync(row)
        assert send.call_count == 2
        assert row.events[item.pk.hex]["end"]["date"] == "2096-02-01"
        Issue.objects.filter(pk=item.pk).update(target_date=None)
        sync(row)
        assert send.call_args.args[0] == "DELETE"


def test_desk_branching(item, create_user):
    from plane.api.views.engineering import configure
    from plane.db.engineering import apply_rule
    from plane.db.models.issue import EngineeringRule

    ProjectMember.objects.filter(project=item.project).update(role=20)
    pk = configure(
        create_user,
        item.workspace.slug,
        dict(project_id=item.project_id, trigger="overdue", action="urgent", condition="critical", otherwise="high"),
    )
    EngineeringRule.objects.filter(pk=pk).update(enabled=True)
    other = Issue.objects.create(project=item.project, name="Other")
    for i, priority, expected in [(item, "low", "high"), (other, "high", "urgent")]:
        Issue.objects.filter(pk=i.pk).update(priority=priority, target_date=date(2000, 1, 1))
        apply_rule(pk, i.pk)
        i.refresh_from_db()
        assert i.priority == expected


def test_calendar_consent_state(item, client, create_user, monkeypatch):
    from urllib.parse import urlsplit, parse_qs
    from plane.bgtasks import desk_calendar
    from plane.db.models.issue import EngineeringCalendar

    monkeypatch.setenv("WEB_URL", "https://plane.example")
    monkeypatch.setenv("PLANE_CALENDAR_CLIENT_ID", "test")
    monkeypatch.setenv("PLANE_CALENDAR_CLIENT_SECRET", "test-only")
    client.force_login(create_user)
    consent = client.post(DESK, dict(project_id=item.project_id, action="connect"))
    query = parse_qs(urlsplit(consent.url).query)
    assert query["scope"] == [desk_calendar.SCOPE]
    with patch.object(
        desk_calendar, "exchange", return_value={"refresh_token": "temporary", "scope": desk_calendar.SCOPE}
    ) as exchange:
        params = dict(page="calendar", code="code", state=query["state"][0])
        assert client.get(DESK, params).status_code == 302
        assert client.get(DESK, params).status_code == 400
        assert exchange.call_count == 1
        assert EngineeringCalendar.objects.get().credential != "temporary"
    assert client.post(DESK, dict(project_id=item.project_id, action="disconnect")).status_code == 302
    assert not EngineeringCalendar.objects.exists()


def test_scheduled_snapshot(item):
    from plane.db.desk import generate_reports, export_csv
    from plane.db.models.issue import EngineeringPolicy
    from django.utils import timezone
    from datetime import timedelta

    p = EngineeringPolicy.objects.create(project=item.project, schedule="weekly")
    generate_reports()
    p.refresh_from_db()
    assert len(p.snapshot) == 1
    Issue.objects.create(project=item.project, name="=COMMAND()")
    generate_reports()
    p.refresh_from_db()
    assert len(p.snapshot) == 1
    p.generated = timezone.localdate() - timedelta(days=8)
    p.save()
    generate_reports()
    p.refresh_from_db()
    assert b"'=COMMAND()" in export_csv(p.snapshot)
