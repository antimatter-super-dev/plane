# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from datetime import timedelta
from urllib.parse import urlencode
from django.core import signing
from django.core.cache import cache
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render, redirect
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError, PermissionDenied
from plane.api.views.engineering import BoardSession, accessible, visible_projects
from plane.api.views.delivery import uid, day
from plane.api.views.insights import workload
from plane.bgtasks import desk_calendar
from plane.db.engineering import managed_projects, key
from plane.db.desk import shift, export_pdf, export_csv
from plane.db.models import Notification, ProjectMember, State
from plane.db.models.issue import (
    EngineeringPolicy,
    EngineeringCalendar,
    EngineeringCapacity,
    EngineeringEvent,
    IssueLink,
)
from plane.db.models.issue_type import IssueType, ProjectIssueType

PAGES = {
    "inbox": "Inbox",
    "timeline": "Schedule",
    "capacity": "Capacity",
    "item": "Workflows",
    "roles": "Roles",
    "reports": "Reports",
    "calendar": "Google Calendar",
}
GRANTS = {
    "plan": "Reschedule tasks",
    "classify": "Assign types and advance work",
    "design": "Configure types and paths",
    "report": "Schedule and download reports",
}
OPEN = ["backlog", "unstarted", "started"]


def grants(user, p, policy, admin):
    if admin:
        return set(GRANTS)
    return {g for role in policy.roles.values() if str(user.pk) in role["members"] for g in role["grants"]}


def members(p):
    return ProjectMember.objects.filter(project=p, is_active=True, role__gte=15, member__is_active=True).select_related(
        "member"
    )


def types(p):
    return IssueType.objects.filter(
        workspace=p.workspace, is_active=True, pk__in=ProjectIssueType.objects.filter(project=p).values("issue_type_id")
    )


def path_for(p, policy, item):
    ids = policy.workflows.get(str(item.type_id), [])
    states = {str(s.pk): s for s in State.objects.filter(project=p, is_triage=False)}
    return [states[k] for k in ids if k in states]


def next_state(item, path):
    ids = [s.pk for s in path]
    pos = ids.index(item.state_id) + 1 if item.state_id in ids else 0
    return path[pos] if pos < len(path) else None


def event(user, p, item, message):
    EngineeringEvent.objects.create(project=p, issue=item, actor=user, source="Engineering", summary=message[:300])


def open_items(q):
    return q.filter(state__group__in=OPEN)


def require(permissions, grant):
    if grant not in permissions:
        raise PermissionDenied()


def inbox(ctx, user, projects, items):
    today = timezone.localdate()
    notes = (
        Notification.objects.filter(receiver=user, workspace__slug=ctx["slug"], archived_at=None, read_at=None)
        .filter(Q(project__in=projects) | Q(project=None))
        .filter(Q(snoozed_till=None) | Q(snoozed_till__lte=timezone.now()))
    )
    reviews = []
    summaries = cache.get_many([f"engineering-reviews:{pid}" for pid in projects.values_list("pk", flat=True)])
    for item in items.filter(engineering__pull_state="open"):
        review = summaries.get(f"engineering-reviews:{item.project_id}", {}).get(item.engineering.pull_request, {})
        if review.get("status") != "Approved":
            reviews.append((item, review.get("status", "Awaiting review")))
    ctx.update(
        notes=notes.order_by("-created_at")[:100],
        reviews=reviews,
        blocked=open_items(items).filter(blocked=True),
        due=open_items(items).filter(target_date__lte=today).order_by("target_date"),
    )


def timeline(ctx, items, params):
    a = day(params["from"]) if params.get("from") else timezone.localdate()
    if not 2 <= a.year <= 9998:
        raise ValidationError("Choose another start date.")
    days = [a + timedelta(days=n) for n in range(28)]
    rows = []
    for i in open_items(items).order_by("start_date", "sequence_id"):
        start = i.start_date or i.target_date
        end = i.target_date or start
        left = max(0, (start - a).days) if start else 0
        right = min(28, (end - a).days + 1) if end else 0
        rows.append((i, left + 1, right + 1 if right > left else 0))
    ctx.update(days=days, rows=rows, prev=a - timedelta(days=28), following=a + timedelta(days=28))


def capacity(ctx, user, items):
    today = timezone.localdate()
    data = workload(open_items(items), today, 5)
    caps = dict(EngineeringCapacity.objects.filter(workspace=ctx["p"].workspace).values_list("owner_id", "daily_limit"))
    ctx.update(
        days=data["days"],
        mine=caps.get(user.pk, 5),
        people=[(owner, caps.get(owner.pk, 5) if owner else None, week) for owner, week, _ in data["loads"]],
    )


