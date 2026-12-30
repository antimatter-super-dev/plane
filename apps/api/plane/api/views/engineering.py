# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import math

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q, Exists, OuterRef
from django.urls import reverse
from django.shortcuts import get_object_or_404, redirect, render
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.response import Response
from rest_framework.views import APIView

from plane.api.views.base import BaseAPIView
from plane.app.permissions import ROLE
from plane.bgtasks.engineering import CADENCES, PR
from plane.db.models import Issue, Project, ProjectMember, WorkspaceMember
from plane.db.models.issue import (
    EngineeringBuild,
    EngineeringDocument,
    EngineeringEvent,
    EngineeringItem,
    EngineeringRule,
    EngineeringMilestone,
    EngineeringSession,
)
from plane.db.engineering import TRIGGERS, ACTIONS, annotated, candidates, describe, edit_graph, key, managed_projects


def visible_projects(user, slug):
    workspaces = WorkspaceMember.objects.filter(
        member=user, workspace__slug=slug, is_active=True, role__gte=ROLE.MEMBER.value, workspace__deleted_at=None
    ).values("workspace_id")
    projects = ProjectMember.objects.filter(
        member=user, workspace_id__in=workspaces, is_active=True, role__gte=ROLE.MEMBER.value, project__deleted_at=None
    ).values("project_id")
    return Project.objects.filter(pk__in=projects, workspace_id__in=workspaces, archived_at=None)


def accessible(user, slug):
    return (
        annotated(Issue.issue_objects.filter(project__in=visible_projects(user, slug), workspace__slug=slug))
        .annotate(
            claimed=Exists(
                EngineeringSession.objects.filter(
                    issue_id=OuterRef("pk"), project_id=OuterRef("project_id"), ended_at=None
                )
            )
        )
        .select_related("state", "project", "engineering", "engineering__milestone")
    )


FIELD_TYPES = ("text", "number", "date", "boolean", "url")


class FieldValue(serializers.Field):
    def to_representation(self, value):
        return value

    def to_internal_value(self, data):
        if isinstance(data, str):
            return serializers.CharField(max_length=512, allow_blank=True).run_validation(data)
        if not isinstance(data, dict) or set(data) != {"type", "value"} or data["type"] not in FIELD_TYPES:
            raise serializers.ValidationError("Choose a valid field type and value.")
        kind, value = data["type"], data["value"]
        if kind == "text":
            return serializers.CharField(max_length=512, allow_blank=True).run_validation(value)
        if kind == "number":
            if isinstance(value, bool):
                raise serializers.ValidationError("Enter a number.")
            value = serializers.FloatField().run_validation(value)
            if not math.isfinite(value):
                raise serializers.ValidationError("Enter a finite number.")
        elif kind == "boolean":
            value = serializers.BooleanField().run_validation(value)
        elif kind == "date":
            value = serializers.DateField(input_formats=["%Y-%m-%d"]).run_validation(value).isoformat()
        elif kind == "url":
            value = serializers.URLField(max_length=512).run_validation(value)
            if not value.startswith(("https://", "http://")):
                raise serializers.ValidationError("Use an HTTP or HTTPS URL.")
        return {"type": kind, "value": value}


class Settings(serializers.Serializer):
    fields = serializers.DictField(child=FieldValue(), required=False)
    cadence = serializers.ChoiceField(choices=CADENCES, allow_blank=True, required=False)
    pull_request = serializers.CharField(max_length=200, allow_blank=True, required=False)
    complete_on_merge = serializers.BooleanField(required=False)

    def validate_fields(self, fields):
        if len(fields) > 32 or any(not name.strip() or len(name) > 64 for name in fields):
            raise serializers.ValidationError("Use up to 32 field names of 1–64 characters.")
        return fields

    def validate_pull_request(self, url):
        if url and not PR.fullmatch(url):
            raise serializers.ValidationError("Expected https://github.com/owner/repo/pull/123")
        return url


class Graph(serializers.Serializer):
    is_epic = serializers.BooleanField(required=False)
    epic = serializers.CharField(required=False, allow_blank=True, max_length=24)
    blocked_by = serializers.ListField(child=serializers.CharField(max_length=24), required=False, max_length=100)


