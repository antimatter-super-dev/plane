# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.response import Response
from rest_framework.views import APIView

from plane.api.views.base import BaseAPIView
from plane.app.permissions import ROLE
from plane.bgtasks.engineering import CADENCES, PR
from plane.db.models import Issue, ProjectMember, WorkspaceMember
from plane.db.models.issue import EngineeringItem


def accessible(user, slug):
    workspaces = WorkspaceMember.objects.filter(
        member=user, workspace__slug=slug, is_active=True, role__gte=ROLE.MEMBER.value, workspace__deleted_at=None
    ).values("workspace_id")
    projects = ProjectMember.objects.filter(
        member=user, workspace_id__in=workspaces, is_active=True, role__gte=ROLE.MEMBER.value, project__deleted_at=None
    ).values("project_id")
    return Issue.issue_objects.filter(project_id__in=projects, workspace_id__in=workspaces).select_related(
        "state", "project", "engineering"
    )


class Settings(serializers.Serializer):
    fields = serializers.DictField(child=serializers.CharField(max_length=512, allow_blank=True), required=False)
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


def serialize(item):
    config = getattr(item, "engineering", None) or EngineeringItem()
    return {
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
    }


@transaction.atomic
def change(user, slug, pk, data):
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
        config.pull_state = ""
        config.complete_on_merge = False
    for key, value in values.items():
        setattr(config, key, value)
    if config.complete_on_merge and not config.pull_request:
        raise serializers.ValidationError("Choose a pull request before enabling merge completion.")
    config.save()
    item.engineering = config
    return serialize(item)


def dashboard(user, slug, params):
    items = accessible(user, slug)
    summary = items.aggregate(
        total=Count("pk", filter=~Q(state__group__in=["completed", "cancelled"])),
        all_items=Count("pk"),
        started=Count("pk", filter=Q(state__group="started")),
        review=Count("pk", filter=Q(engineering__pull_state="open")),
        recurring=Count("pk", filter=Q(engineering__cadence__in=CADENCES)),
    )
    if params.get("q"):
        items = items.filter(Q(name__icontains=params["q"]) | Q(project__identifier__iexact=params["q"]))
    if params.get("scope") == "review":
        items = items.filter(engineering__pull_state="open")
    elif params.get("scope") == "recurring":
        items = items.filter(engineering__cadence__in=CADENCES)
    elif params.get("scope") != "all":
        items = items.exclude(state__group__in=["completed", "cancelled"])
    page = Paginator(items.order_by("target_date", "-updated_at", "id"), 50).get_page(params.get("page", 1))
    return {
        "summary": summary,
        "results": [serialize(item) for item in page],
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


class Board(APIView):
    authentication_classes = [SessionAuthentication]

    def get(self, request, slug):
        result = dashboard(request.user, slug, request.GET)
        for row in result["results"]:
            row["pairs"] = list(row["fields"].items())
        return render(
            request,
            "engineering.html",
            {
                **result,
                "slug": slug,
                "cadences": CADENCES,
                "q": request.GET.get("q", ""),
                "scope": request.GET.get("scope", ""),
            },
        )

    def post(self, request, slug, pk):
        names = request.POST.getlist("name")
        values = request.POST.getlist("value")
        fields = {k.strip(): v for k, v in zip(names, values) if k.strip()}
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
