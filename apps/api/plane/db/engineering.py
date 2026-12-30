# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from collections import defaultdict
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Case, When, Value, CharField
from django.utils import timezone
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from plane.app.permissions import ROLE
from plane.db.models import Issue, Project, ProjectMember, State, WorkspaceMember
from plane.db.models.issue import EngineeringItem, EngineeringRule, EngineeringRun, IssueRelation

TRIGGERS = {
    "failed_ci": "Linked check or workflow failed",
    "due_soon": "Due within three days",
    "stale": "No item updates for 14 days",
    "blocked": "Has unfinished blockers",
    "cleared": "All blockers completed",
    "overdue": "Past target date",
    "epic_ready": "All epic items completed",
    "merged": "Linked pull request merged",
}
ACTIONS = {
    "high": "Raise to high priority",
    "urgent": "Raise to urgent priority",
    "start": "Start work",
    "complete": "Mark complete",
}


def managed_projects(user, slug):
    workspaces = WorkspaceMember.objects.filter(
        workspace__slug=slug,
        workspace__deleted_at=None,
        member=user,
        member__is_active=True,
        is_active=True,
        role__gte=ROLE.MEMBER.value,
    )
    projects = ProjectMember.objects.filter(
        workspace_id__in=workspaces.values("workspace_id"), member=user, is_active=True, role=ROLE.ADMIN.value
    )
    return Project.objects.filter(id__in=projects.values("project_id"), workspace__slug=slug, archived_at=None)


def annotated(items):
    links = IssueRelation.objects.filter(issue_id=OuterRef("pk"), relation_type="blocked_by")
    # Even a blocker outside the visible graph must prevent automatic advancement.
    unfinished = links.exclude(related_issue__state__group="completed").filter(related_issue__deleted_at=None)
    return items.annotate(has_blockers=Exists(links), blocked=Exists(unfinished))


def key(item):
    return f"{item.project.identifier}-{item.sequence_id}"


def describe(items):
    """Fetch the visible graph for a page without exposing cross-project references."""
    rows = {
        i.pk: {
            "is_epic": getattr(getattr(i, "engineering", None), "is_epic", False),
            "epic": None,
            "members": [],
            "blocked_by": [],
            "blocking": [],
            "blocked": i.blocked,
        }
        for i in items
    }
    if not rows:
        return rows
    links = list(
        IssueRelation.objects.filter(
            Q(issue_id__in=rows) | Q(related_issue_id__in=rows), relation_type="blocked_by"
        ).values_list("issue_id", "related_issue_id")
    )
    memberships = list(
        EngineeringItem.objects.filter(Q(issue_id__in=rows) | Q(epic_id__in=rows), epic_id__isnull=False).values_list(
            "issue_id", "epic_id"
        )
    )
    ids = {pk for pair in links + memberships for pk in pair}
    nodes = {
        i.pk: i
        for i in Issue.issue_objects.filter(pk__in=ids, project_id__in={i.project_id for i in items}).select_related(
            "project", "state"
        )
    }

    def ref(i):
        return {"key": key(i), "id": i.id, "name": i.name, "done": bool(i.state and i.state.group == "completed")}

    for left, right, member in [(a, b, False) for a, b in links] + [(a, b, True) for a, b in memberships]:
        if left not in nodes or right not in nodes or nodes[left].project_id != nodes[right].project_id:
            continue
        if member:
            if left in rows:
                rows[left]["epic"] = ref(nodes[right])
            if right in rows:
                rows[right]["members"].append(ref(nodes[left]))
        else:
            if left in rows:
                rows[left]["blocked_by"].append(ref(nodes[right]))
            if right in rows:
                rows[right]["blocking"].append(ref(nodes[left]))
    for row in rows.values():
        row["completed_count"] = sum(m["done"] for m in row["members"])
    return rows


