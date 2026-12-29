# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from collections import defaultdict
from statistics import median
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F, Min
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from plane.api.views.engineering import accessible, visible_projects
from plane.db.engineering import key, managed_projects
from plane.db.models.cycle import Cycle, CycleIssue
from plane.db.models.issue import (
    IssueActivity,
    EngineeringDeployment,
    EngineeringMilestone,
    EngineeringRelease,
    EngineeringSession,
    EngineeringTime,
    SprintPlan,
)

uid = serializers.UUIDField().run_validation
day = serializers.DateField().run_validation
points = serializers.IntegerField(min_value=0, max_value=10000).run_validation


def project_for(user, slug, data, admin=False, lock=False):
    qs = (managed_projects if admin else visible_projects)(user, slug)
    if lock:
        qs = qs.select_for_update()
    if data.get("project_id") or lock:
        return get_object_or_404(qs, pk=uid(data.get("project_id")))
    return qs.order_by("identifier").first()


def base(user, slug, params):
    p = project_for(user, slug, params)
    if not p:
        return None, {"rows": []}
    return p, dict(project_id=p.pk, project=p.identifier, admin=managed_projects(user, slug).filter(pk=p.pk).exists())


def estimate(i, plan):
    if str(i.pk) in plan.estimates:
        return plan.estimates[str(i.pk)]
    value = getattr(i.estimate_point, "value", None)
    return int(value) if value and value.isdecimal() and len(value) < 5 else i.point or 0


def sprint_rows(user, slug, params):
    p, result = base(user, slug, params)
    if not p:
        return result
    cycles = list(
        Cycle.objects.filter(project=p, archived_at=None).select_related("sprint_plan").order_by("start_date", "pk")
    )
    items = accessible(user, slug).filter(project=p).select_related("estimate_point").exclude(state__group="cancelled")
    from plane.db.models import State

    starts = dict(
        IssueActivity.objects.filter(
            issue__in=items,
            project=p,
            field="state",
            new_identifier__in=State.objects.filter(project=p, group="started").values("pk"),
        )
        .values("issue_id")
        .annotate(began=Min("created_at"))
        .values_list("issue_id", "began")
    )
    by_id = {i.pk: i for i in items}
    members = defaultdict(list)
    for link in CycleIssue.objects.filter(project=p, issue_id__in=by_id).order_by("created_at"):
        members[link.cycle_id].append((by_id[link.issue_id], link.created_at))
    assigned = {i.pk for group in members.values() for i, _ in group}
    result["available"] = [
        dict(id=i.pk, key=key(i), name=i.name)
        for i in by_id.values()
        if i.pk not in assigned and i.state and i.state.group != "completed"
    ]
    rows = []
    velocity = []
    for c in cycles:
        plan = getattr(c, "sprint_plan", None) or SprintPlan()
        zone = ZoneInfo(c.timezone)
        start = c.start_date.astimezone(zone).date() if c.start_date else None
        end = c.end_date.astimezone(zone).date() if c.end_date else None
        today = timezone.localdate(timezone=zone)
        tasks = []
        intervals = []
        for i, added in members[c.pk]:
            size = estimate(i, plan)
            done = bool(i.state and i.state.group == "completed")
            completed = i.completed_at.astimezone(zone).date() if done and i.completed_at else None
            tasks.append(dict(id=i.pk, key=key(i), name=i.name, points=size, done=done, completed=completed))
            intervals.append((added.astimezone(zone).date(), completed, size))
        for t in plan.transfers:
            intervals.append((day(t["joined"]), day(t["left"]), t["points"]))
        committed = sum(i["points"] for i in tasks)
        delivered = sum(
            i["points"]
            for i in tasks
            if i["completed"] and start and end and start <= i["completed"] <= min(today, end)
        )
        if end and start and end < today:
            velocity.append(delivered)
        chart = []
        if start and end and start <= min(today, end):
            duration = (min(today, end) - start).days
            for n in sorted({round(duration * j / min(duration or 1, 60)) for j in range(min(duration, 60) + 1)}):
                d = start + timedelta(days=n)
                chart.append(
                    dict(date=d, remaining=sum(size for a, b, size in intervals if a <= d and (not b or b > d)))
                )
            peak = max(1, max(x["remaining"] for x in chart))
            for x in chart:
                x["height"] = round(100 * x["remaining"] / peak)
        times = [
            (by_id[t["id"]].completed_at - starts[t["id"]]).total_seconds() / 86400
            for t in tasks
            if t["completed"]
            and start
            and end
            and start <= t["completed"] <= min(end, today)
            and t["id"] in starts
            and starts[t["id"]] <= by_id[t["id"]].completed_at
        ]
        finished = sum(
            bool(t["completed"] and start and end and start <= t["completed"] <= min(end, today)) for t in tasks
        )
        scope = len(tasks) + len(plan.transfers)
        rows.append(
            dict(
                id=c.pk,
                finished=finished,
                scope=scope,
                rate=round(100 * finished / scope) if scope else None,
                cycle_days=round(median(times), 1) if times else None,
                measured=len(times),
                name=c.name,
                start=start,
                end=end,
                capacity=plan.capacity,
                points=committed,
                over=bool(plan.capacity and committed > plan.capacity),
                unestimated=sum(not i["points"] for i in tasks),
                velocity=delivered,
                items=tasks,
                chart=chart,
                carried=len(plan.transfers),
                targets=[
                    dict(id=t.pk, name=t.name)
                    for t in cycles
                    if t.pk != c.pk and c.end_date and t.start_date and t.start_date > c.end_date
                ],
            )
        )
    result.update(rows=rows, velocity=round(sum(velocity[-3:]) / len(velocity[-3:]), 1) if velocity else None)
    return result


