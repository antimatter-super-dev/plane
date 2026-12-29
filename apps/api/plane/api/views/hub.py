# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import json
import secrets
from django.core.cache import cache
from plane.bgtasks.engineering_notifications import send_mail
import os
import re
from collections import Counter, defaultdict, deque
from datetime import timedelta
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from rest_framework import serializers
from rest_framework.exceptions import ValidationError, PermissionDenied

from plane.api.views import shipping
from plane.api.views.engineering import BoardSession, accessible, visible_projects
from plane.api.views.delivery import project_for, uid
from plane.db.engineering import key, managed_projects
from plane.db.models.issue import (
    EngineeringPanel,
    EngineeringSubscription,
    EngineeringPortal,
    EngineeringDocument,
    EngineeringRemote,
    IssueRelation,
)
from plane.license.utils.encryption import encrypt_data

WIDGETS = {
    "status": "Open by state",
    "priority": "Open by priority",
    "due": "Due this week",
    "blockers": "Blocked work",
    "delivery": "Weekly completions",
    "progress": "Completion",
}
PAGES = {
    "dashboard": "Dashboards",
    "graph": "Dependencies",
    "github": "GitHub",
    "actions": "Actions & reviews",
    "ready": "Release readiness",
    "forms": "Work item templates",
    "runs": "Automation history",
    "updates": "Upstream",
    "docs": "AppFlowy",
    "alerts": "Notifications",
    "portal": "Client portal",
}


def repository(project):
    return next(
        (repo for repo, pid in json.loads(os.getenv("PLANE_HOOKS", "{}")).items() if pid == str(project.pk)), None
    )


def metrics(items, widgets, zone):
    today = timezone.localdate(timezone=zone)
    active = [i for i in items if not i.state or i.state.group not in ("completed", "cancelled")]
    done = [
        i.completed_at.astimezone(zone).date()
        for i in items
        if i.completed_at and i.state and i.state.group == "completed"
    ]
    weeks = [today - timedelta(days=n) for n in (27, 20, 13, 6)]
    charts = {
        "status": Counter(i.state.name if i.state else "No state" for i in active),
        "priority": Counter(i.priority for i in active),
        "delivery": {d.strftime("%b %d"): sum(d <= x < d + timedelta(days=7) for x in done) for d in weeks},
        "progress": {"Complete": len(done), "Open": len(active)},
    }
    lists = {
        "due": [i for i in active if i.target_date and i.target_date <= today + timedelta(days=6)],
        "blockers": [i for i in active if i.blocked],
    }
    for name in widgets:
        chart = charts.get(name, {})
        yield dict(name=WIDGETS[name], bars=chart.items(), maximum=max([1, *chart.values()]), tasks=lists.get(name, []))


def graph(items):
    # Longest remaining dependency path by scheduled calendar days, using one day for undated tasks.
    nodes = {i.pk: i for i in items if not i.state or i.state.group not in ("completed", "cancelled")}
    children = defaultdict(set)
    incoming = Counter()
    for child, parent in IssueRelation.objects.filter(
        issue_id__in=nodes, related_issue_id__in=nodes, relation_type="blocked_by"
    ).values_list("issue_id", "related_issue_id"):
        if child not in children[parent]:
            children[parent].add(child)
            incoming[child] += 1
    connected = set(children) | set(incoming)
    queue = deque(k for k in nodes if k in connected and not incoming[k])
    depth = Counter()
    cost = Counter()
    previous = {}
    layers = defaultdict(list)
    while queue:
        k = queue.popleft()
        item = nodes[k]
        cost[k] += max(1, (item.target_date - item.start_date).days + 1) if item.start_date and item.target_date else 1
        layers[depth[k]].append(k)
        for child in sorted(children[k]):
            depth[child] = max(depth[child], depth[k] + 1)
            if cost[child] < cost[k]:
                cost[child] = cost[k]
                previous[child] = k
            incoming[child] -= 1
            if not incoming[child]:
                queue.append(child)
    chain = []
    tail = max(cost, key=cost.get, default=None)
    while tail is not None:
        chain.append(tail)
        tail = previous.get(tail)
    positions = {k: (16 + d * 248, 12 + n * 84) for d, layer in layers.items() for n, k in enumerate(layer)}
    edges = []
    for k, (x, y) in positions.items():
        for child in children[k]:
            if child in positions:
                end, ey = positions[child]
                edges.append((x + 194, y + 29, end, ey + 29, child in chain and previous.get(child) == k))
    return dict(
        width=max(1, len(layers)) * 248,
        height=max(map(len, layers.values()), default=1) * 84 + 12,
        nodes=[(nodes[k], x, y, k in chain) for k, (x, y) in positions.items()],
        edges=edges,
        chain=[nodes[k] for k in reversed(chain)],
        duration=max(cost.values(), default=0),
        cycles=[nodes[k] for k in connected if k not in positions],
    )