def serialize(item, graph=None):
    config = getattr(item, "engineering", None) or EngineeringItem()
    milestone = config.milestone
    return {
        "milestone": {"id": milestone.id, "name": milestone.name, "archived": milestone.archived}
        if milestone and milestone.project_id == item.project_id
        else None,
        "claimable": bool(
            item.state and item.state.group not in ("completed", "cancelled") and not item.blocked and not item.claimed
        ),
        "id": item.id,
        "key": f"{item.project.identifier}-{item.sequence_id}",
        "project": item.project.name,
        "project_id": item.project_id,
        "name": item.name,
        "priority": item.priority,
        "state": item.state.name if item.state else "",
        "target_date": item.target_date,
        "pull_state": config.pull_state,
        "successor_id": config.successor_id,
        **Settings(config).data,
        **(graph if graph is not None else describe([item])[item.pk]),
    }


@transaction.atomic
def change(user, slug, pk, data):
    graph = Graph(data=data, partial=True)
    graph.is_valid(raise_exception=True)
    if graph.validated_data:
        edit_graph(accessible(user, slug), pk, graph.validated_data)
    item = get_object_or_404(accessible(user, slug).select_for_update(of=("self",)), pk=pk)
    config, _ = EngineeringItem.objects.get_or_create(issue=item)
    serializer = Settings(data=data)
    serializer.is_valid(raise_exception=True)
    values = serializer.validated_data
    if values.get("cadence") and config.successor_id:
        raise serializers.ValidationError("Change recurrence on the latest occurrence.")
    if "cadence" in values and values["cadence"] != config.cadence:
        config.anchor_day = item.target_date.day if item.target_date else None
    if values.get("pull_request", config.pull_request) != config.pull_request:
        config.discovery_disabled = not values["pull_request"]
        config.pull_state = ""
        config.complete_on_merge = False
    for attr, value in values.items():
        setattr(config, attr, value)
    if config.complete_on_merge and not config.pull_request:
        raise serializers.ValidationError("Choose a pull request before enabling merge completion.")
    config.save()
    changed = sorted(set(values) | set(graph.validated_data))
    if changed:
        EngineeringEvent.objects.create(
            project=item.project, issue=item, actor=user, source="User", summary="Edited " + ", ".join(changed)
        )
    item.engineering = config
    return serialize(item)


def dashboard(user, slug, params):
    items = accessible(user, slug)
    summary = items.aggregate(
        total=Count("pk", filter=~Q(state__group__in=["completed", "cancelled"])),
        all_items=Count("pk"),
        epics=Count("pk", filter=Q(engineering__is_epic=True)),
        blocked_items=Count("pk", filter=Q(blocked=True) & ~Q(state__group__in=["completed", "cancelled"])),
        started=Count("pk", filter=Q(state__group="started")),
        review=Count("pk", filter=Q(engineering__pull_state="open")),
        recurring=Count("pk", filter=Q(engineering__cadence__in=CADENCES)),
    )
    summary["blocked"] = summary.pop("blocked_items")
    if params.get("q"):
        items = items.filter(Q(name__icontains=params["q"]) | Q(project__identifier__iexact=params["q"]))
    if params.get("scope") == "epics":
        items = items.filter(engineering__is_epic=True)
    elif params.get("scope") == "blocked":
        items = items.filter(blocked=True).exclude(state__group__in=["completed", "cancelled"])
    elif params.get("scope") == "review":
        items = items.filter(engineering__pull_state="open")
    elif params.get("scope") == "recurring":
        items = items.filter(engineering__cadence__in=CADENCES)
    elif params.get("scope") != "all":
        items = items.exclude(state__group__in=["completed", "cancelled"])
    page = Paginator(items.order_by("target_date", "-updated_at", "id"), 50).get_page(params.get("page", 1))
    graph = describe(list(page))
    rows = [serialize(item, graph[item.pk]) for item in page]
    builds = (
        EngineeringBuild.objects.filter(
            project_id__in={r["project_id"] for r in rows},
            pull_request__in={r["pull_request"] for r in rows if r["pull_request"]},
        )
        .exclude(kind="revision")
        .order_by("-observed")
    )
    by_pr = {}
    for build in builds:
        by_pr.setdefault((build.project_id, build.pull_request), []).append(
            dict(
                name=build.name,
                status=build.status,
                url=build.url,
                kind=build.kind,
                sha=build.sha[:8],
                observed=build.observed,
            )
        )
    for row in rows:
        row["checks"] = by_pr.get((row["project_id"], row["pull_request"]), [])
    return {
        "summary": summary,
        "results": rows,
        "page": page.number,
        "pages": page.paginator.num_pages,
    }