@transaction.atomic
def sprint_change(user, slug, data):
    p = project_for(user, slug, data, admin=True, lock=True)
    action = data.get("action")
    cycles = Cycle.objects.filter(project=p, archived_at=None)
    zone = ZoneInfo(p.timezone)
    if action == "create":
        name = serializers.CharField(max_length=100).run_validation(data.get("name"))
        start = day(data.get("start"))
        end = day(data.get("end"))
        if end < start or (end - start).days > 365:
            raise ValidationError("Choose a cycle of 1 to 366 days.")
        a = datetime.combine(start, time.min, zone)
        b = datetime.combine(end, time.max, zone)
        if cycles.filter(start_date__lte=b, end_date__gte=a).exists() or cycles.filter(name__iexact=name).exists():
            raise ValidationError("Choose a unique name and dates outside existing cycles.")
        cycle = Cycle.objects.create(project=p, owned_by=user, name=name, start_date=a, end_date=b, timezone=p.timezone)
        if not p.cycle_view:
            p.cycle_view = True
            p.save(update_fields=["cycle_view"])
    else:
        cycle = get_object_or_404(cycles.select_for_update(), pk=uid(data.get("cycle_id")))
    plan, _ = SprintPlan.objects.get_or_create(cycle=cycle)
    if action in ("create", "capacity"):
        plan.capacity = points(data.get("capacity"))
    elif action in ("add", "estimate", "carry"):
        item = get_object_or_404(
            accessible(user, slug).select_for_update(of=("self",)).filter(project=p), pk=uid(data.get("item_id"))
        )
        links = CycleIssue.objects.select_for_update().filter(project=p, issue=item)
        is_open = item.state and item.state.group not in ("completed", "cancelled")
        if action == "add":
            if links.exists() or not is_open:
                raise ValidationError("Choose an open item outside a cycle.")
            CycleIssue.objects.create(project=p, cycle=cycle, issue=item)
        else:
            link = get_object_or_404(links, cycle=cycle)
        if action == "carry":
            target = get_object_or_404(cycles.select_for_update(), pk=uid(data.get("target_id")))
            if (
                not is_open
                or not target.start_date
                or not cycle.end_date
                or target.start_date <= cycle.end_date
                or links.exclude(pk=link.pk).exists()
            ):
                raise ValidationError("Only unfinished work can move to a later cycle.")
            size = estimate(item, plan)
            z = ZoneInfo(cycle.timezone)
            plan.transfers.append(
                dict(
                    issue=str(item.pk),
                    target=str(target.pk),
                    points=size,
                    joined=link.created_at.astimezone(z).date().isoformat(),
                    left=timezone.localdate(timezone=z).isoformat(),
                )
            )
            next_plan, _ = SprintPlan.objects.get_or_create(cycle=target)
            next_plan.estimates[str(item.pk)] = size
            next_plan.save()
            links.filter(pk=link.pk).update(deleted_at=timezone.now())
            CycleIssue.objects.create(project=p, cycle=target, issue=item)
        else:
            plan.estimates[str(item.pk)] = points(data.get("points"))
    else:
        raise ValidationError("Unknown sprint action.")
    plan.save()
    return dict(id=cycle.pk, project_id=p.pk)


