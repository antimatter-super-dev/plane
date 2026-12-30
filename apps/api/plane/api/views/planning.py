# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from collections import defaultdict
from datetime import timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response

from plane.api.views.base import BaseAPIView
from plane.api.views.engineering import BoardSession, accessible, visible_projects
from plane.api.views.operations import portfolio
from plane.api.views.delivery import (
    sprint_rows,
    sprint_change,
    time_rows,
    time_change,
    release_rows,
    release_change,
    pulse,
)
from plane.db.engineering import key, managed_projects
from plane.db.models import State
from plane.db.models.issue import EngineeringItem, EngineeringMilestone, EngineeringSession

STATUSES = {
    "working": "Working",
    "needs_input": "Needs input",
    "review": "In review",
    "finished": "Finished",
    "released": "Released",
}


def validated(spec, data):
    serializer = spec(data=data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


class MilestoneSpec(serializers.Serializer):
    project_id = serializers.UUIDField()
    milestone_id = serializers.UUIDField(required=False)
    name = serializers.CharField(max_length=120)
    start_date = serializers.DateField()
    target_date = serializers.DateField()
    archived = serializers.BooleanField(default=False)

    def validate(self, attrs):
        if attrs["start_date"] > attrs["target_date"]:
            raise ValidationError("The target date must be on or after the start date.")
        return attrs


@transaction.atomic
def save_milestone(user, slug, data):
    values = validated(MilestoneSpec, data)
    project = get_object_or_404(managed_projects(user, slug).select_for_update(), pk=values.pop("project_id"))
    milestones = EngineeringMilestone.objects.filter(project=project)
    pk = values.pop("milestone_id", None)
    row = get_object_or_404(milestones.select_for_update(), pk=pk) if pk else EngineeringMilestone(project=project)
    if milestones.exclude(pk=row.pk).filter(name__iexact=values["name"]).exists():
        raise ValidationError("This project already has a milestone with that name.")
    for attr, value in values.items():
        setattr(row, attr, value)
    row.save()
    return {
        "id": row.pk,
        "project_id": project.id,
        "name": row.name,
        "archived": row.archived,
        "start_date": row.start_date,
    }


class Assignment(serializers.Serializer):
    item_id = serializers.UUIDField()
    milestone_id = serializers.UUIDField(allow_null=True)


@transaction.atomic
def assign(user, slug, data):
    values = validated(Assignment, data)
    item = get_object_or_404(accessible(user, slug).select_for_update(of=("self",)), pk=values["item_id"])
    milestone = None
    if values["milestone_id"]:
        milestone = get_object_or_404(
            EngineeringMilestone.objects.select_for_update(),
            project=item.project,
            archived=False,
            pk=values["milestone_id"],
        )
    config, _ = EngineeringItem.objects.get_or_create(issue=item)
    config.milestone = milestone
    config.save(update_fields=["milestone"])
    return {"item_id": item.id, "milestone_id": config.milestone_id}


class Window(serializers.Serializer):
    project_id = serializers.UUIDField(required=False)
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)
    archived = serializers.BooleanField(default=False)