@transaction.atomic
def edit_graph(items, pk, data):
    project_id = get_object_or_404(items, pk=pk).project_id
    # Serialize edits per project so simultaneous A → B and B → A writes cannot both pass.
    project = Project.objects.select_for_update().get(pk=project_id)
    scoped = items.filter(project=project)
    item = get_object_or_404(scoped.select_for_update(of=("self",)), pk=pk)
    config, _ = EngineeringItem.objects.get_or_create(issue=item)

    def resolve(value):
        prefix, _, seq = value.strip().upper().rpartition("-")
        if prefix != project.identifier or not seq.isdecimal() or len(seq) > 9:
            raise ValidationError("Use a work item key from the same project.")
        target = scoped.filter(sequence_id=int(seq)).exclude(pk=pk).first()
        if not target:
            raise ValidationError("Choose a different active item in this project.")
        return target

    if "epic" in data:
        target = resolve(data["epic"]) if data["epic"] else None
        if target and not getattr(getattr(target, "engineering", None), "is_epic", False):
            raise ValidationError("Choose an epic.")
        config.epic = target
    if "is_epic" in data:
        config.is_epic = data["is_epic"]
        if not config.is_epic and EngineeringItem.objects.filter(epic=item, issue__deleted_at=None).exists():
            raise ValidationError("Remove the epic's members first.")
    if config.is_epic and config.epic_id:
        raise ValidationError("Epics cannot be nested.")
    config.save(update_fields=["epic", "is_epic"])
    if "blocked_by" not in data:
        return
    wanted = {resolve(value).pk for value in data["blocked_by"]}
    existing = IssueRelation.objects.filter(
        issue=item, relation_type="blocked_by", related_issue_id__in=scoped.values("pk")
    )
    current = set(existing.values_list("related_issue_id", flat=True))
    edges = defaultdict(set)
    for a, b in IssueRelation.objects.filter(issue__project=project, relation_type="blocked_by").values_list(
        "issue_id", "related_issue_id"
    ):
        edges[a].add(b)
    todo = list(wanted - current)
    seen = set()
    while todo:
        node = todo.pop()
        if node == pk:
            raise ValidationError("This dependency would create a cycle.")
        if node not in seen:
            seen.add(node)
            todo.extend(edges[node])
    if IssueRelation.objects.filter(issue=item, related_issue_id__in=wanted - current).exists():
        raise ValidationError("That pair already has another relation.")
    if current - wanted:
        existing.filter(related_issue_id__in=current - wanted).delete()
    for target in wanted - current:
        IssueRelation.objects.create(project=project, issue=item, related_issue_id=target, relation_type="blocked_by")


def candidates(rule):
    items = (
        annotated(Issue.issue_objects.filter(project=rule.project))
        .exclude(state__group__in=["completed", "cancelled"])
        .exclude(pk__in=rule.runs.values("issue_id"))
    )
    if rule.priority_filter:
        items = items.filter(priority=rule.priority_filter)
    if rule.group_filter:
        items = items.filter(state__group=rule.group_filter)
    if rule.trigger == "blocked":
        items = items.filter(blocked=True)
    elif rule.trigger == "cleared":
        items = items.filter(has_blockers=True, blocked=False)
    elif rule.trigger == "overdue":
        items = items.filter(target_date__lt=timezone.localdate(timezone=ZoneInfo(rule.project.timezone)))
    elif rule.trigger == "due_soon":
        today = timezone.localdate(timezone=ZoneInfo(rule.project.timezone))
        items = items.filter(target_date__range=(today, today + timedelta(days=3)))
    elif rule.trigger == "stale":
        items = items.filter(updated_at__lte=timezone.now() - timedelta(days=14))
    elif rule.trigger == "failed_ci":
        from plane.db.models.issue import EngineeringBuild

        failed = EngineeringBuild.objects.filter(
            project=rule.project,
            kind__in=["workflow_run", "check_run"],
            status__in=["failure", "timed_out", "action_required", "startup_failure"],
        )
        items = items.exclude(engineering__pull_request="").filter(
            engineering__pull_request__in=failed.values("pull_request")
        )
    elif rule.trigger == "merged":
        items = items.filter(engineering__pull_state="merged")
    elif rule.trigger == "epic_ready":
        members = EngineeringItem.objects.filter(
            epic_id=OuterRef("pk"), issue__deleted_at=None, issue__project=rule.project
        )
        items = items.filter(
            Exists(members), ~Exists(members.exclude(issue__state__group="completed")), engineering__is_epic=True
        )
    else:
        return items.none()
    action = Value(rule.action)
    if rule.condition:
        condition = {
            "blocked": Q(blocked=True),
            "dated": Q(target_date__isnull=False),
            "critical": Q(priority__in=["urgent", "high"]),
        }[rule.condition]
        action = Case(When(condition, then=action), default=Value(rule.otherwise), output_field=CharField())
    return items.annotate(chosen_action=action).filter(
        (Q(chosen_action="high") & ~Q(priority__in=["high", "urgent"]))
        | (Q(chosen_action="urgent") & ~Q(priority="urgent"))
        | Q(chosen_action="start", blocked=False, state__group__in=["backlog", "unstarted"])
        | Q(chosen_action="complete", blocked=False)
    )


