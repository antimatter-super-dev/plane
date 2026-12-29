# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from datetime import timedelta
from zoneinfo import ZoneInfo
import os
import logging

import requests
from django.core.mail import EmailMessage, get_connection
from django.db import transaction
from django.utils import timezone
from plane.db.engineering import annotated, key, managed_projects
from plane.db.models import Issue, ProjectMember, WorkspaceMember
from plane.db.models.issue import EngineeringSubscription, EngineeringRelease
from plane.license.utils.encryption import decrypt_data
from plane.license.utils.instance_value import get_email_configuration


def digest(sub, now):
    p = sub.project
    since = sub.last_sent
    items = annotated(Issue.issue_objects.filter(project=p)).select_related("project", "state")
    active = items.exclude(state__group__in=["completed", "cancelled"])
    done = items.filter(completed_at__gt=since, completed_at__lte=now).count()
    updates = items.filter(updated_at__gt=since, updated_at__lte=now).count()
    releases = EngineeringRelease.objects.filter(project=p, published_at__gt=since, published_at__lte=now).count()
    if sub.channel == "slack" and not (updates or releases):
        return ""
    today = now.astimezone(ZoneInfo(sub.owner.user_timezone)).date()
    due = active.filter(target_date__lte=today + timedelta(days=3)).order_by("target_date")
    lines = [
        f"{p.identifier} · {updates} updates · {done} completed · {releases} releases",
        f"{active.count()} open · {active.filter(blocked=True).count()} blocked · {due.count()} due by day 3",
    ]
    if sub.channel == "email":
        for title, qs in [
            ("Deadlines", due),
            ("Blockers", active.filter(blocked=True)),
            ("Recently updated", items.filter(updated_at__gt=since).order_by("-updated_at")),
        ]:
            lines.append("\n" + title)
            lines.extend(f"{key(i)} · {i.name} · {i.target_date or i.state}" for i in qs[:10])
    lines.append(
        os.environ.get("WEB_URL", "").rstrip("/")
        + f"/api/workspaces/{p.workspace.slug}/engineering/insights/?project={p.pk}"
    )
    return "\n".join(lines)


@transaction.atomic
def deliver(pk, now):
    sub = (
        EngineeringSubscription.objects.select_for_update(skip_locked=True, of=("self",))
        .select_related("owner", "project__workspace")
        .filter(pk=pk)
        .first()
    )
    if not sub:
        return
    p = sub.project
    user = sub.owner
    if (
        p.deleted_at
        or p.archived_at
        or p.workspace.deleted_at
        or not user.is_active
        or not WorkspaceMember.objects.filter(workspace=p.workspace, member=user, is_active=True, role__gte=15).exists()
        or not ProjectMember.objects.filter(project=p, member=user, is_active=True, role__gte=15).exists()
    ):
        sub.delete()
        return
    if not sub.last_sent:
        sub.last_sent = now
        sub.save()
        return
    if sub.channel == "email":
        if not user.email or (not user.is_email_verified and decrypt_data(sub.secret) != user.email):
            sub.delete()
            return
        zone = ZoneInfo(user.user_timezone)
        local = now.astimezone(zone)
        if (
            local.hour < 8
            or local.date() <= sub.last_sent.astimezone(zone).date()
            or (sub.frequency == "weekly" and local.weekday() != 0)
        ):
            return
        send_mail(user.email, f"Plane · {p.identifier} {sub.frequency} digest", digest(sub, now))
    elif sub.channel == "slack":
        if not managed_projects(user, p.workspace.slug).filter(pk=p.pk).exists():
            sub.delete()
            return
        body = digest(sub, now)
        if body:
            response = requests.post(
                decrypt_data(sub.secret),
                json={"text": body, "unfurl_links": False, "unfurl_media": False},
                timeout=8,
                allow_redirects=False,
            )
            if response.status_code != 200 or response.text.strip() != "ok":
                raise RuntimeError("Slack rejected message")
    sub.last_sent = now
    sub.failed = False
    sub.save(update_fields=["last_sent", "failed"])


def notify():
    for pk in EngineeringSubscription.objects.values_list("pk", flat=True):
        try:
            deliver(pk, timezone.now())
        except Exception:
            # Provider exceptions can contain webhook secrets.
            EngineeringSubscription.objects.filter(pk=pk).update(failed=True)
            logging.getLogger("plane.worker").warning("Delivery failed for subscription %s", pk)


def send_mail(address, subject, body):
    h, u, pw, port, tls, ssl, sender = get_email_configuration()
    if not h:
        raise ValueError("No mail transport")
    with get_connection(
        host=h, port=int(port), username=u, password=pw, use_tls=tls == "1", use_ssl=ssl == "1", timeout=12
    ) as conn:
        if EmailMessage(subject, body, sender, [address], connection=conn).send() != 1:
            raise RuntimeError("Email rejected")
