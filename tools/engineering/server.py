# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.
# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp==1.26.0", "httpx==0.28.1"]
# ///

import os
from typing import Any, Literal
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
    scope: Literal["open", "all", "recurring", "review"] = "open", q: str = "", page: int = 1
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


if __name__ == "__main__":
    mcp.run()
