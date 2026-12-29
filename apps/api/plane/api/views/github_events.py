# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import hashlib
import hmac
import json
import os
import re
from uuid import UUID

from django.core.exceptions import RequestDataTooBig
from django.db import transaction
from django.http import HttpResponse
from django.utils.crypto import salted_hmac
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from plane.bgtasks.engineering import apply_pull
from plane.db.models import Issue, Project
from plane.db.models.issue import EngineeringBuild, EngineeringDelivery, EngineeringItem


def hook_secret(repo):
    return salted_hmac("engineering.github.v1", repo, algorithm="sha256").hexdigest()


@csrf_exempt
@require_POST
def github_event(request):
    # Only this exact route is public. Never log the payload or accept a repository from headers.
    try:
        raw = request.body
        if len(raw) > 2_000_000:
            return HttpResponse(status=413)
        payload = json.loads(raw)
        repo = payload["repository"]["full_name"]
        project_id = json.loads(os.environ.get("PLANE_HOOKS", "{}")).get(repo)
        if not project_id:
            return HttpResponse(status=403)
        mac = hmac.new(hook_secret(repo).encode(), raw, hashlib.sha256).hexdigest()
        if not hmac.compare_digest("sha256=" + mac, request.headers.get("X-Hub-Signature-256", "")):
            return HttpResponse(status=403)
        if payload["repository"]["private"] is not True:
            return HttpResponse(status=403)
        event = request.headers.get("X-GitHub-Event")
        if event in ("workflow_run", "check_run", "deployment_status"):
            build_event(project_id, repo, event, payload)
            return HttpResponse(status=204)
        if event == "ping":
            return HttpResponse(status=204)
        if event != "pull_request" or payload["action"] not in (
            "opened",
            "edited",
            "reopened",
            "synchronize",
            "closed",
            "ready_for_review",
        ):
            return HttpResponse(status=204)
        pr = payload["pull_request"]
        if (pr["head"]["repo"] or {}).get("full_name") != repo or pr["base"]["repo"]["full_name"] != repo:
            return HttpResponse(status=204)
        number = int(pr["number"])
        when = parse_datetime(pr["updated_at"])
        status = "merged" if pr.get("merged") else pr["state"]
        if not when or not is_aware(when) or number < 1 or status not in ("merged", "closed", "open"):
            return HttpResponse(status=400)
        delivery = UUID(request.headers["X-GitHub-Delivery"])
        title = pr["title"] + " " + pr["head"]["ref"]
    except (RequestDataTooBig, KeyError, ValueError, TypeError, AttributeError, RecursionError):
        return HttpResponse(status=400)
    receive(
        project_id,
        repo,
        number,
        when,
        status,
        delivery,
        mac,
        title,
        pr["head"].get("sha"),
        pr.get("merge_commit_sha") if pr.get("merged") else None,
    )
    return HttpResponse(status=204)


@transaction.atomic
def receive(project_id, repo, number, when, status, delivery, digest, title, head=None, merge=None):
    project = (
        Project.objects.select_for_update().filter(pk=project_id, archived_at=None, workspace__deleted_at=None).first()
    )
    if not project:
        return
    history = EngineeringDelivery.objects
    if history.filter(pk=delivery).exists() or history.filter(digest=digest).exists():
        return
    if history.filter(repository=repo, number=number, event_time__gt=when).exists():
        return
    history.create(id=delivery, digest=digest, repository=repo, number=number, event_time=when)
    url = f"https://github.com/{repo}/pull/{number}"
    items = Issue.issue_objects.select_for_update(of=("self",)).filter(project=project)
    linked = list(items.filter(engineering__pull_request=url).order_by("pk").values_list("pk", flat=True))
    if not linked and status != "closed":
        refs = set(
            re.findall(rf"(?<![a-z0-9]){re.escape(project.identifier)}-([1-9][0-9]{{0,8}})(?![a-z0-9])", title, re.I)
        )
        if len(refs) != 1:
            return
        item = items.filter(sequence_id=int(refs.pop()), state__group__in=["backlog", "unstarted", "started"]).first()
        if not item:
            return
        config, _ = EngineeringItem.objects.select_for_update().get_or_create(issue=item)
        if config.pull_request or config.discovery_disabled:
            return
        config.pull_request = url
        config.complete_on_merge = False
        config.save(update_fields=["pull_request", "complete_on_merge"])
        linked = [item.pk]
    if head:
        revisions = EngineeringBuild.objects.filter(project=project, pull_request=url)
        revisions.exclude(sha__in=[head, merge]).filter(observed__lte=when).delete()
        save_build(project, url, "revision", "head", head, status, when)
        if merge:
            save_build(project, url, "revision", "merge", merge, status, when)
    for pk in linked:
        apply_pull(pk, url, status)


def save_build(project, url, kind, name, sha, status, when, link=""):
    if not re.fullmatch("[a-f0-9]{40,64}", sha or ""):
        return
    rows = EngineeringBuild.objects.filter(project=project, pull_request=url, kind=kind, name=name[:160])
    if rows.filter(observed__gt=when).exists():
        return
    if (
        rows.filter(observed=when)
        .exclude(status__in=["queued", "requested", "pending", "in_progress", "waiting"])
        .exists()
    ):
        return
    rows.update_or_create(
        project=project,
        pull_request=url,
        kind=kind,
        name=name[:160],
        defaults=dict(sha=sha, status=status[:40], observed=when, url=link),
    )


@transaction.atomic
def build_event(project_id, repo, event, payload):
    data = payload[event]
    project = (
        Project.objects.select_for_update().filter(pk=project_id, archived_at=None, workspace__deleted_at=None).first()
    )
    if not project:
        return
    root = f"https://github.com/{repo}"
    refs = set()
    if event == "deployment_status":
        deployment = payload["deployment"]
        sha = deployment["sha"]
        name = deployment["environment"]
        status = data["state"]
        link = root + "/deployments"
    else:
        if event == "workflow_run" and (data.get("head_repository") or {}).get("full_name") != repo:
            return
        sha = data["head_sha"]
        name = data["name"]
        status = data.get("conclusion") or data["status"]
        link = data.get("html_url") or ""
        if not link.startswith(root + "/") or len(link) > 500:
            link = root + "/actions"
        for pr in data.get("pull_requests", []):
            if pr["head"]["repo"]["id"] == payload["repository"]["id"] and pr["head"]["sha"] == sha:
                refs.add(f"{root}/pull/{int(pr['number'])}")
    when = parse_datetime(
        data.get("updated_at") or data.get("completed_at") or data.get("started_at") or data["created_at"]
    )
    if not when or not is_aware(when) or not re.fullmatch("[a-f0-9]{40,64}", sha):
        return
    revisions = EngineeringBuild.objects.filter(project=project, kind="revision")
    refs.update(revisions.filter(sha=sha).values_list("pull_request", flat=True))
    if not refs and event in ("workflow_run", "deployment_status"):
        # Keep the latest unassociated event per workflow or environment.
        save_build(project, "", event, name, sha, status, when, link)
    for url in refs:
        if not EngineeringItem.objects.filter(issue__project=project, pull_request=url).exists():
            continue
        if revisions.filter(pull_request=url).exists() and not revisions.filter(pull_request=url, sha=sha).exists():
            continue
        save_build(project, url, event, name, sha, status, when, link)
