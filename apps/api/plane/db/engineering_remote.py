# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Private GitHub bridge. The host supplies operations, never credentials."""

import json
import os
from django.core.cache import cache

from django.db import transaction
from django.db.models import F
from plane.db.engineering import managed_projects
from plane.db.models import Issue, State
from plane.db.models.issue import EngineeringRemote, EngineeringEvent


def current(item):
    return {"title": item.name, "state": "closed" if item.state.group in ("completed", "cancelled") else "open"}


def reconcile(row, item, call):
    if row.branch and not row.branch_ready:
        call("branch", branch=row.branch)
        row.branch_ready = True
        EngineeringEvent.objects.create(
            project=row.project, issue=item, actor=row.owner, source="GitHub", summary="Created branch " + row.branch
        )
    if not row.number:
        return "Branch ready"
    remote = call("read", number=row.number)
    local = current(item)
    if remote == local:
        row.baseline = local
        row.direction = ""
        return "In sync"
    if row.direction == "export" or (not row.direction and row.baseline == remote):
        result = call("write", number=row.number, expected=remote, values=local)
        if result != local:
            row.direction = ""
            row.baseline = {}
            return "Conflict · choose a source again"
        summary = "Exported title and state"
    elif row.direction == "import" or (not row.direction and row.baseline == local):
        if not remote["title"].strip() or len(remote["title"]) > 255:
            return "GitHub title must fit 255 characters"
        if remote["state"] != local["state"]:
            group = "completed" if remote["state"] == "closed" else "unstarted"
            target = State.objects.filter(project=row.project, group=group).order_by("sequence").first()
            if not target and group == "unstarted":
                target = State.objects.filter(project=row.project, group="backlog").first()
            if not target:
                return "Missing matching Plane state"
            item.state = target
        item.name = remote["title"]
        item.updated_by = row.owner
        item.save(disable_auto_set_user=True)
        summary = "Imported title and state"
    else:
        return "Conflict · choose a source again"
    row.baseline = current(item)
    row.direction = ""
    EngineeringEvent.objects.create(
        project=row.project, issue=item, actor=row.owner, source="GitHub", summary=f"{summary} · #{row.number}"
    )
    return "In sync"


@transaction.atomic
def process(pk, mapping, dispatch, operator=None):
    row = (
        EngineeringRemote.objects.select_for_update(skip_locked=True, of=("self",))
        .select_related("project__workspace", "owner")
        .filter(pk=pk)
        .first()
    )
    if not row:
        return
    if (
        (not operator and mapping.get(row.repository) != str(row.project_id))
        or (
            operator
            and (
                str(row.owner_id) != operator
                or row.project.workspace.slug != os.getenv("PLANE_GITHUB_WORKSPACE")
                or not row.repository_id
                or mapping.get(row.repository) != row.repository_id
            )
        )
        or not managed_projects(row.owner, row.project.workspace.slug).filter(pk=row.project_id).exists()
    ):
        row.status = "Authorization changed · reconnect"
        row.save(update_fields=["status"])
        return
    item = Issue.issue_objects.select_for_update(of=("self",)).filter(pk=row.issue_id, project=row.project).first()
    if not item or not item.state:
        return
    row.status = reconcile(
        row,
        item,
        lambda action, **kwargs: dispatch(row.repository, action, project_code=row.project.identifier, **kwargs),
    )
    row.save()


def bridge():
    config = json.loads(input())
    operator = config["operator"]
    if not operator or operator != os.getenv("PLANE_GITHUB_OPERATOR"):
        raise PermissionError("Operator mismatch")
    mapping = config["catalog"]
    cache.set("engineering-private:" + operator, config.get("private", []), timeout=1800)
    cache.set("engineering-github:" + operator, mapping, timeout=1800)

    def dispatch(repo, action, **params):
        print(json.dumps(dict(repo=repo, action=action, **params)), flush=True)
        result = json.loads(input())
        if not result.get("ok"):
            raise RuntimeError("Host declined operation")
        return result["data"]

    for pk in EngineeringRemote.objects.filter(project_id=F("issue__project_id")).values_list("pk", flat=True):
        try:
            process(pk, mapping, dispatch, operator)
        except Exception:
            EngineeringRemote.objects.filter(pk=pk).update(status="Sync failed · check access and retry")
    print('{"done":true}', flush=True)
