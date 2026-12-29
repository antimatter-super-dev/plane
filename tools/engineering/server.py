# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.
# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp==1.26.0", "httpx==0.28.1"]
# ///

import os
from typing import Any, Literal
from datetime import date
from urllib.parse import quote
from uuid import UUID

import httpx
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("Plane Engineering")


def call(method, path="", **kwargs):
    host = os.environ["PLANE_BASE_URL"].rstrip("/")
    workspace = quote(os.environ["PLANE_WORKSPACE"], safe="")
    headers = {"X-API-Key": os.environ["PLANE_API_KEY"]}
    if os.getenv("CF_ACCESS_CLIENT_ID"):
        headers["CF-Access-Client-Id"] = os.environ["CF_ACCESS_CLIENT_ID"]
        headers["CF-Access-Client-Secret"] = os.environ["CF_ACCESS_CLIENT_SECRET"]
    response = httpx.request(
        method, f"{host}/api/v1/workspaces/{workspace}/engineering/{path}", headers=headers, timeout=20, **kwargs
    )
    response.raise_for_status()
    return response.json()


@mcp.tool()
def engineering_dashboard(
    scope: Literal["open", "all", "recurring", "review", "epics", "blocked"] = "open", q: str = "", page: int = 1
) -> dict[str, Any]:
    """List work across accessible projects. Search by project code or title. Counts cover the workspace."""
    return call("GET", params={"scope": scope, "q": q, "page": page})


@mcp.tool()
def engineering_item(item_id: UUID) -> dict[str, Any]:
    """Read a work item's custom fields, recurrence, successor, and pull request status."""
    return call("GET", f"{item_id}/")


@mcp.tool()
def set_engineering_fields(item_id: UUID, fields: dict[str, str | dict[str, Any]]) -> dict[str, Any]:
    """Replace fields with strings or {type, value} for number, date, boolean or url. Read first."""
    return call("PATCH", f"{item_id}/", json={"fields": fields})


@mcp.tool()
def set_recurrence(
    item_id: UUID, cadence: Literal["", "daily", "weekly", "monthly", "quarterly", "yearly"]
) -> dict[str, Any]:
    """Schedule the next item after completion. Empty cadence disables recurrence."""
    return call("PATCH", f"{item_id}/", json={"cadence": cadence})


@mcp.tool()
def track_pull_request(item_id: UUID, url: str, complete_on_merge: bool = False) -> dict[str, Any]:
    """Track one GitHub PR. Empty URL stops polling. Leave completion off for production checks."""
    return call("PATCH", f"{item_id}/", json={"pull_request": url, "complete_on_merge": complete_on_merge})


@mcp.tool()
def plan_item(
    item_id: UUID, is_epic: bool | None = None, epic: str | None = None, blocked_by: list[str] | None = None
) -> dict[str, Any]:
    """Use project keys for epic and blockers. Empty string detaches an epic. Blockers replace the same-project list."""
    values = {"is_epic": is_epic, "epic": epic, "blocked_by": blocked_by}
    return call("PATCH", f"{item_id}/", json={k: v for k, v in values.items() if v is not None})


@mcp.tool()
def automation_rules() -> dict[str, Any]:
    """Show administered project rules, next matches and recent changes."""
    return call("GET", "rules/")


@mcp.tool()
def create_automation(
    project_id: UUID,
    trigger: Literal["blocked", "cleared", "overdue", "epic_ready", "merged"],
    action: Literal["high", "urgent", "start", "complete"],
) -> dict[str, Any]:
    """Create a paused rule or return the existing rule. Check the preview before enabling."""
    return call("POST", "rules/", json={"project_id": str(project_id), "trigger": trigger, "action": action})


@mcp.tool()
def set_automation_enabled(rule_id: int, enabled: bool) -> dict[str, Any]:
    """Enable or pause one project rule. Each rule runs at most once per work item."""
    return call("POST", "rules/", json={"rule_id": rule_id, "enabled": enabled})


