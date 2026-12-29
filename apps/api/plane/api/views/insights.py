# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from statistics import median
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import F, Q, Min
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers

from plane.api.views.engineering import BoardSession, accessible, visible_projects
from plane.db.engineering import key, managed_projects
from plane.db.models import Issue, Label, WorkspaceMember, State
from plane.db.models.issue import (
    EngineeringEvent,
    EngineeringItem,
    EngineeringMilestone,
    EngineeringRelease,
    EngineeringRule,
    EngineeringRun,
    EngineeringSession,
    EngineeringView,
    IssueActivity,
    IssueAssignee,
    IssueComment,
    IssueLabel,
)

PAGES = {
    "today": "My Day",
    "find": "Search",
    "reports": "Reports",
    "load": "Workload",
    "history": "Audit log",
    "kits": "Templates",
}
KITS = {
    "SaaS MVP": ("Customer validation", "Core product", "Pilot acceptance"),
    "Mobile release": ("Device testing", "Beta distribution", "Store submission"),
    "Infrastructure rollout": ("Restore rehearsal", "Staged rollout", "Production verification"),
    "Product launch": ("Discovery", "Implementation", "Launch readiness"),
    "Operations": ("Inventory", "Maintenance", "Recovery drill"),
    "Pilot": ("Onboarding", "Pilot rollout", "Feedback"),
}
PRIORITIES = ("urgent", "high", "medium", "low", "none")
SCOPES = {"team": "All work", "mine": "Assigned or claimed by me", "free": "Unassigned", "blocked": "Blocked"}


class Filters(serializers.Serializer):
    tab = serializers.ChoiceField(choices=list(PAGES), default="today")
    project = serializers.UUIDField(required=False)
    priority = serializers.ChoiceField(choices=PRIORITIES, required=False)
    scope = serializers.ChoiceField(choices=list(SCOPES), default="team")
    q = serializers.CharField(max_length=150, required=False)
    capacity = serializers.IntegerField(min_value=1, max_value=100, default=5)


def filters(data):
    form = Filters(data={k: data[k] for k in Filters().fields if data.get(k)})
    form.is_valid(raise_exception=True)
    return dict(form.data)


@transaction.atomic
def provision(user, slug, data):
    pid = serializers.UUIDField().run_validation(data.get("project"))
    project = get_object_or_404(managed_projects(user, slug).select_for_update(), pk=pid)
    kit = serializers.ChoiceField(choices=list(KITS)).run_validation(data.get("kit"))
    start = serializers.DateField().run_validation(data.get("start"))
    if start.year > 9998 or not State.objects.filter(project=project, is_triage=False).exists():
        raise serializers.ValidationError("Check the start date and project states.")
    for index, name in enumerate(KITS[kit]):
        label, _ = Label.objects.get_or_create(
            project=project,
            workspace=project.workspace,
            name=name,
            defaults={"color": ("#635BCE", "#147D72", "#BE6323")[index]},
        )
        date = start + timedelta(days=index * 14)
        milestone, _ = EngineeringMilestone.objects.get_or_create(
            project=project,
            name=f"{kit} · {name}",
            defaults={"start_date": date, "target_date": date + timedelta(days=13)},
        )
        issue, created = Issue.objects.get_or_create(
            project=project,
            external_source="engineering-template",
            external_id=f"{kit}-{index}",
            defaults={
                "name": name,
                "created_by": user,
                "start_date": milestone.start_date,
                "target_date": milestone.target_date,
            },
        )
        if created:
            EngineeringItem.objects.create(issue=issue, is_epic=True, milestone=milestone)
            IssueLabel.objects.create(project=project, issue=issue, label=label)
            EngineeringEvent.objects.create(
                project=project, issue=issue, actor=user, source="User", summary=f"Applied {kit} template · {name}"
            )
    rules = [("blocked", "high"), ("overdue", "urgent")]
    if kit in ("Mobile release", "Infrastructure rollout", "SaaS MVP"):
        rules.append(("failed_ci", "high"))
    for trigger, action in rules:
        EngineeringRule.objects.get_or_create(
            project=project, trigger=trigger, action=action, defaults={"created_by": user}
        )


def link(slug, item):
    return f"/{slug}/projects/{item.project_id}/issues/{item.pk}/"


