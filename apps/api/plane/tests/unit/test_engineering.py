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
