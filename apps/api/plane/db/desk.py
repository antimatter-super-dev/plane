# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import csv
import io
from collections import defaultdict
from datetime import timedelta
from graphlib import TopologicalSorter, CycleError
from zoneinfo import ZoneInfo
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from plane.db.engineering import annotated, key
from plane.db.models import Issue
from plane.db.models.issue import EngineeringPolicy, IssueRelation


def shift(items, selected, start):
    """Preserve durations and push downstream tasks only when their dates conflict."""
    by_id = {i.pk: i for i in items}
    if selected not in by_id:
        raise ValidationError("Choose an open item.")
    incoming = defaultdict(set)
    children = defaultdict(set)
    for child, parent in (
        IssueRelation.objects.filter(issue_id__in=by_id, relation_type="blocked_by", related_issue__deleted_at=None)
        .exclude(related_issue__state__group="completed")
        .values_list("issue_id", "related_issue_id")
    ):
        incoming[child].add(parent)
        children[parent].add(child)
    affected = {selected}
    queue = [selected]
    while queue:
        node = queue.pop()
        for child in children[node] - affected:
            affected.add(child)
            queue.append(child)
    try:
        order = list(TopologicalSorter({i: incoming[i] & affected for i in affected}).static_order())
    except CycleError:
        raise ValidationError("Resolve the dependency cycle before moving this work.")
    result = {}
    for pk in order:
        i = by_id[pk]
        a = i.start_date or i.target_date
        span = max(0, (i.target_date - a).days) if i.target_date else 0
        new = start if pk == selected else a
        for dep in incoming[pk]:
            if dep not in by_id or (dep not in result and not by_id[dep].target_date):
                raise ValidationError("A dependency is outside the schedule or has no end date.")
            end = result[dep][1] if dep in result else by_id[dep].target_date
            if pk == selected and end >= start:
                raise ValidationError("Start after the last dependency finishes.")
            if not new or new <= end:
                new = end + timedelta(days=1)
        result[pk] = (new, new + timedelta(days=span))
    return [(by_id[k], a, b) for k, (a, b) in result.items() if (by_id[k].start_date, by_id[k].target_date) != (a, b)]


def report_rows(p):
    items = annotated(Issue.issue_objects.filter(project=p)).select_related("project", "state").order_by("sequence_id")
    return [
        [
            key(i),
            i.name,
            i.state.name if i.state else "",
            i.priority,
            str(i.target_date or ""),
            "Yes" if i.blocked else "No",
        ]
        for i in items
    ]


def generate_reports():
    for policy in (
        EngineeringPolicy.objects.exclude(schedule="")
        .filter(project__archived_at=None, project__deleted_at=None, project__workspace__deleted_at=None)
        .select_related("project")
    ):
        today = timezone.localdate(timezone=ZoneInfo(policy.project.timezone))
        interval = 7 if policy.schedule == "weekly" else 1
        if policy.generated and (today - policy.generated).days < interval:
            continue
        EngineeringPolicy.objects.filter(pk=policy.pk, schedule=policy.schedule, generated=policy.generated).update(
            snapshot=report_rows(policy.project), generated=today
        )


def export_csv(rows):
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(["Key", "Title", "State", "Priority", "Due", "Blocked"])
    for row in rows:
        writer.writerow(
            [
                "'" + v if v.lstrip().startswith(("=", "+", "-", "@")) or v.startswith(("\r", "\n", "\t")) else v
                for v in row
            ]
        )
    return stream.getvalue().encode("utf-8-sig")


def export_pdf(rows, heading):
    # Fixed-width printable summary. CSV preserves full Unicode and unabridged titles.
    lines = ["%-15.15s %-14.14s %-10.10s %-10.10s %-7.7s %.46s" % (r[0], r[2], r[3], r[4], r[5], r[1]) for r in rows]
    pages = [lines[n : n + 42] for n in range(0, len(lines), 42)] or [[]]
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Count %d /Kids [%s] >>"
        % (len(pages), " ".join(f"{4 + 2 * n} 0 R" for n in range(len(pages)))),
        "<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>",
    ]
    for n, page in enumerate(pages):
        text = [
            f"{heading}    {len(rows)} items    Page {n + 1} of {len(pages)}",
            "Key             State          Priority   Due        Blocked Title",
            "-" * 105,
            *page,
        ]
        commands = (
            "BT /F1 8 Tf 32 755 Td 15 TL "
            + " ".join(
                "<"
                + ("".join(c if c.isprintable() else " " for c in line)).encode("cp1252", "replace").hex()
                + "> Tj T*"
                for line in text
            )
            + " ET"
        )
        objects.extend(
            [
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * n} 0 R >>",
                f"<< /Length {len(commands)} >>\nstream\n{commands}\nendstream",
            ]
        )
    out = "%PDF-1.4\n"
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n{obj}\nendobj\n"
    pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n" + "".join(f"{n:010d} 00000 n \n" for n in offsets)
    return (out + f"trailer\n<< /Root 1 0 R /Size {len(objects) + 1} >>\nstartxref\n{pos}\n%%EOF\n").encode("ascii")