def search(slug, items, projects, q, limited):
    if not q:
        return
    match = Q(name__icontains=q) | Q(description_stripped__icontains=q)
    code, _, number = q.rpartition("-")
    if code and number.isascii() and number.isdigit() and len(number) < 10:
        match |= Q(project__identifier__iexact=code, sequence_id=int(number))
    for item in items.filter(match).order_by("-updated_at"):
        yield "Work item", key(item), item.name, link(slug, item)
    comments = IssueComment.objects.filter(
        issue__in=items, project_id=F("issue__project_id"), comment_stripped__icontains=q
    )
    for c in comments.select_related("issue__project").order_by("-created_at"):
        pos = max(0, c.comment_stripped.lower().find(q.lower()) - 45)
        yield "Comment", key(c.issue), c.comment_stripped[pos : pos + 200], link(slug, c.issue)
    milestones = EngineeringMilestone.objects.filter(project__in=projects)
    if limited:
        milestones = milestones.filter(pk__in=items.values("engineering__milestone_id"))
    for m in milestones.filter(name__icontains=q).select_related("project"):
        yield (
            "Milestone",
            m.project.identifier,
            m.name,
            reverse("planning-roadmap", args=[slug]) + "?project_id=" + str(m.project_id),
        )
    releases = EngineeringRelease.objects.filter(milestone__in=milestones, project_id=F("milestone__project_id"))
    for r in releases.select_related("project").filter(Q(version__icontains=q) | Q(milestone__name__icontains=q)):
        yield (
            "Release",
            r.project.identifier,
            r.version,
            reverse("planning-releases", args=[slug]) + "?project_id=" + str(r.project_id),
        )


def history(items):
    events = []
    for a in (
        IssueActivity.objects.filter(issue__in=items, project_id=F("issue__project_id"))
        .select_related("actor", "issue__project")
        .order_by("-created_at")[:300]
    ):
        events.append(
            (
                a.created_at,
                "User",
                a.actor.display_name if a.actor else "System",
                a.issue,
                f"{a.verb} {a.field or 'work item'}",
            )
        )
    for r in (
        EngineeringRun.objects.filter(issue__in=items, rule__project_id=F("issue__project_id"))
        .select_related("issue__project", "rule")
        .order_by("-applied_at")[:300]
    ):
        events.append((r.applied_at, "Automation", r.rule.trigger, r.issue, f"{r.before} → {r.after}"))
    for e in (
        EngineeringEvent.objects.filter(issue__in=items, project_id=F("issue__project_id"))
        .select_related("actor", "issue__project")
        .order_by("-occurred")[:300]
    ):
        events.append((e.occurred, e.source, e.actor.display_name if e.actor else e.source, e.issue, e.summary))
    return sorted(events, key=lambda e: e[0], reverse=True)[:300]


