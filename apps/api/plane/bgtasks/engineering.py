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

from plane.db.models import Issue, IssueLink, Project, State
from plane.db.models.issue import EngineeringItem, EngineeringRule
from plane.db.engineering import run_checked, candidates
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


def github_headers(project_id, repo):
    # Private credentials are usable only for the explicitly mapped project and repository.
    key = str(project_id).replace("-", "_").upper()
    headers = {}
    if os.getenv(f"PLANE_GITHUB_REPO_{key}", "").lower() == repo.lower():
        token = os.getenv(f"PLANE_GITHUB_TOKEN_{key}")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


def discover_pulls(project, repo):
    """Only accept unambiguous references from branches in the configured repository."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repo):
        return
    pattern = re.compile(rf"(?<![a-z0-9]){re.escape(project.identifier)}-([1-9][0-9]{{0,8}})(?![a-z0-9])", re.I)
    matches = {}
    for page in range(1, 6):
        response = requests.get(
            f"https://api.github.com/repos/{repo}/pulls",
            params={"state": "open", "per_page": 100, "page": page},
            headers=github_headers(project.id, repo),
            timeout=10,
            allow_redirects=False,
        )
        if response.status_code != 200:
            logger.warning("GitHub discovery returned %s for project %s", response.status_code, project.id)
            return
        for pr in response.json():
            head = pr["head"]
            if (head.get("repo") or {}).get("full_name", "").lower() != repo.lower():
                continue
            refs = set(pattern.findall(f"{pr['title']} {head['ref']}"))
            if len(refs) == 1:
                matches.setdefault(int(refs.pop()), set()).add(int(pr["number"]))
        if "next" not in response.links:
            break
    else:
        # Never choose a PR from an incomplete set.
        return
    for seq, numbers in matches.items():
        if len(numbers) != 1:
            continue
        with transaction.atomic():
            item = (
                Issue.issue_objects.select_for_update(of=("self",))
                .filter(project=project, sequence_id=seq, state__group__in=["backlog", "unstarted", "started"])
                .first()
            )
            if not item:
                continue
            config, _ = EngineeringItem.objects.get_or_create(issue=item)
            if not config.pull_request and not config.discovery_disabled:
                config.pull_request = f"https://github.com/{repo}/pull/{numbers.pop()}"
                config.complete_on_merge = False
                config.save(update_fields=["pull_request", "complete_on_merge"])


def sync_pull(pk, url):
    repo, number = PR.fullmatch(url).groups()
    project_id = Issue.issue_objects.values_list("project_id", flat=True).get(pk=pk)
    headers = github_headers(project_id, repo)
    response = requests.get(
        f"https://api.github.com/repos/{repo}/pulls/{number}", headers=headers, timeout=10, allow_redirects=False
    )
    if response.status_code != 200:
        logger.warning("GitHub returned %s for engineering item %s", response.status_code, pk)
        return
    data = response.json()
    apply_pull(pk, url, "merged" if data["merged"] else data["state"])


def apply_pull(pk, url, status):
    repo, number = PR.fullmatch(url).groups()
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
    for project in Project.objects.filter(archived_at=None, workspace__deleted_at=None):
        key = str(project.pk).replace("-", "_").upper()
        repo = os.getenv(f"PLANE_GITHUB_REPO_{key}")
        if repo and os.getenv(f"PLANE_GITHUB_DISCOVER_{key}") == "1":
            try:
                discover_pulls(project, repo)
            except Exception:
                logger.exception("Could not discover pull requests for project %s", project.pk)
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
    for rule in EngineeringRule.objects.filter(
        enabled=True, project__archived_at=None, project__deleted_at=None
    ).order_by("pk"):
        try:
            for pk in candidates(rule).order_by("pk").values_list("pk", flat=True)[:200]:
                run_checked(rule, pk)
        except Exception:
            logger.exception("Could not evaluate engineering rule %s", rule.pk)
    from plane.bgtasks.engineering_notifications import notify

    notify()
    from plane.db.desk import generate_reports
    from plane.bgtasks.desk_calendar import refresh_calendars

    generate_reports()
    refresh_calendars()
    if os.getenv("PLANE_CHECK_UPSTREAM") == "1":
        check_upstream()


def upstream_report(get):
    base = "v1.5.3"
    tag = get("releases/latest")["tag_name"]
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        raise ValueError("Unexpected release tag")
    report = dict(base=base, tag=tag, checked=timezone.now(), paths=[], status="Running the latest stable base")
    if base == tag:
        return report
    diff = get(f"compare/{base}...{tag}")
    files = diff["files"]
    sensitive = (
        "apps/api/plane/db/migrations/",
        "apps/api/plane/api/views/",
        "apps/api/plane/bgtasks/",
        "apps/api/plane/db/models/issue.py",
        "apps/api/plane/celery.py",
        "apps/api/plane/settings/",
        "apps/api/plane/urls.py",
        "apps/api/templates/",
        "apps/web/components/workspace/sidebar/",
        "packages/i18n/",
        "pnpm-",
        "deployments/",
        "apps/api/uv.lock",
        "apps/api/pyproject.toml",
    )
    report["paths"] = sorted(
        {f[k] for f in files for k in ("filename", "previous_filename") if f.get(k, "").startswith(sensitive)}
    )
    report["status"] = (
        "Update available · review sensitive paths"
        if report["paths"]
        else "Update available · no sensitive paths detected"
    )
    if len(files) >= 300 or diff.get("status") != "ahead":
        report["status"] = "Incomplete comparison · manual review required"
    return report


def check_upstream():
    from django.core.cache import cache

    def get(path):
        response = requests.get(
            "https://api.github.com/repos/makeplane/plane/" + path, timeout=10, allow_redirects=False
        )
        response.raise_for_status()
        return response.json()

    if cache.add("engineering-upstream-poll", True, timeout=86400):
        try:
            cache.set("engineering-upstream", upstream_report(get), timeout=172800)
        except Exception:
            cache.set("engineering-upstream-poll", True, timeout=3600)
            logger.exception("Could not compare upstream Plane release")