def move(user, p, items, data):
    start = day(data.get("date"))
    if not 2 <= start.year <= 9998:
        raise ValidationError("Choose another date.")
    changes = shift(open_items(items).select_for_update(of=("self",)).order_by("pk"), uid(data.get("item")), start)
    fingerprint = sorted([[str(i.pk), str(i.start_date), str(i.target_date), str(a), str(b)] for i, a, b in changes])
    if not data.get("confirm"):
        return changes, signing.dumps(fingerprint, salt="desk.move", compress=True)
    try:
        if signing.loads(data["confirm"], salt="desk.move", max_age=600) != fingerprint:
            raise ValidationError("Schedule changed. Preview again.")
    except signing.BadSignature:
        raise ValidationError("Preview expired. Preview again.")
    for i, a, b in changes:
        i.start_date, i.target_date = a, b
        i.save(update_fields=["start_date", "target_date", "updated_at"])
        event(user, p, i, f"Rescheduled {a} to {b}")


class Desk(BoardSession):
    def get(self, request, slug):
        user = request.user
        data = request.GET
        page = serializers.ChoiceField(choices=[*PAGES, "summary"]).run_validation(data.get("page", "inbox"))
        projects = visible_projects(user, slug).order_by("identifier")
        if page == "calendar" and data.get("code"):
            p = desk_calendar.accept(user, projects, slug, data)
            return redirect(reverse("desk", args=[slug]) + "?page=calendar&project_id=" + str(p.pk))
        p = get_object_or_404(projects, pk=uid(data["project_id"])) if data.get("project_id") else projects.first()
        if not p:
            raise PermissionDenied()
        all_items = accessible(user, slug)
        items = all_items.filter(project=p)
        admin = managed_projects(user, slug).filter(pk=p.pk).exists()
        policy = EngineeringPolicy.objects.filter(project=p).first() or EngineeringPolicy(project=p)
        rights = grants(user, p, policy, admin)
        ctx = dict(
            slug=slug,
            section="desk",
            pages=PAGES,
            page=page,
            p=p,
            projects=projects,
            admin=admin,
            rights=rights,
            policy=policy,
        )
        if page == "inbox":
            inbox(ctx, user, projects, all_items)
        elif page == "capacity":
            capacity(ctx, user, all_items)
        elif page == "timeline":
            timeline(ctx, items, data)
        elif page in ("summary", "item"):
            item = get_object_or_404(items.select_related("type"), pk=uid(data["item"])) if data.get("item") else None
            if page == "summary":
                if not item:
                    raise ValidationError("Choose an item.")
                cfg = getattr(item, "engineering", None)
                summary = [
                    item.type.name if item.type else "",
                    "Blocked" if item.blocked else "",
                    cfg.milestone.name if cfg and cfg.milestone else "",
                    cfg.pull_state if cfg else "",
                ]
                return JsonResponse({"key": key(item), "summary": " · ".join(filter(None, summary)) or item.name})
            path = path_for(p, policy, item) if item else []
            ctx.update(
                items=items,
                selected=item,
                types=types(p),
                states=State.objects.filter(project=p, is_triage=False).order_by("sequence"),
                path=path,
                next=next_state(item, path) if item else None,
                links=IssueLink.objects.filter(project=p, issue=item, url__startswith="https://github.com/")
                if item
                else [],
            )
        elif page == "roles" and admin:
            ctx.update(grant_list=GRANTS, members=members(p))
        elif page == "reports" and data.get("download"):
            require(rights, "report")
            if not policy.generated:
                raise ValidationError("No snapshot yet.")
            fmt = serializers.ChoiceField(choices=["csv", "pdf"]).run_validation(data["download"])
            response = HttpResponse(
                export_csv(policy.snapshot)
                if fmt == "csv"
                else export_pdf(policy.snapshot, f"{p.identifier} / {policy.generated}"),
                content_type="text/csv" if fmt == "csv" else "application/pdf",
            )
            response["Content-Disposition"] = f'attachment; filename="plane-{policy.generated}.{fmt}"'
            response["Cache-Control"] = "private, no-store"
            return response
        elif page == "calendar":
            ctx.update(
                connection=EngineeringCalendar.objects.filter(project=p, owner=user).first(),
                configured=all(desk_calendar.client().values()),
                callback=desk_calendar.callback(slug),
            )
        return render(request, "desk.html", ctx)

    @transaction.atomic
    def post(self, request, slug):
        user = request.user
        data = request.POST
        action = data.get("action")
        p = get_object_or_404(visible_projects(user, slug).select_for_update(), pk=uid(data.get("project_id")))
        items = accessible(user, slug).filter(project=p)
        admin = managed_projects(user, slug).filter(pk=p.pk).exists()
        policy = EngineeringPolicy.objects.select_for_update().filter(project=p).first() or EngineeringPolicy(project=p)
        rights = grants(user, p, policy, admin)
        opts = {"project_id": str(p.pk)}
        if action == "read":
            note = get_object_or_404(
                Notification.objects.filter(receiver=user, workspace=p.workspace).filter(
                    Q(project__in=visible_projects(user, slug)) | Q(project=None)
                ),
                pk=uid(data.get("note")),
            )
            note.read_at = timezone.now()
            note.save(update_fields=["read_at"])
            page = "inbox"
        elif action == "limit":
            limit = serializers.IntegerField(min_value=1, max_value=100).run_validation(data.get("limit"))
            EngineeringCapacity.objects.update_or_create(
                workspace=p.workspace, owner=user, defaults={"daily_limit": limit}
            )
            page = "capacity"
        elif action == "move":
            require(rights, "plan")
            preview = move(user, p, items, data)
            if preview:
                return render(
                    request,
                    "desk.html",
                    dict(
                        section="desk",
                        slug=slug,
                        p=p,
                        page="confirm",
                        changes=preview[0],
                        signature=preview[1],
                        data=data,
                    ),
                )
            opts["from"] = data["date"]
            page = "timeline"
        elif action in ("role", "delete_role"):
            if not admin:
                raise PermissionDenied()
            name = serializers.CharField(max_length=50).run_validation(data.get("name"))
            if action == "delete_role":
                policy.roles.pop(name, None)
            else:
                ids = {uid(k) for k in data.getlist("members")}
                if not ids or set(members(p).filter(member_id__in=ids).values_list("member_id", flat=True)) != ids:
                    raise ValidationError("Select active project members.")
                selected = serializers.ListField(
                    child=serializers.ChoiceField(choices=GRANTS), allow_empty=False
                ).run_validation(data.getlist("grants"))
                policy.roles[name] = dict(members=[str(k) for k in ids], grants=selected)
            policy.save()
            event(user, p, None, f"{action} · {name}")
            page = "roles"
        elif action == "type":
            require(rights, "design")
            name = serializers.CharField(max_length=80).run_validation(data.get("name"))
            path = [uid(s) for s in data.getlist("step") if s]
            states = State.objects.filter(project=p, is_triage=False, pk__in=path)
            if not 2 <= len(path) <= 12 or states.count() != len(path):
                raise ValidationError("Choose at least two different project states in order.")
            kind = types(p).filter(name__iexact=name).first()
            if not kind:
                kind = IssueType.objects.create(
                    workspace=p.workspace, name=name, external_source="engineering", external_id=str(p.pk)
                )
                ProjectIssueType.objects.create(project=p, issue_type=kind)
            policy.workflows[str(kind.pk)] = [str(k) for k in path]
            policy.save()
            event(user, p, None, "Workflow updated · " + name)
            page = "item"
        elif action in ("classify", "advance"):
            require(rights, "classify")
            item = get_object_or_404(items.select_for_update(of=("self",)), pk=uid(data.get("item")))
            if action == "classify":
                item.type = get_object_or_404(types(p), pk=uid(data.get("type"))) if data.get("type") else None
                item.save(update_fields=["type", "updated_at"])
            else:
                target = next_state(item, path_for(p, policy, item))
                if item.blocked or not target or str(target.pk) != data.get("target"):
                    raise ValidationError("Blocked or changed workflow. Refresh the item.")
                item.state = target
                item.save()
            event(
                user, p, item, "Assigned work item type" if action == "classify" else f"Advanced to {item.state.name}"
            )
            opts["item"] = str(item.pk)
            page = "item"
        elif action == "schedule":
            require(rights, "report")
            policy.schedule = serializers.ChoiceField(choices=["daily", "weekly", "off"]).run_validation(
                data.get("schedule")
            )
            if policy.schedule == "off":
                policy.schedule = ""
                policy.snapshot = []
                policy.generated = None
            else:
                from plane.db.desk import report_rows

                policy.snapshot = report_rows(p)
                policy.generated = timezone.localdate()
            policy.save()
            page = "reports"
        elif action == "connect":
            return desk_calendar.connect(user, p, slug)
        elif action == "disconnect":
            EngineeringCalendar.objects.filter(project=p, owner=user).delete()
            page = "calendar"
        else:
            raise ValidationError("Unknown action.")
        return redirect(reverse("desk", args=[slug]) + "?" + urlencode(dict(opts, page=page)))