def reports(items, today, zone):
    first = today - timedelta(days=27)
    periods = [0] * 4
    times = []
    starts = dict(
        IssueActivity.objects.filter(
            issue__in=items,
            field="state",
            project_id=F("issue__project_id"),
            new_identifier__in=State.objects.filter(group="started").values("pk"),
        )
        .values("issue_id")
        .annotate(began=Min("created_at"))
        .values_list("issue_id", "began")
    )
    for item in items.filter(
        state__group="completed", completed_at__gte=datetime.combine(first, time.min, tzinfo=zone)
    ):
        day = item.completed_at.astimezone(zone).date()
        if first <= day <= today:
            periods[(day - first).days // 7] += 1
            if item.pk in starts and starts[item.pk] <= item.completed_at:
                times.append((item.completed_at - starts[item.pk]).total_seconds() / 86400)
    queue = Counter()
    blocked = Counter()
    for item in items.exclude(state__group__in=["completed", "cancelled"]):
        state = item.state.name if item.state else "No state"
        queue[state] += 1
        blocked[state] += int(item.blocked)
    return dict(
        weeks=[(first + timedelta(days=i * 7), v) for i, v in enumerate(periods)],
        peak=max(1, *periods),
        throughput=sum(periods),
        cycle=round(median(times), 1) if times else None,
        samples=len(times),
        queues=[(s, n, blocked[s]) for s, n in queue.most_common()],
    )


def workload(items, today, capacity):
    owners = defaultdict(list)
    for assignment in IssueAssignee.objects.filter(issue__in=items, project_id=F("issue__project_id")).select_related(
        "assignee"
    ):
        owners[assignment.issue_id].append(assignment.assignee)
    loads = defaultdict(lambda: [[] for _ in range(7)])
    for i in items:
        start = i.start_date or (today if i.state and i.state.group == "started" else i.target_date)
        if not start:
            continue
        end = max(today, i.target_date or max(start, today + timedelta(days=6)))
        for day in range(max(0, (start - today).days), min(7, (end - today).days + 1)):
            for owner in owners[i.pk] or [None]:
                loads[owner][day].append(i)
    return dict(
        days=[today + timedelta(days=d) for d in range(7)],
        loads=[(owner, week, capacity - max(map(len, week))) for owner, week in loads.items()],
    )


class Insights(BoardSession):
    def membership(self, request, slug):
        return get_object_or_404(
            WorkspaceMember.objects.filter(
                member=request.user, is_active=True, role__gte=15, workspace__slug=slug, workspace__deleted_at=None
            )
        )

    def post(self, request, slug):
        member = self.membership(request, slug)
        data = request.POST
        action = data.get("action")
        values = filters(data)
        if action == "apply":
            provision(request.user, slug, data)
            return redirect(reverse("planning-roadmap", args=[slug]) + "?project_id=" + values["project"])
        elif action in ("save", "remove"):
            name = serializers.CharField(max_length=80).run_validation(data.get("name"))
            views = EngineeringView.objects.filter(workspace_id=member.workspace_id, owner=request.user)
            if action == "remove":
                views.filter(name=name).delete()
            else:
                EngineeringView.objects.update_or_create(
                    workspace_id=member.workspace_id, owner=request.user, name=name, defaults={"filters": values}
                )
        else:
            raise serializers.ValidationError("Unknown action.")
        return redirect(reverse("insights", args=[slug]) + "?" + urlencode(values))

    def get(self, request, slug):
        user = request.user
        member = self.membership(request, slug)
        f = filters(request.GET)
        tab = f["tab"]
        zone = ZoneInfo(user.user_timezone or "UTC")
        today = timezone.localdate(timezone=zone)
        all_projects = visible_projects(user, slug)
        projects = all_projects.filter(pk=f["project"]) if f.get("project") else all_projects
        items = accessible(user, slug).filter(project__in=projects)
        if f.get("priority"):
            items = items.filter(priority=f["priority"])
        scope = f["scope"]
        assigned = IssueAssignee.objects.filter(project_id=F("issue__project_id"))
        sessions = EngineeringSession.objects.filter(ended_at=None, project_id=F("issue__project_id"))
        if scope == "mine":
            items = items.filter(
                Q(pk__in=assigned.filter(assignee=user).values("issue_id"))
                | Q(pk__in=sessions.filter(owner=user).values("issue_id"))
            )
        elif scope == "free":
            items = items.exclude(pk__in=assigned.values("issue_id")).filter(claimed=False)
        elif scope == "blocked":
            items = items.filter(blocked=True)
        active = items.exclude(state__group__in=["completed", "cancelled"])
        views = EngineeringView.objects.filter(owner=user, workspace_id=member.workspace_id).order_by("name")
        params = {k: v for k, v in f.items() if k != "q"}
        context = dict(
            section="insights",
            slug=slug,
            tab=tab,
            title=PAGES[tab],
            today=today,
            f=f,
            projects=all_projects,
            scopes=SCOPES,
            priorities=PRIORITIES,
            query=urlencode(f),
            views=[(v.name, urlencode(v.filters)) for v in views],
            tabs=[(k, v, urlencode({**params, "tab": k})) for k, v in PAGES.items()],
        )
        rows = []
        if tab == "today":
            reviews = dict(
                sessions.filter(issue__in=active, status__in=["review", "needs_input"]).values_list(
                    "issue_id", "status"
                )
            )
            for item in active.order_by("target_date", "sequence_id"):
                flags = []
                if item.target_date and item.target_date <= today:
                    flags.append("Overdue" if item.target_date < today else "Due today")
                if item.blocked:
                    flags.append("Blocked")
                if item.pk in reviews:
                    flags.append(reviews[item.pk].replace("_", " ").title())
                if getattr(item, "engineering", None) and item.engineering.pull_state == "open":
                    flags.append("Open PR")
                if not flags and item.state and item.state.group == "started":
                    flags.append("In progress")
                if not flags and item.target_date and item.target_date <= today + timedelta(days=7):
                    flags.append("Upcoming")
                if flags:
                    rows.append((" · ".join(flags), key(item), item.name, link(slug, item), item.target_date))
        elif tab == "find":
            rows = list(search(slug, items, projects, f.get("q"), scope != "team" or f.get("priority")))
        elif tab == "history":
            rows = [
                (source, key(i), f"{actor} · {summary}", link(slug, i), date.astimezone(zone))
                for date, source, actor, i, summary in history(items)
            ]
        elif tab == "load":
            context.update(workload(active.exclude(engineering__is_epic=True), today, f["capacity"]))
        elif tab == "reports":
            context.update(reports(items.exclude(engineering__is_epic=True), today, zone))
        elif tab == "kits":
            context.update(kits=KITS, admins=managed_projects(user, slug))
        context["page"] = Paginator(rows, 40).get_page(request.GET.get("page"))
        with timezone.override(zone):
            return render(request, "insights.html", context)
