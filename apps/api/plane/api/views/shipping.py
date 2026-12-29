# SPDX-License-Identifier: AGPL-3.0-only
"""Project-scoped delivery evidence. Missing signals never count as a pass."""

import re
from collections import defaultdict
from django.core.cache import cache
from django.shortcuts import get_object_or_404
from django.utils.html import format_html_join
from rest_framework import serializers
from plane.db.engineering import run_checked, key
from plane.db.models import Issue, Label
from plane.db.models.issue import (
    EngineeringBuild,
    EngineeringMilestone,
    EngineeringRun,
    EngineeringRule,
    EngineeringEvent,
    IssueLabel,
)

FORMS = {
    "Bug": ("Steps to reproduce", "Expected result", "Actual result", "Regression test"),
    "Feature": ("User need", "Acceptance criteria", "Out of scope", "Verification"),
    "Maintenance": ("Reason", "Affected services", "Procedure", "Validation"),
    "Deployment": ("Revision", "Preflight checks", "Rollout", "Health checks", "Rollback"),
}


def match_repo(project, catalog, configured):
    if configured:
        return configured if configured in catalog else None

    def normalize(value):
        return re.sub("[^a-z0-9]", "", value.lower())

    names = {normalize(project.identifier), normalize(project.name)} - {""}
    matches = [r for r in catalog if normalize(r.split("/")[-1]) in names]
    return matches[0] if len(matches) == 1 else None


def create_from_template(user, project, data):
    kind = serializers.ChoiceField(choices=list(FORMS)).run_validation(data.get("kind"))
    name = serializers.CharField(max_length=255).run_validation(data.get("name"))
    priority = serializers.ChoiceField(choices=["urgent", "high", "medium", "low", "none"]).run_validation(
        data.get("priority")
    )
    fields = [
        (
            heading,
            serializers.CharField(max_length=3000, allow_blank=True).run_validation(data.get(f"answer{index}", "")),
        )
        for index, heading in enumerate(FORMS[kind])
    ]
    body = format_html_join("", "<h3>{}</h3><p>{}</p>", fields)
    item = Issue.objects.create(
        project=project, created_by=user, name=name, description_html=str(body), priority=priority
    )
    label, _ = Label.objects.get_or_create(
        project=project, workspace=project.workspace, name=kind, defaults={"color": "#4759B8"}
    )
    IssueLabel.objects.create(issue=item, project=project, label=label)
    EngineeringEvent.objects.create(
        project=project, issue=item, actor=user, source="User", summary=f"Created from {kind} template"
    )
    return item


def evidence(project, items):
    builds = defaultdict(list)
    for b in EngineeringBuild.objects.filter(project=project).order_by("-observed"):
        builds[b.pull_request].append(b)
    reviews = cache.get(f"engineering-reviews:{project.pk}", {})
    rows = []
    for i in items:
        cfg = getattr(i, "engineering", None)
        url = cfg.pull_request if cfg else ""
        if not url:
            continue
        events = builds[url]
        head = next((b.sha for b in events if b.kind == "revision" and b.name == "head"), None)
        review = reviews.get(url)
        if review and head and review["sha"] != head:
            review = None
            head = None
        sha = head or (review and review["sha"])
        checks = [b for b in events if b.kind in ("workflow_run", "check_run") and sha and b.sha == sha]
        rows.append(
            dict(
                item=i,
                key=key(i),
                url=url,
                state=cfg.pull_state,
                review=review,
                checks=checks,
                events=[b for b in events if b.kind != "revision"],
            )
        )
    return rows, builds[""]


def gates(item, row):
    if item.blocked:
        yield "Unfinished dependency"
    if not item.state or item.state.group != "completed":
        yield "Work incomplete"
    if not row:
        return
    if row["state"] != "merged":
        yield "PR not merged"
    if not row["checks"]:
        yield "No current CI evidence"
    elif any(b.status not in ("success", "neutral", "skipped") for b in row["checks"]) or not any(
        b.status == "success" for b in row["checks"]
    ):
        yield "CI pending or unsuccessful"
    if row["state"] != "merged" and (row["review"] or {}).get("status") != "Approved":
        yield (row["review"] or {}).get("status", "Review unknown")


def readiness(project, items, rows):
    lookup = {r["item"].pk: r for r in rows}
    groups = defaultdict(list)
    for i in items:
        if i.state and i.state.group == "cancelled":
            continue
        mid = getattr(getattr(i, "engineering", None), "milestone_id", None)
        groups[mid].append(i)
    for milestone in [
        *EngineeringMilestone.objects.filter(project=project, archived=False).order_by("target_date"),
        None,
    ]:
        members = groups[milestone.pk if milestone else None]
        if not milestone and not members:
            continue
        flags = [(key(i), i.name, list(gates(i, lookup.get(i.pk)))) for i in members]
        yield dict(
            name=milestone.name if milestone else "Unscheduled work",
            total=len(members),
            flags=[f for f in flags if f[2]],
            linked=sum(i.pk in lookup for i in members),
        )


def history(project, items):
    runs = (
        EngineeringRun.objects.filter(rule__project=project, issue__in=items)
        .select_related("rule", "issue")
        .order_by("-applied_at")
    )
    failures = (
        EngineeringEvent.objects.filter(project=project, issue__in=items, source="Rule failure")
        .select_related("issue")
        .order_by("-occurred")
    )
    failures = list(failures[:100])
    finished = set(runs.filter(issue_id__in=[f.issue_id for f in failures]).values_list("rule_id", "issue_id"))
    enabled = set(EngineeringRule.objects.filter(project=project, enabled=True).values_list("pk", flat=True))
    seen = set()
    for event in failures:
        pair = (int(event.summary.split()[0]), event.issue_id)
        event.retry = pair[0] in enabled and pair not in finished and pair not in seen
        seen.add(pair)
        yield event


def retry(project, items, data):
    event = get_object_or_404(
        EngineeringEvent,
        project=project,
        source="Rule failure",
        issue__in=items,
        pk=serializers.IntegerField().run_validation(data.get("event")),
    )
    rule = get_object_or_404(EngineeringRule, project=project, pk=int(event.summary.split()[0]), enabled=True)
    run_checked(rule, event.issue_id)