@mcp.tool()
def roadmap(
    start: date | None = None, end: date | None = None, project_id: UUID | None = None, archived: bool = False
) -> dict[str, Any]:
    """Read cross-project milestones and dated work. Default range is 90 days from the first of this month."""
    params = {"start": start, "end": end, "project_id": project_id, "archived": int(archived)}
    return call("GET", "roadmap/", params={k: str(v) for k, v in params.items() if v is not None})


@mcp.tool()
def save_milestone(
    project_id: UUID,
    name: str,
    start_date: date,
    target_date: date,
    milestone_id: UUID | None = None,
    archived: bool = False,
) -> dict[str, Any]:
    """Create a milestone, or replace its details by ID. Project admins only."""
    data = {
        "project_id": str(project_id),
        "name": name,
        "start_date": str(start_date),
        "target_date": str(target_date),
        "archived": archived,
    }
    if milestone_id:
        data["milestone_id"] = str(milestone_id)
    return call("POST", "milestones/", json=data)


@mcp.tool()
def assign_milestone(item_id: UUID, milestone_id: UUID | None) -> dict[str, Any]:
    """Assign one same-project milestone, or pass null to detach."""
    return call(
        "POST", "assign/", json={"item_id": str(item_id), "milestone_id": str(milestone_id) if milestone_id else None}
    )


@mcp.tool()
def agent_sessions(
    scope: Literal["active", "history", "needs_input", "working", "review"] = "active",
    item_id: UUID | None = None,
    page: int = 1,
) -> dict[str, Any]:
    """List session claims, review requests, decisions needed or history for accessible work."""
    params = {"scope": scope, "page": page}
    if item_id:
        params["item_id"] = str(item_id)
    return call("GET", "agents/", params=params)


@mcp.tool()
def claim_work(item_id: UUID, agent: str, branch: str = "", reference: str = "") -> dict[str, Any]:
    """Claim open unblocked work and move it to started. Keep the returned session ID for updates."""
    return call(
        "POST", "agents/", json={"item_id": str(item_id), "agent": agent, "branch": branch, "reference": reference}
    )


@mcp.tool()
def update_session(
    item_id: UUID,
    session_id: UUID,
    status: Literal["working", "review", "needs_input", "finished", "released"],
    summary: str | None = None,
    verification: str | None = None,
    branch: str | None = None,
    reference: str | None = None,
) -> dict[str, Any]:
    """Update your claim. Finished or released frees the item without completing it. Admins may release claims."""
    data = {
        "item_id": str(item_id),
        "session_id": str(session_id),
        "status": status,
        "summary": summary,
        "verification": verification,
        "branch": branch,
        "reference": reference,
    }
    return call("POST", "agents/", json={k: v for k, v in data.items() if v is not None})


@mcp.tool()
def portfolio(project_id: UUID | None = None) -> dict[str, Any]:
    """Release progress, deadlines, risks and 28-day throughput projections for visible work."""
    return call("GET", "portfolio/", params={"project_id": str(project_id)} if project_id else {})


@mcp.tool()
def agent_runs(job_id: UUID | None = None, page: int = 1) -> dict[str, Any]:
    """Read assistant answers, run activity, source links and review requests."""
    return call("GET", "runs/", params={"job_id": str(job_id)} if job_id else {"page": page})


@mcp.tool()
def ask_project(project_id: UUID, question: str) -> dict[str, Any]:
    """Queue a read-only local project briefing. Read the answer with agent_runs."""
    return call("POST", "runs/", json={"action": "ask", "project_id": str(project_id), "prompt": question})


@mcp.tool()
def manage_run(
    action: Literal["approve", "accept", "handoff", "cancel"],
    kind: Literal["qa", "plan"] = "plan",
    item_id: UUID | None = None,
    job_id: UUID | None = None,
    instructions: str = "",
) -> dict[str, Any]:
    """With explicit approval start a planning or QA draft on item_id. Review or cancel using job_id."""
    data = {"action": action, "kind": kind, "prompt": instructions}
    if item_id:
        data["item_id"] = str(item_id)
    if job_id:
        data["job_id"] = str(job_id)
    return call("POST", "runs/", json=data)


if __name__ == "__main__":
    mcp.run()