class DashboardAPI(BaseAPIView):
    def get(self, request, slug):
        return Response(dashboard(request.user, slug, request.query_params))


class EngineeringAPI(BaseAPIView):
    def get(self, request, slug, pk):
        return Response(serialize(get_object_or_404(accessible(request.user, slug), pk=pk)))

    def patch(self, request, slug, pk):
        return Response(change(request.user, slug, pk, request.data))


class BoardSession(APIView):
    authentication_classes = [SessionAuthentication]

    def handle_exception(self, exc):
        if isinstance(exc, serializers.ValidationError):
            details = exc.detail
            while isinstance(details, (dict, list)) and details:
                details = next(iter(details.values())) if isinstance(details, dict) else details[0]
            return render(
                self.request, "engineering.html", {"error": str(details), "slug": self.kwargs["slug"]}, status=400
            )
        return super().handle_exception(exc)


class Board(BoardSession):
    def get(self, request, slug):
        result = dashboard(request.user, slug, request.GET)
        item_ids = [row["id"] for row in result["results"]]
        active = {s.issue_id: s for s in EngineeringSession.objects.filter(issue_id__in=item_ids, ended_at=None)}
        milestones = list(
            EngineeringMilestone.objects.filter(
                project__in=visible_projects(request.user, slug), archived=False
            ).order_by("target_date")
        )
        docs = {}
        for doc in EngineeringDocument.objects.filter(issue_id__in=item_ids):
            docs.setdefault((doc.project_id, doc.issue_id), []).append(doc)
        for row in result["results"]:
            row["documents"] = docs.get((row["project_id"], row["id"]), [])
            session = active.get(row["id"])
            row["session"] = session if session and session.project_id == row["project_id"] else None
            row["options"] = [m for m in milestones if m.project_id == row["project_id"]]
            row["blocker_keys"] = ", ".join(b["key"] for b in row["blocked_by"])
            row["pairs"] = [
                (name, val["type"], val["value"]) if isinstance(val, dict) else (name, "text", val)
                for name, val in row["fields"].items()
            ]
        return render(
            request,
            "engineering.html",
            {
                **result,
                "slug": slug,
                "projects": managed_projects(request.user, slug),
                "rules": rules(request.user, slug),
                "groups": ["backlog", "unstarted", "started"],
                "priorities": ["none", "low", "medium", "high", "urgent"],
                "triggers": TRIGGERS,
                "actions": ACTIONS,
                "cadences": CADENCES,
                "field_types": FIELD_TYPES,
                "q": request.GET.get("q", ""),
                "scope": request.GET.get("scope", ""),
            },
        )

    def post(self, request, slug, pk):
        if "graph" in request.POST:
            change(
                request.user,
                slug,
                pk,
                {
                    "is_epic": "is_epic" in request.POST,
                    "epic": request.POST.get("epic", ""),
                    "blocked_by": [k.strip() for k in request.POST.get("blocked_by", "").split(",") if k.strip()],
                },
            )
            return redirect("engineering-board", slug=slug)
        names = request.POST.getlist("name")
        values = request.POST.getlist("value")
        kinds = request.POST.getlist("kind") or ["text"] * len(names)
        if not len(names) == len(values) == len(kinds):
            raise serializers.ValidationError("Each field needs a name, type and value.")
        fields = {k.strip(): {"type": kind, "value": v} for k, kind, v in zip(names, kinds, values) if k.strip()}
        if len(fields) != sum(bool(k.strip()) for k in names):
            raise serializers.ValidationError("Field names must be unique.")
        change(
            request.user,
            slug,
            pk,
            {
                "fields": fields,
                "cadence": request.POST.get("cadence", ""),
                "pull_request": request.POST.get("pull_request", ""),
                "complete_on_merge": "complete" in request.POST,
            },
        )
        return redirect("engineering-board", slug=slug)


