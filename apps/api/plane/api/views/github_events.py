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
from plane.db.models.issue import EngineeringDelivery, EngineeringItem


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
    receive(project_id, repo, number, when, status, delivery, mac, title)
    return HttpResponse(status=204)


@transaction.atomic
def receive(project_id, repo, number, when, status, delivery, digest, title):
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
    for pk in linked:
        apply_pull(pk, url, status)
