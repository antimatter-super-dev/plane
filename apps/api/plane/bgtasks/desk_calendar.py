# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import os
import secrets
from datetime import timedelta
from urllib.parse import quote, urlencode
import requests
from django.core.cache import cache
from django.shortcuts import redirect
from django.urls import reverse
from rest_framework.exceptions import ValidationError
from plane.db.models.issue import EngineeringCalendar
from plane.db.engineering import key
from plane.license.utils.encryption import encrypt_data, decrypt_data

SCOPE = "https://www.googleapis.com/auth/calendar.app.created"
ROOT = "https://www.googleapis.com/calendar/v3/calendars"


def client():
    return dict(
        client_id=os.getenv("PLANE_CALENDAR_CLIENT_ID"), client_secret=os.getenv("PLANE_CALENDAR_CLIENT_SECRET")
    )


def callback(slug):
    return os.environ.get("WEB_URL", "").rstrip("/") + reverse("desk", args=[slug]) + "?page=calendar"


def connect(user, p, slug):
    if not all(client().values()):
        raise ValidationError("Configure the calendar OAuth client first.")
    state = secrets.token_urlsafe(32)
    cache.set("plane-calendar:" + state, (str(user.pk), str(p.pk), slug), 600)
    return redirect(
        "https://accounts.google.com/o/oauth2/v2/auth?"
        + urlencode(
            dict(
                client_id=client()["client_id"],
                response_type="code",
                scope=SCOPE,
                state=state,
                access_type="offline",
                prompt="consent",
                redirect_uri=callback(slug),
            )
        )
    )


def accept(user, projects, slug, params):
    token = "plane-calendar:" + params.get("state", "")[:80]
    saved = cache.get(token)
    if not saved or saved[0] != str(user.pk) or saved[2] != slug or not cache.delete(token):
        raise ValidationError("Expired authorization. Reconnect Google Calendar.")
    p = projects.get(pk=saved[1])
    try:
        reply = exchange(code=params["code"], redirect_uri=callback(slug), grant_type="authorization_code")
        credential = encrypt_data(reply["refresh_token"])
        if not credential or SCOPE not in reply["scope"].split():
            raise ValueError
    except (requests.RequestException, ValueError, KeyError):
        raise ValidationError("Google did not authorize calendar access.")
    EngineeringCalendar.objects.update_or_create(
        project=p, owner=user, defaults={"credential": credential, "status": "Waiting for the next refresh"}
    )
    return p


def exchange(**data):
    r = requests.post("https://oauth2.googleapis.com/token", data={**client(), **data}, timeout=10)
    r.raise_for_status()
    return r.json()


def sync(row):
    from plane.api.views.engineering import visible_projects

    p = row.project
    if not row.owner.is_active or not visible_projects(row.owner, p.workspace.slug).filter(pk=p.pk).exists():
        row.delete()
        return
    token = exchange(grant_type="refresh_token", refresh_token=decrypt_data(row.credential))["access_token"]

    def send(method, path, body=None):
        response = requests.request(
            method,
            ROOT + path,
            json=body,
            headers={"Authorization": "Bearer " + token},
            timeout=10,
            allow_redirects=False,
        )
        if method == "DELETE" and response.status_code in (404, 410):
            return
        if method == "POST" and path and response.status_code == 409:
            return send("PUT", path + "/" + body["id"], body)
        response.raise_for_status()
        return response.json() if response.content else {}

    if not row.calendar:
        row.calendar = send("POST", "", {"summary": "Plane · " + p.name, "timeZone": p.timezone})["id"]
        row.save(update_fields=["calendar"])
    path = "/" + quote(row.calendar, safe="") + "/events"
    from plane.db.models import Issue

    desired = {}
    for i in (
        Issue.issue_objects.filter(project=p, target_date__isnull=False)
        .exclude(state__group__in=["completed", "cancelled"])
        .select_related("project")
    ):
        end = i.target_date
        desired[i.pk.hex] = dict(
            summary=f"{key(i)} · {i.name}",
            start={"date": str(min(i.start_date or end, end))},
            end={"date": str(end + timedelta(days=1))},
        )
    changes = 0
    for ident in sorted(set(desired) | set(row.events)):
        if desired.get(ident) == row.events.get(ident):
            continue
        if not EngineeringCalendar.objects.filter(pk=row.pk).exists():
            return
        if ident not in desired:
            send("DELETE", path + "/" + ident)
            del row.events[ident]
        else:
            if ident in row.events:
                send("PUT", path + "/" + ident, desired[ident])
            else:
                send("POST", path, dict(id=ident, **desired[ident]))
            row.events[ident] = desired[ident]
        row.save(update_fields=["events"])
        changes += 1
        if changes >= 40:
            break
    row.status = "Synchronized" if desired == row.events else "More events queued"
    row.save(update_fields=["status", "updated"])


def refresh_calendars():
    if not all(client().values()):
        return
    for row in EngineeringCalendar.objects.select_related("owner", "project__workspace"):
        lock = f"plane-calendar-run:{row.pk}"
        if not cache.add(lock, True, 540):
            continue
        try:
            sync(row)
        except Exception:
            EngineeringCalendar.objects.filter(pk=row.pk).update(status="Sync failed. Check authorization and retry.")
        finally:
            cache.delete(lock)