def text(data, k, n):
    return serializers.CharField(max_length=n).run_validation(data.get(k))


def catalog_for(user, p):
    operator = os.getenv("PLANE_GITHUB_OPERATOR")
    if operator:
        if operator != str(user.pk) or p.workspace.slug != os.getenv("PLANE_GITHUB_WORKSPACE"):
            return {}
        return cache.get("engineering-github:" + operator, {})
    default = repository(p)
    return {default: None} if default else {}


def remote_action(user, p, item, data, action):
    catalog = catalog_for(user, p)
    repo = data.get("repository") or repository(p)
    q = EngineeringRemote.objects.select_for_update().filter(project=p, issue=item)
    if action == "disconnect":
        operator = os.getenv("PLANE_GITHUB_OPERATOR")
        if operator and operator != str(user.pk):
            raise PermissionDenied()
        q.delete()
        return
    if repo not in catalog:
        raise ValidationError("Select an available repository from the GitHub App.")
    row = q.first() or EngineeringRemote(project=p, issue=item, repository=repo, repository_id=catalog[repo])
    if row.repository != repo or row.repository_id != catalog[repo]:
        raise ValidationError("The repository mapping changed. Disconnect before reconnecting.")
    row.owner = user
    if action == "branch":
        if row.branch_ready:
            raise ValidationError("This work item already has a branch.")
        row.branch = f"plane/{key(item)}-{slugify(item.name)[:64] or 'work'}"
    else:
        number = serializers.IntegerField(min_value=1, max_value=2147483647).run_validation(data.get("number"))
        if EngineeringRemote.objects.filter(repository=repo, number=number).exclude(issue=item).exists():
            raise ValidationError("This GitHub issue is already linked.")
        row.number = number
        row.direction = serializers.ChoiceField(choices=["import", "export"]).run_validation(data.get("direction"))
        row.baseline = {}
    row.status = "Pending GitHub authorization or next sync"
    row.save()