def duration(seconds):
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours:d}:{minutes:02d}:{seconds:02d}"


def time_rows(user, slug, params):
    p, result = base(user, slug, params)
    if not p:
        return result
    items = accessible(user, slug).filter(project=p).order_by("-updated_at")
    entries = (
        EngineeringTime.objects.filter(project=p, owner=user, issue_id__in=items.values("pk"))
        .select_related("session", "issue__project")
        .order_by("-start")
    )
    rows = []
    manual = agent = 0
    for e in entries:
        seconds = int((e.end - e.start).total_seconds())
        if e.session_id:
            agent += seconds
        else:
            manual += seconds
        rows.append(
            dict(
                id=e.pk,
                item_id=e.issue_id,
                key=key(e.issue),
                name=e.issue.name,
                agent=e.session.agent if e.session else "",
                start=e.start.astimezone(ZoneInfo(p.timezone)).strftime("%Y-%m-%d %H:%M:%S"),
                seconds=seconds,
                elapsed=duration(seconds),
                note=e.note,
            )
        )
    result.update(
        rows=rows,
        zone=p.timezone,
        manual=manual,
        agent=agent,
        total=manual + agent,
        elapsed=dict(manual=duration(manual), agent=duration(agent), total=duration(manual + agent)),
        items=[dict(id=i.pk, key=key(i), name=i.name) for i in items],
    )
    return result


def record_time(owner, item, start, end, note="", session=None):
    get_user_model().objects.select_for_update().get(pk=owner.pk)
    overlap = EngineeringTime.objects.filter(owner=owner, start__lt=end, end__gt=start)
    if overlap.exists():
        if session:
            return
        raise ValidationError("This overlaps time already recorded for your account.")
    return EngineeringTime.objects.create(
        owner=owner, issue=item, project=item.project, start=start, end=end, note=note, session=session
    )


@transaction.atomic
def time_change(user, slug, data):
    if data.get("action") == "remove":
        entry = get_object_or_404(
            EngineeringTime.objects.filter(
                owner=user,
                session=None,
                project__in=visible_projects(user, slug),
                issue_id__in=accessible(user, slug).values("pk"),
                project_id=F("issue__project_id"),
            ),
            pk=serializers.IntegerField().run_validation(data.get("entry_id")),
        )
        project_id = entry.project_id
        entry.delete()
        return dict(project_id=project_id)
    item = get_object_or_404(accessible(user, slug), pk=uid(data.get("item_id")))
    if data.get("action") == "pulse":
        session = get_object_or_404(
            EngineeringSession.objects.select_for_update(),
            issue=item,
            project=item.project,
            owner=user,
            pk=uid(data.get("session_id")),
            ended_at=None,
            status="working",
        )
        now = timezone.now()
        entry = pulse(session, item, now)
        session.save(update_fields=["updated_at"])
        return dict(project_id=item.project_id, seconds=int((now - entry.start).total_seconds()) if entry else 0)
    if data.get("action") != "log":
        raise ValidationError("Choose a time action.")
    minutes = serializers.IntegerField(min_value=1, max_value=1440).run_validation(data.get("minutes"))
    start = serializers.DateTimeField(default_timezone=ZoneInfo(item.project.timezone)).run_validation(
        data.get("start")
    )
    start = start.astimezone(ZoneInfo("UTC"))
    end = start + timedelta(minutes=minutes)
    if end > timezone.now():
        raise ValidationError("Only elapsed work can be logged.")
    note = serializers.CharField(max_length=255, allow_blank=True).run_validation(data.get("note", ""))
    e = record_time(user, item, start, end, note)
    return dict(id=e.pk, project_id=item.project_id)