class RuleSpec(serializers.Serializer):
    condition = serializers.ChoiceField(choices=["blocked", "dated", "critical"], allow_blank=True, default="")
    otherwise = serializers.ChoiceField(choices=ACTIONS, allow_blank=True, default="")
    priority_filter = serializers.ChoiceField(
        choices=["urgent", "high", "medium", "low", "none"], allow_blank=True, default=""
    )
    group_filter = serializers.ChoiceField(choices=["backlog", "unstarted", "started"], allow_blank=True, default="")
    notify = serializers.BooleanField(default=False)
    project_id = serializers.UUIDField()
    trigger = serializers.ChoiceField(choices=TRIGGERS)
    action = serializers.ChoiceField(choices=ACTIONS)

    def validate(self, attrs):
        if bool(attrs["condition"]) != bool(attrs["otherwise"]):
            raise serializers.ValidationError("Choose both a branch condition and an alternative action.")
        if attrs["otherwise"]:
            if attrs["otherwise"] == attrs["action"]:
                raise serializers.ValidationError("Choose different actions for each branch.")
            self.validate(dict(attrs, condition="", otherwise="", action=attrs["otherwise"]))
        if attrs["trigger"] == "blocked" and attrs["action"] in ("start", "complete"):
            raise serializers.ValidationError("Blocked items can only have their priority raised.")
        if attrs["action"] == "complete" and attrs["trigger"] != "epic_ready":
            raise serializers.ValidationError(
                "Only finished epics can be completed by a rule. Set merge completion per item."
            )
        return attrs


def rules(user, slug):
    result = []
    for rule in (
        EngineeringRule.objects.filter(project__in=managed_projects(user, slug))
        .select_related("project")
        .order_by("pk")
    ):
        matches = candidates(rule).select_related("project").order_by("sequence_id")
        recent = (
            rule.runs.filter(issue__project=rule.project, issue__deleted_at=None)
            .select_related("issue__project")
            .order_by("-pk")
        )
        result.append(
            {
                "id": rule.pk,
                "project_id": rule.project_id,
                "project": rule.project.identifier,
                "trigger": rule.trigger,
                "action": rule.action,
                "enabled": rule.enabled,
                "condition": rule.condition,
                "otherwise": rule.otherwise,
                "priority_filter": rule.priority_filter,
                "group_filter": rule.group_filter,
                "notify": rule.notify,
                "description": f"{TRIGGERS[rule.trigger]} → {ACTIONS[rule.action]}",
                "match_count": matches.count(),
                "preview": [key(i) for i in matches[:10]],
                "run_count": recent.count(),
                "recent": [
                    {"item": key(r.issue), "before": r.before, "after": r.after, "at": r.applied_at} for r in recent[:5]
                ],
            }
        )
    return result


@transaction.atomic
def configure(user, slug, data):
    projects = managed_projects(user, slug)
    if "rule_id" in data:
        pk = serializers.IntegerField(min_value=1).run_validation(data["rule_id"])
        rule = get_object_or_404(EngineeringRule.objects.select_for_update().filter(project__in=projects), pk=pk)
        if "trigger" in data:
            if rule.enabled:
                raise serializers.ValidationError("Pause the rule before editing.")
            spec = RuleSpec(data={**{k: data.get(k) for k in data}, "project_id": str(rule.project_id)})
            spec.is_valid(raise_exception=True)
            values = spec.validated_data
            get_object_or_404(projects.select_for_update(), pk=rule.project_id)
            if (
                EngineeringRule.objects.filter(project=rule.project, trigger=values["trigger"], action=values["action"])
                .exclude(pk=pk)
                .exists()
            ):
                raise serializers.ValidationError("That trigger and action already exist. Edit the existing rule.")
            for k, v in values.items():
                setattr(rule, k, v)
            rule.created_by = user
            rule.save()
            return rule.pk
        rule.enabled = serializers.BooleanField().run_validation(data.get("enabled"))
        if rule.enabled:
            rule.created_by = user
        rule.save()
    else:
        spec = RuleSpec(data=data)
        spec.is_valid(raise_exception=True)
        values = spec.validated_data
        project = get_object_or_404(projects.select_for_update(), pk=values.pop("project_id"))
        rule, created = EngineeringRule.objects.get_or_create(
            project=project,
            trigger=values.pop("trigger"),
            action=values.pop("action"),
            defaults={"created_by": user, **values},
        )
        if not created and any(k in data and getattr(rule, k) != v for k, v in values.items()):
            raise serializers.ValidationError(
                "That trigger and action already exist. Pause the rule and edit its conditions."
            )
    return rule.pk


class RulesAPI(BaseAPIView):
    def get(self, request, slug):
        return Response({"rules": rules(request.user, slug)})

    def post(self, request, slug):
        pk = configure(request.user, slug, request.data)
        return Response(next(r for r in rules(request.user, slug) if r["id"] == pk))


class BoardRules(BoardSession):
    def post(self, request, slug):
        configure(request.user, slug, request.POST)
        return redirect(reverse("engineering-board", kwargs={"slug": slug}) + "?rules=1#workflows")