class Hub(BoardSession):
    def get(self, request, slug):
        user = request.user
        p = project_for(user, slug, request.GET)
        page = serializers.ChoiceField(choices=list(PAGES)).run_validation(request.GET.get("page", "dashboard"))
        ctx = dict(slug=slug, section="hub", pages=PAGES, page=page, projects=visible_projects(user, slug), p=p)
        if p:
            items = accessible(user, slug).filter(project=p).order_by("target_date", "sequence_id")
            admin = managed_projects(user, slug).filter(pk=p.pk).exists()
            ctx.update(items=items, admin=admin)
            if page == "dashboard":
                panels = EngineeringPanel.objects.filter(project=p, owner=user).order_by("name")
                panel = (
                    get_object_or_404(panels, pk=serializers.IntegerField().run_validation(request.GET["panel"]))
                    if request.GET.get("panel")
                    else None
                )
                chosen = panel.widgets if panel else list(WIDGETS)
                ctx.update(
                    panel=panel,
                    panels=panels,
                    widgets=WIDGETS,
                    chosen=chosen,
                    metrics=list(metrics(items, chosen, ZoneInfo(p.timezone))),
                )
            elif page in ("actions", "ready"):
                rows, standalone = shipping.evidence(p, items)
                if page == "ready":
                    ctx["gates"] = list(shipping.readiness(p, items, rows))
                else:
                    ctx.update(evidence=rows, standalone=standalone)
            elif page == "forms":
                ctx["forms"] = shipping.FORMS
            elif page == "runs" and admin:
                ctx["failures"] = list(shipping.history(p, items))
                ctx["runs"] = (
                    shipping.EngineeringRun.objects.filter(rule__project=p, issue__in=items)
                    .select_related("issue", "rule")
                    .order_by("-applied_at")[:100]
                )
            elif page == "updates" and admin:
                ctx["upstream"] = cache.get("engineering-upstream")
            elif page == "graph":
                ctx.update(graph(items))
            elif page == "docs":
                ctx["docs"] = (
                    EngineeringDocument.objects.filter(project=p)
                    .filter(Q(issue=None) | Q(issue__in=items))
                    .select_related("issue")
                )
            elif page == "github":
                operator = os.getenv("PLANE_GITHUB_OPERATOR")
                can_manage = admin and (
                    not operator or (operator == str(user.pk) and slug == os.getenv("PLANE_GITHUB_WORKSPACE"))
                )
                catalog = catalog_for(user, p) if can_manage else {}
                ctx.update(
                    can_manage=can_manage,
                    catalog=sorted(catalog, key=str.lower),
                    repo=shipping.match_repo(p, catalog, repository(p)),
                    links=EngineeringRemote.objects.filter(project=p, issue__in=items).select_related("issue")
                    if can_manage
                    else [],
                )
            elif page == "alerts":
                ctx["subscriptions"] = EngineeringSubscription.objects.filter(project=p, owner=user)
            elif page == "portal" and admin:
                ctx["portal"] = EngineeringPortal.objects.filter(project=p).first()
        return render(request, "hub.html", ctx)

    @transaction.atomic
    def post(self, request, slug):
        data = request.POST
        user = request.user
        action = data.get("action")
        admin = action not in ("panel", "remove_panel", "email", "stop", "verify")
        p = project_for(user, slug, data, admin=admin, lock=True)
        items = accessible(user, slug).filter(project=p)
        opts = dict(project_id=str(p.pk))
        if action == "template_item":
            item = shipping.create_from_template(user, p, data)
            return redirect(f"/{slug}/projects/{p.pk}/issues/{item.pk}/")
        elif action == "retry_rule":
            shipping.retry(p, items, data)
            opts["page"] = "runs"
        elif action in ("panel", "remove_panel"):
            opts["page"] = "dashboard"
            if action == "remove_panel":
                get_object_or_404(
                    EngineeringPanel,
                    owner=user,
                    project=p,
                    pk=serializers.IntegerField().run_validation(data.get("panel")),
                ).delete()
            else:
                widgets = serializers.ListField(
                    child=serializers.ChoiceField(choices=list(WIDGETS)), allow_empty=False, max_length=len(WIDGETS)
                ).run_validation(data.getlist("widgets"))
                panel, _ = EngineeringPanel.objects.update_or_create(
                    owner=user,
                    project=p,
                    name=text(data, "name", 64),
                    defaults={"widgets": list(dict.fromkeys(widgets))},
                )
                opts["panel"] = panel.pk
        elif action in ("document", "remove_document"):
            opts["page"] = "docs"
            if action == "remove_document":
                get_object_or_404(
                    EngineeringDocument, project=p, pk=serializers.IntegerField().run_validation(data.get("doc"))
                ).delete()
            else:
                item = get_object_or_404(items, pk=uid(data["item"])) if data.get("item") else None
                url = serializers.URLField(max_length=1000).run_validation(data.get("url"))
                parsed = urlsplit(url)
                if (
                    parsed.scheme != "https"
                    or parsed.netloc != os.getenv("PLANE_APPFLOWY_HOST", "appflowy.io")
                    or parsed.path.startswith("/api/")
                    or "\\" in url
                ):
                    raise ValidationError("Use a document link on the configured AppFlowy host.")
                EngineeringDocument.objects.create(project=p, issue=item, url=url, title=text(data, "title", 120))
        elif action in ("branch", "connect", "disconnect"):
            opts["page"] = "github"
            remote_action(user, p, get_object_or_404(items, pk=uid(data.get("item"))), data, action)
        elif action == "verify":
            opts["page"] = "alerts"
            addr = serializers.EmailField().run_validation(user.email)
            if not cache.add(f"plane-digest-limit-{user.pk}", 1, timeout=60):
                raise ValidationError("Please wait a minute before requesting a new code.")
            code = secrets.token_hex(10)
            try:
                send_mail(
                    addr,
                    "Plane digest confirmation",
                    "Enter this code in Plane within 15 minutes to subscribe to email digests. "
                    f"Ignore this email if you did not request it.\n\n{code}",
                )
            except Exception:
                raise ValidationError("Could not deliver the confirmation email.") from None
            cache.set(f"plane-digest-{user.pk}-{p.pk}", [addr, code], timeout=900)
            opts["sent"] = 1
        elif action in ("email", "slack", "stop"):
            opts["page"] = "alerts"
            if action == "stop":
                EngineeringSubscription.objects.filter(owner=user, project=p, channel=data.get("channel")).delete()
            else:
                secret = ""
                if action == "slack":
                    hook = text(data, "webhook", 500)
                    if not re.fullmatch(
                        r"https://hooks\.slack\.com/services/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+", hook
                    ):
                        raise ValidationError("Enter a Slack incoming webhook.")
                    secret = encrypt_data(hook)
                    if not secret:
                        raise ValidationError("Could not protect the webhook.")
                elif not user.is_email_verified or not user.email:
                    ck = f"plane-digest-{user.pk}-{p.pk}"
                    pair = cache.get(ck)
                    if (
                        not pair
                        or pair[0] != user.email
                        or not secrets.compare_digest(pair[1].encode(), data.get("code", "").encode())
                    ):
                        raise ValidationError("Request a code for this project and enter it within 15 minutes.")
                    cache.delete(ck)
                    secret = encrypt_data(user.email)
                    if not secret:
                        raise ValidationError("Could not save email confirmation.")
                freq = serializers.ChoiceField(
                    choices=["daily", "weekly"] if action == "email" else ["changes"]
                ).run_validation(data.get("frequency"))
                EngineeringSubscription.objects.update_or_create(
                    owner=user,
                    project=p,
                    channel=action,
                    defaults=dict(frequency=freq, secret=secret, last_sent=timezone.now(), failed=False),
                )
        elif action in ("publish", "revoke"):
            opts["page"] = "portal"
            if action == "revoke":
                EngineeringPortal.objects.filter(project=p).delete()
            else:
                emails = {
                    serializers.EmailField().run_validation(s.strip()).lower()
                    for s in serializers.CharField(allow_blank=True, max_length=1000)
                    .run_validation(data.get("viewers", ""))
                    .split(",")
                    if s.strip()
                }
                viewers = list(
                    get_user_model().objects.filter(
                        email__in=emails, is_active=True, is_bot=False, is_email_verified=True
                    )
                )
                if len(viewers) != len(emails):
                    raise ValidationError("Every viewer needs an active verified Plane account.")
                portal, _ = EngineeringPortal.objects.update_or_create(
                    project=p,
                    defaults=dict(
                        title=text(data, "title", 100),
                        summary=text(data, "summary", 4000),
                        progress=serializers.IntegerField(min_value=0, max_value=100).run_validation(
                            data.get("progress")
                        ),
                    ),
                )
                portal.viewers.set(viewers)
        else:
            raise ValidationError("Choose an action.")
        return redirect(reverse("engineering-hub", args=[slug]) + "?" + urlencode(opts))


class Portal(BoardSession):
    def get(self, request, pk):
        if not request.user.is_authenticated or not request.user.is_active:
            raise PermissionDenied()
        portal = get_object_or_404(
            EngineeringPortal.objects.filter(
                project__deleted_at=None, project__archived_at=None, project__workspace__deleted_at=None
            ),
            pk=pk,
        )
        if (
            not (request.user.is_email_verified and portal.viewers.filter(pk=request.user.pk).exists())
            and not managed_projects(request.user, portal.project.workspace.slug).filter(pk=portal.project_id).exists()
        ):
            raise PermissionDenied()
        response = render(request, "client_progress.html", {"portal": portal})
        response["Cache-Control"] = "private, no-store"
        response["X-Robots-Tag"] = "noindex"
        return response