def roadmap(user, slug, params):
    options = validated(Window, {k: v for k, v in params.items() if v})
    start = options.get("start", timezone.localdate().replace(day=1))
    end = options.get("end", start + timedelta(days=min(89, (start.max - start).days)))
    days = (end - start).days + 1
    if not 1 <= days <= 732:
        raise ValidationError("Choose a date range of 1 to 732 days.")
    projects = visible_projects(user, slug)
    if "project_id" in options:
        projects = projects.filter(pk=options["project_id"])
    admins = set(managed_projects(user, slug).values_list("id", flat=True))
    milestones = EngineeringMilestone.objects.filter(
        project__in=projects, archived=options["archived"], start_date__lte=end, target_date__gte=start
    ).select_related("project")
    rows = []
    members = defaultdict(list)

    def position(a, b):
        left = max(0, (a - start).days)
        width = min(days, (b - start).days + 1) - left
        return {"left": round(100 * left / days, 3), "width": round(100 * width / days, 3)}

    items = accessible(user, slug).filter(project__in=projects)
    for item in items.filter(
        engineering__milestone__in=milestones, engineering__milestone__project_id=F("project_id")
    ).order_by("sequence_id"):
        members[item.engineering.milestone_id].append(
            {
                "id": item.pk,
                "key": key(item),
                "name": item.name,
                "done": bool(item.state and item.state.group == "completed"),
                "blocked": item.blocked,
            }
        )
    for m in milestones:
        children = members[m.id]
        done = sum(c["done"] for c in children)
        blocked = sum(c["blocked"] and not c["done"] for c in children)
        today = timezone.localdate(timezone=ZoneInfo(m.project.timezone))
        status = (
            "Complete"
            if children and done == len(children)
            else "Overdue"
            if m.target_date < today
            else "Blocked"
            if blocked
            else "Upcoming"
            if m.start_date > today
            else "In progress"
            if children
            else "Planned"
        )
        rows.append(
            {
                "kind": "milestone",
                "id": m.id,
                "name": m.name,
                "project": m.project.identifier,
                "project_id": m.project_id,
                "start_date": m.start_date,
                "target_date": m.target_date,
                "members": children,
                "done": done,
                "blocked": blocked,
                "status": status,
                "editable": m.project_id in admins,
                **position(m.start_date, m.target_date),
            }
        )
    if not options["archived"]:
        for item in (
            items.filter(engineering__milestone=None, target_date__gte=start)
            .exclude(start_date__gt=end)
            .exclude(state__group="cancelled")
        ):
            a = min(item.start_date or item.target_date, item.target_date)
            if a > end:
                continue
            rows.append(
                {
                    "kind": "item",
                    "editable": item.project_id in admins
                    and item.state
                    and item.state.group in ("started", "unstarted", "backlog"),
                    "id": item.id,
                    "key": key(item),
                    "name": item.name,
                    "project": item.project.identifier,
                    "project_id": item.project_id,
                    "start_date": a,
                    "target_date": item.target_date,
                    "status": item.state.name if item.state else "",
                    "blocked": item.blocked,
                    **position(a, item.target_date),
                }
            )
    rows.sort(key=lambda r: (r["project"], r["target_date"], r["name"]))
    return {
        "start": start,
        "end": end,
        "archived": options["archived"],
        "rows": rows,
        "project_filter": str(options.get("project_id", "")),
        "days": days,
        "ticks": [start + timedelta(days=round((days - 1) * n / 4)) for n in range(5)] if days >= 10 else [start, end],
        "today_pct": round(100 * (timezone.localdate() - start).days / days, 3)
        if start <= timezone.localdate() <= end
        else None,
    }


class SessionSpec(serializers.Serializer):
    item_id = serializers.UUIDField()
    session_id = serializers.UUIDField(required=False)
    agent = serializers.CharField(max_length=80, required=False)
    branch = serializers.CharField(max_length=255, allow_blank=True, required=False)
    reference = serializers.CharField(max_length=255, allow_blank=True, required=False)
    status = serializers.ChoiceField(choices=STATUSES, required=False)
    summary = serializers.CharField(max_length=2000, allow_blank=True, required=False)
    verification = serializers.CharField(max_length=2000, allow_blank=True, required=False)


def session_data(row, user, admins):
    return {
        "id": row.id,
        "item_id": row.issue_id,
        "project": row.project.identifier,
        "project_id": row.project_id,
        "key": key(row.issue),
        "name": row.issue.name,
        "agent": row.agent,
        "status": row.status,
        "branch": row.branch,
        "reference": row.reference,
        "summary": row.summary,
        "verification": row.verification,
        "started_at": row.started_at,
        "updated_at": row.updated_at,
        "ended_at": row.ended_at,
        "stale": not row.ended_at and row.updated_at < timezone.now() - timedelta(hours=24),
        "mine": row.owner_id == user.pk,
        "admin": row.project_id in admins,
        "pull_request": getattr(getattr(row.issue, "engineering", None), "pull_request", ""),
    }


