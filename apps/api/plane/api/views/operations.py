# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from collections import defaultdict
from datetime import timedelta
from math import ceil
from zoneinfo import ZoneInfo

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError

from plane.api.views.engineering import accessible, visible_projects
from plane.db.engineering import key, managed_projects
from plane.db.models.issue import EngineeringJob, EngineeringMilestone, EngineeringSession

ROLES = {"plan": "Implementation planner", "qa": "QA reviewer", "brief": "Project assistant"}
ACTIVE = ("queued", "running")
CLOSED = ("completed", "cancelled")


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


def visible_jobs(user, slug):
    return (
        EngineeringJob.objects.filter(project__in=visible_projects(user, slug))
        .filter(Q(owner=user) | Q(project__in=managed_projects(user, slug), session__isnull=False))
        .filter(
            Q(session=None)
            | Q(session__issue_id__in=accessible(user, slug).values("pk"), session__issue__project_id=F("project_id"))
        )
    )


def jobs(user, slug, params):
    rows = visible_jobs(user, slug).select_related("project", "session__issue__project")
    if params.get("job_id"):
        rows = rows.filter(pk=serializers.UUIDField().run_validation(params["job_id"]))
    page = Paginator(rows.order_by("-created_at"), 20).get_page(params.get("page", 1))
    ids = {s["id"] for j in page for s in j.sources}
    allowed = {(str(i.pk), i.project_id) for i in accessible(user, slug).filter(pk__in=ids)}
    results = []
    for j in page:
        safe = all((s["id"], j.project_id) in allowed for s in j.sources)
        results.append(
            dict(
                id=j.pk,
                project=j.project.identifier,
                project_id=j.project_id,
                kind=j.kind,
                agent=ROLES[j.kind],
                key=key(j.session.issue) if j.session else "",
                item_id=j.session.issue_id if j.session else None,
                prompt=j.prompt if safe else "",
                status=j.status,
                events=j.events,
                updated=j.updated_at,
                output=j.output if safe else "A source is no longer available.",
                sources=j.sources if safe else [],
                active=j.status in ACTIVE,
                review=j.status == "review",
                can_handoff=safe and j.status == "review" and bool(j.session_id),
            )
        )
    return dict(results=results, page=page.number, pages=page.paginator.num_pages, total=page.paginator.count)


def transition(job, status, user=None, note=""):
    job.status = status
    job.events.append(
        dict(status=status, at=timezone.now().isoformat(), actor=str(user.pk) if user else "worker", note=note)
    )
    job.save()


def release(job, status):
    if job.session_id:
        EngineeringSession.objects.filter(pk=job.session_id, ended_at=None).update(
            status=status, ended_at=timezone.now(), updated_at=timezone.now()
        )


@transaction.atomic
def change_job(user, slug, data, previous=None):
    from plane.api.views.planning import session_change

    action = data.get("action")
    prompt = serializers.CharField(max_length=600, allow_blank=True).run_validation(data.get("prompt", ""))
    uid = serializers.UUIDField()
    if action in ("cancel", "accept", "handoff"):
        j = get_object_or_404(
            visible_jobs(user, slug).select_for_update(of=("self",)), pk=uid.run_validation(data.get("job_id"))
        )
        if action == "cancel" and j.status in (*ACTIVE, "review"):
            release(j, "released")
            transition(j, "cancelled", user, prompt)
        elif action == "accept" and j.status == "review":
            release(j, "finished")
            transition(j, "accepted", user, prompt)
        elif action == "handoff" and j.status == "review" and j.session_id:
            if not prompt:
                raise ValidationError("Add instructions for the next agent.")
            release(j, "finished")
            transition(j, "handed_off", user, prompt)
            result = change_job(
                user,
                slug,
                dict(action="approve", item_id=j.session.issue_id, kind=data.get("kind"), prompt=prompt),
                previous=j,
            )
            return result
        else:
            raise ValidationError("This run has already changed.")
        return dict(id=j.pk, status=j.status)
    if action == "ask":
        project = get_object_or_404(visible_projects(user, slug), pk=uid.run_validation(data.get("project_id")))
        if not prompt:
            raise ValidationError("Enter a question.")
        kind = "brief"
        session_id = None
    elif action == "approve" and data.get("kind") in ("plan", "qa"):
        item = get_object_or_404(
            accessible(user, slug).select_for_update(of=("self",)), pk=uid.run_validation(data.get("item_id"))
        )
        project = item.project
        if not managed_projects(user, slug).filter(pk=project.pk).exists():
            raise PermissionDenied("Project administrator approval is required.")
        if item.labels.filter(name__in=["proposed", "deferred"]).exists():
            raise ValidationError("Confirm or resume this work before assigning it.")
        kind = data["kind"]
        session_id = session_change(user, slug, dict(item_id=item.pk, agent=ROLES[kind], reference="Plane agent"))["id"]
    else:
        raise ValidationError("Choose a supported action and agent.")
    type(user).objects.select_for_update().get(pk=user.pk)
    if EngineeringJob.objects.filter(owner=user, status__in=ACTIVE).count() >= 4:
        raise ValidationError("Wait for an active run to finish.")
    j = EngineeringJob(project=project, session_id=session_id, kind=kind, prompt=prompt, owner=user)
    transition(j, "queued", user, "Handoff from " + str(previous.pk) if previous else "")
    return dict(id=j.pk, status=j.status)