@transaction.atomic
def apply_rule(rule_id, pk):
    rule = (
        EngineeringRule.objects.select_for_update(of=("self",))
        .select_related("project__workspace", "created_by")
        .get(pk=rule_id)
    )
    if (
        not rule.enabled
        or not rule.created_by
        or not managed_projects(rule.created_by, rule.project.workspace.slug).filter(pk=rule.project_id).exists()
    ):
        return
    # Recheck eligibility after acquiring the lock to respect concurrent changes.
    if not Issue.objects.select_for_update().filter(pk=pk, project=rule.project).first():
        return
    item = candidates(rule).filter(pk=pk).first()
    if not item:
        return
    if item.chosen_action in ("urgent", "high"):
        before, after = item.priority, item.chosen_action
        item.priority = after
    else:
        group = {"start": "started", "complete": "completed"}[item.chosen_action]
        state = State.objects.filter(project=rule.project, group=group).order_by("sequence").first()
        if not state:
            raise ValidationError("Workflow target state missing")
        before, after = item.state.name if item.state else "", state.name
        item.state = state
    item.save(disable_auto_set_user=True)
    event = EngineeringRun.objects.create(rule=rule, issue=item, before=before, after=after)
    if rule.notify:
        from plane.db.models import Notification

        title = f"{key(item)} · {before} → {after}"
        Notification.objects.create(
            workspace=rule.project.workspace,
            project=rule.project,
            receiver=rule.created_by,
            sender="in_app:issue_activities:updated",
            triggered_by=rule.created_by,
            entity_identifier=item.pk,
            entity_name="issue",
            title=title,
            message=title,
            message_stripped=title,
            data={
                "issue": {
                    "id": str(item.pk),
                    "name": item.name,
                    "identifier": rule.project.identifier,
                    "sequence_id": item.sequence_id,
                    "state_name": item.state.name if item.state else "",
                    "state_group": item.state.group if item.state else "",
                },
                "issue_activity": {
                    "id": str(event.pk),
                    "verb": "updated",
                    "actor": str(rule.created_by_id),
                    "field": "priority" if item.chosen_action in ("high", "urgent") else "state",
                    "old_value": before,
                    "new_value": after,
                },
            },
        )


def run_checked(rule, pk):
    """Persist failures outside the rolled-back action, continuing the batch."""
    from plane.db.models.issue import EngineeringEvent
    import logging

    try:
        apply_rule(rule.pk, pk)
    except Exception as exc:
        logging.getLogger("plane.worker").exception("Engineering rule %s failed", rule.pk)
        EngineeringEvent.objects.create(
            project=rule.project,
            issue_id=pk,
            source="Rule failure",
            summary=f"{rule.pk} · {rule.trigger} → {rule.action} · {type(exc).__name__}",
        )