@transaction.atomic
def session_change(user, slug, data):
    values = validated(SessionSpec, data)
    item = get_object_or_404(accessible(user, slug).select_for_update(of=("self",)), pk=values.pop("item_id"))
    admins = set(managed_projects(user, slug).values_list("pk", flat=True))
    session_id = values.pop("session_id", None)
    current = EngineeringSession.objects.select_for_update().filter(issue=item, ended_at=None).first()
    if session_id:
        if not current or current.pk != session_id or current.project_id != item.project_id:
            raise ValidationError("This session is no longer active.")
        if current.owner_id != user.pk:
            if item.project_id not in admins or values != {"status": "released"}:
                raise PermissionDenied("Only the owner can update this session. Admins may release it.")
        if current.owner_id == user.pk:
            pulse(current, item, timezone.now())
        if "agent" in values:
            raise ValidationError("Release the current claim before changing agents.")
    else:
        if current and current.project_id != item.project_id:
            # A move invalidates the old project's lease. Never transfer its notes.
            current.status = "released"
            current.ended_at = timezone.now()
            current.save()
        elif current:
            raise ValidationError("This item already has an active agent.")
        if not values.get("agent") or values.get("status", "working") != "working":
            raise ValidationError("Start a session with an agent name.")
        if item.blocked or not item.state or item.state.group in ("completed", "cancelled"):
            raise ValidationError("Only open, unblocked work can be claimed.")
        current = EngineeringSession(issue=item, project=item.project, owner=user, agent=values.pop("agent"))
        if item.state.group in ("backlog", "unstarted"):
            started = State.objects.filter(project=item.project, group="started").order_by("sequence").first()
            if started:
                item.state = started
                item.save(disable_auto_set_user=True)
    previous_status = current.status
    for attr, value in values.items():
        setattr(current, attr, value)
    if current.status == "needs_input" and not current.summary:
        raise ValidationError("Describe the decision or input needed.")
    if current.status in ("released", "finished"):
        current.ended_at = timezone.now()
    current.save()
    if not session_id or previous_status != current.status:
        from plane.db.models.issue import EngineeringEvent

        EngineeringEvent.objects.create(
            issue=item, project=item.project, actor=user, source="Agent", summary=f"{current.agent} · {current.status}"
        )
    return session_data(current, user, admins)


def sessions(user, slug, params):
    rows = EngineeringSession.objects.filter(
        issue_id__in=accessible(user, slug).values("pk"), project_id=F("issue__project_id")
    ).select_related("project", "issue__project", "issue__engineering")
    scope = params.get("scope", "active")
    if scope == "history":
        rows = rows.filter(ended_at__isnull=False)
    else:
        rows = rows.filter(ended_at=None)
        if scope in ("review", "needs_input", "working"):
            rows = rows.filter(status=scope)
    if params.get("item_id"):
        rows = rows.filter(issue_id=serializers.UUIDField().run_validation(params["item_id"]))
    admins = set(managed_projects(user, slug).values_list("pk", flat=True))
    page = Paginator(rows.order_by("-updated_at", "pk"), 50).get_page(params.get("page", 1))
    return {
        "results": [session_data(r, user, admins) for r in page],
        "page": page.number,
        "pages": page.paginator.num_pages,
        "total": page.paginator.count,
        "scope": scope,
    }


READ = {
    "sprints": sprint_rows,
    "time": time_rows,
    "releases": release_rows,
    "portfolio": portfolio,
    "roadmap": roadmap,
    "agents": sessions,
}
WRITE = {
    "sprints": sprint_change,
    "time": time_change,
    "releases": release_change,
    "milestones": save_milestone,
    "assign": assign,
    "agents": session_change,
}


class PlanningAPI(BaseAPIView):
    def get(self, request, slug, section):
        return Response(READ[section](request.user, slug, request.query_params))

    def post(self, request, slug, section):
        return Response(WRITE[section](request.user, slug, request.data))


class PlanningBoard(BoardSession):
    def get(self, request, slug, section):
        result = READ[section](request.user, slug, request.GET)
        return render(
            request,
            "planning.html",
            {
                **result,
                "slug": slug,
                "section": section,
                "projects": visible_projects(request.user, slug),
                "managed": managed_projects(request.user, slug),
                "statuses": STATUSES,
            },
        )

    def post(self, request, slug, section):
        result = WRITE[section](request.user, slug, request.POST)
        if section in ("sprints", "time", "releases"):
            return redirect(
                reverse("planning-" + section, kwargs={"slug": slug})
                + "?"
                + urlencode({"project_id": result["project_id"]})
            )
        if section == "assign":
            return redirect("engineering-board", slug=slug)
        destination = "agents" if section == "agents" else "roadmap"
        url = reverse("planning-" + destination, kwargs={"slug": slug})
        if section == "milestones":
            url += "?" + urlencode({"start": result["start_date"], "archived": int(result["archived"])})
        return redirect(url)