def pulse(session, item, now):
    # Count only continuous working intervals. A new signal after idle time starts a fresh window.
    if (
        session.status == "working"
        and session.updated_at
        and timedelta(seconds=1) <= now - session.updated_at <= timedelta(seconds=90)
    ):
        return record_time(session.owner, item, session.updated_at, now, session=session)


def completed(user, slug, milestone):
    return [
        dict(id=str(i.pk), key=key(i), name=i.name)
        for i in accessible(user, slug)
        .filter(project=milestone.project, engineering__milestone=milestone, state__group="completed")
        .exclude(engineering__is_epic=True)
        .order_by("sequence_id")
    ]


def release_rows(user, slug, params):
    p, result = base(user, slug, params)
    if not p:
        return result
    rows = []
    allowed = set(str(pk) for pk in accessible(user, slug).filter(project=p).values_list("pk", flat=True))
    for r in (
        EngineeringRelease.objects.filter(project=p, milestone__project=p)
        .select_related("milestone__project")
        .prefetch_related("deployments")
        .order_by("-created_at")
    ):
        items = [i for i in r.items if i["id"] in allowed] if r.published_at else completed(user, slug, r.milestone)
        notes = "\n".join(f"- {i['key']} · {i['name']}" for i in items)
        rows.append(
            dict(
                id=r.pk,
                version=r.version,
                milestone=r.milestone.name,
                items=items,
                notes=notes,
                published=r.published_at,
                deployments=[
                    dict(environment=d.environment, url=d.url, status=d.status, at=d.deployed_at)
                    for d in reversed(list(r.deployments.all()))
                ],
            )
        )
    result.update(
        rows=rows, milestones=list(EngineeringMilestone.objects.filter(project=p, archived=False).values("id", "name"))
    )
    return result


@transaction.atomic
def release_change(user, slug, data):
    p = project_for(user, slug, data, admin=True, lock=True)
    action = data.get("action")
    if action == "draft":
        m = get_object_or_404(EngineeringMilestone, project=p, archived=False, pk=uid(data.get("milestone_id")))
        version = serializers.CharField(max_length=80).run_validation(data.get("version"))
        if EngineeringRelease.objects.filter(project=p, version__iexact=version).exists():
            raise ValidationError("Version already exists.")
        release = EngineeringRelease.objects.create(project=p, version=version, milestone=m)
    else:
        release = get_object_or_404(
            EngineeringRelease.objects.select_for_update(),
            project=p,
            pk=uid(data.get("release_id")),
            milestone__project=p,
        )
        if action == "publish" and not release.published_at:
            release.items = completed(user, slug, release.milestone)
            if not release.items:
                raise ValidationError("Complete work in the milestone before publishing.")
            release.published_at = timezone.now()
            release.save()
        elif action == "deployment" and release.published_at:
            url = serializers.URLField(max_length=500).run_validation(data.get("url"))
            parts = urlsplit(url)
            if parts.scheme != "https" or parts.username or parts.password:
                raise ValidationError("Use an HTTPS deployment link without credentials.")
            status = serializers.ChoiceField(choices=["succeeded", "failed", "rolled back"]).run_validation(
                data.get("status")
            )
            env = serializers.CharField(max_length=50).run_validation(data.get("environment"))
            EngineeringDeployment.objects.get_or_create(
                release=release, environment=env, url=url, status=status, defaults={"author": user}
            )
        else:
            raise ValidationError("Check the release status before continuing.")
    return dict(id=release.pk, project_id=p.pk)
