# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from collections import defaultdict
from datetime import timedelta
from math import ceil
from zoneinfo import ZoneInfo

from django.utils import timezone
from rest_framework import serializers

from plane.api.views.engineering import accessible, visible_projects
from plane.db.engineering import key
from plane.db.models.issue import EngineeringMilestone


def rank(item):
    return (
        not item.blocked,
        {"urgent": 0, "high": 1, "medium": 2, "low": 3}.get(item.priority, 4),
        item.target_date is None,
        item.target_date,
        item.sequence_id,
    )


def source(item):
    return dict(
        id=str(item.id),
        key=key(item),
        name=item.name,
        state=item.state.name if item.state else "",
        blocked=item.blocked,
        priority=item.priority,
        due=item.target_date.isoformat() if item.target_date else None,
    )


def portfolio(user, slug, params):
    projects = visible_projects(user, slug)
    if params.get("project_id"):
        projects = projects.filter(pk=serializers.UUIDField().run_validation(params["project_id"]))
    groups = defaultdict(list)
    releases = defaultdict(list)
    for m in EngineeringMilestone.objects.filter(project__in=projects, archived=False).order_by("target_date", "name"):
        releases[m.project_id].append(m)
    for i in (
        accessible(user, slug)
        .filter(project__in=projects)
        .exclude(state__group="cancelled")
        .exclude(engineering__is_epic=True)
    ):
        groups[i.project_id].append(i)
    rows = []
    for p in projects.order_by("identifier"):
        today = timezone.localdate(timezone=ZoneInfo(p.timezone))
        items = groups[p.id]
        recent = sum(
            bool(
                i.completed_at
                and i.completed_at >= timezone.now() - timedelta(days=28)
                and i.state
                and i.state.group == "completed"
            )
            for i in items
        )
        buckets = defaultdict(list)
        for i in items:
            buckets[getattr(getattr(i, "engineering", None), "milestone_id", None)].append(i)
        scheduled = {m.pk for m in releases[p.id]}
        other = [i for k, v in buckets.items() if k not in scheduled for i in v]
        remaining = 0
        for m in [*releases[p.id], None]:
            members = buckets[m.id] if m else other
            if not m and not members:
                continue
            pending = sorted([i for i in members if not i.state or i.state.group != "completed"], key=rank)
            blocked = sum(i.blocked for i in pending)
            late = sum(bool(i.target_date and i.target_date < today) for i in pending)
            done = len(members) - len(pending)
            remaining += len(pending)
            forecast = today + timedelta(days=ceil(28 * remaining / recent)) if m and recent and pending else None
            status = (
                "No scope"
                if not members
                else "Complete"
                if not pending
                else "Overdue"
                if late or (m and m.target_date < today)
                else "Blocked"
                if blocked
                else "At risk"
                if forecast and forecast > m.target_date
                else "On track"
                if forecast
                else "No forecast"
            )
            rows.append(
                dict(
                    project=p.identifier,
                    project_id=p.id,
                    name=m.name if m else "Outside active milestones",
                    milestone_id=m.id if m else None,
                    target=m.target_date if m else None,
                    status=status,
                    forecast=forecast,
                    done=done,
                    total=len(members),
                    blocked=blocked,
                    late=late,
                    recent=recent,
                    percent=round(100 * done / len(members)) if members else 0,
                    items=[source(i) for i in pending],
                )
            )
    return {
        "rows": rows,
        "total": sum(r["total"] for r in rows),
        "done": sum(r["done"] for r in rows),
        "blocked": sum(r["blocked"] for r in rows),
        "late": sum(r["late"] for r in rows),
        "project_filter": str(params.get("project_id", "")),
    }
