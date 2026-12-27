# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import calendar
import logging
import os
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

import requests
from celery import shared_task
from django.db import transaction
from django.utils import timezone

from plane.db.models import Issue, IssueLink, State
from plane.db.models.issue import EngineeringItem
from plane.db.models.state import StateGroup

logger = logging.getLogger("plane.worker")
CADENCES = ("daily", "weekly", "monthly", "quarterly", "yearly")
PR = re.compile(r"https://github\.com/([A-Za-z0-9_-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)")


def next_date(due, cadence, anchor):
    if cadence in ("daily", "weekly"):
        return due + timedelta(days=1 if cadence == "daily" else 7)
    months = {"monthly": 1, "quarterly": 3, "yearly": 12}[cadence]
    year, month = divmod(due.year * 12 + due.month - 1 + months, 12)
    return due.replace(year=year, month=month + 1, day=min(anchor, calendar.monthrange(year, month + 1)[1]))


@transaction.atomic
def repeat_item(pk):
    item = Issue.issue_objects.select_for_update(of=("self",)).filter(pk=pk, state__group="completed").first()
    if not item:
        return
    config = EngineeringItem.objects.select_for_update().get(pk=pk)
    if not config.cadence or config.successor_id:
        return
    today = timezone.localdate(timezone=ZoneInfo(item.project.timezone))
    due = item.target_date or today
    anchor = config.anchor_day or due.day
    while True:
        due = next_date(due, config.cadence, anchor)
        if due > today:
            break
    state = (
        State.objects.filter(project=item.project, group__in=["unstarted", "backlog"])
        .order_by("-default", "sequence")
        .first()
    )
    if not state:
        return
    child = Issue.objects.create(
        project=item.project,
        state=state,
        name=item.name,
        priority=item.priority,
        target_date=due,
        description_html=item.description_html,
        description_json=item.description_json,
        description_binary=item.description_binary,
    )
    for link in item.label_issue.filter(label__deleted_at__isnull=True):
        child.label_issue.create(project=child.project, label_id=link.label_id)
    EngineeringItem.objects.create(issue=child, fields=config.fields, cadence=config.cadence, anchor_day=anchor)
    config.successor = child
    config.cadence = ""
    config.save(update_fields=["successor", "cadence"])


def sync_pull(pk, url):
    repo, number = PR.fullmatch(url).groups()
    project_id = Issue.issue_objects.values_list("project_id", flat=True).get(pk=pk)
    # Private credentials are usable only for the explicitly mapped project and repository.
    key = str(project_id).replace("-", "_").upper()
    headers = {}
    if os.getenv(f"PLANE_GITHUB_REPO_{key}", "").lower() == repo.lower():
        token = os.getenv(f"PLANE_GITHUB_TOKEN_{key}")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    response = requests.get(
        f"https://api.github.com/repos/{repo}/pulls/{number}", headers=headers, timeout=10, allow_redirects=False
    )
    if response.status_code != 200:
        logger.warning("GitHub returned %s for engineering item %s", response.status_code, pk)
        return
    data = response.json()
    status = "merged" if data["merged"] else data["state"]
    with transaction.atomic():
        item = Issue.issue_objects.select_for_update(of=("self",)).get(pk=pk)
        config = EngineeringItem.objects.select_for_update().filter(pk=pk, pull_request=url).first()
        if not config or config.pull_state == "merged":
            return
        target = None
        if status == "open" and item.state and item.state.group in ("backlog", "unstarted"):
            target = StateGroup.STARTED
        if (
            status == "merged"
            and config.complete_on_merge
            and item.state
            and item.state.group not in ("cancelled", "completed")
        ):
            target = StateGroup.COMPLETED
        if target:
            state = State.objects.filter(project=item.project, group=target).order_by("sequence").first()
            if state:
                item.state = state
                item.save(disable_auto_set_user=True)
        IssueLink.objects.get_or_create(
            issue=item, project=item.project, url=url, defaults={"title": f"{repo} #{number}"}
        )
        config.pull_state = status
        config.save(update_fields=["pull_state"])


@shared_task
def refresh_engineering():
    active = EngineeringItem.objects.filter(issue_id__in=Issue.issue_objects.values("pk"))
    for pk in (
        active.filter(issue__state__group="completed", successor=None).exclude(cadence="").values_list("pk", flat=True)
    ):
        try:
            repeat_item(pk)
        except Exception:
            logger.exception("Could not repeat item %s", pk)
    for pk, url in active.exclude(pull_request="").exclude(pull_state="merged").values_list("pk", "pull_request"):
        try:
            sync_pull(pk, url)
        except Exception:
            logger.exception("Could not refresh pull request for item %s", pk)
