# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.
# /// script
# requires-python = ">=3.12"
# dependencies = ["mcp==1.26.0", "httpx==0.28.1"]
# ///

import asyncio
import sys
import os
from pathlib import Path
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def run():
    if (
        not os.environ["PLANE_BASE_URL"].startswith("http://localhost:")
        or os.environ["PLANE_WORKSPACE"] != "test-workspace"
    ):
        raise RuntimeError("This smoke test only runs against the local pytest workspace.")
    settings = StdioServerParameters(
        command=sys.executable,
        args=[str(Path(__file__).with_name("server.py"))],
        env={k: v for k, v in os.environ.items() if k.startswith("PLANE_")},
    )
    async with stdio_client(settings) as streams, ClientSession(*streams) as client:
        await client.initialize()
        assert len((await client.list_tools()).tools) == 21

        async def use(tool_name, **kwargs):
            r = await client.call_tool(tool_name, kwargs)
            assert not r.isError, r.content
            return r.structuredContent

        row = (await use("engineering_dashboard"))["results"][0]
        pk = row["id"]
        for section in ("time", "sprints", "releases"):
            assert "rows" in await use("delivery_view", section=section, project_id=row["project_id"])
        await use("set_engineering_fields", item_id=pk, fields={"Region": "West"})
        await use("set_recurrence", item_id=pk, cadence="quarterly")
        await use("track_pull_request", item_id=pk, url="https://github.com/example/demo/pull/42")
        assert (await use("plan_item", item_id=pk, is_epic=True))["is_epic"]
        rule = await use("create_automation", project_id=row["project_id"], trigger="overdue", action="high")
        assert not rule["enabled"]
        assert (await use("set_automation_enabled", rule_id=rule["id"], enabled=True))["enabled"]
        assert (await use("automation_rules"))["rules"][0]["id"] == rule["id"]
        milestone = await use(
            "save_milestone",
            project_id=row["project_id"],
            name="Pilot",
            start_date="2027-01-01",
            target_date="2027-03-01",
        )
        await use("assign_milestone", item_id=pk, milestone_id=milestone["id"])
        assert (await use("roadmap", start="2027-02-01"))["rows"][0]["members"][0]["id"] == pk
        claim = await use("claim_work", item_id=pk, agent="Smoke")
        assert (await use("agent_sessions"))["results"][0]["id"] == claim["id"]
        assert (await use("update_session", item_id=pk, session_id=claim["id"], status="finished"))["ended_at"]
        item = await use("engineering_item", item_id=pk)
        assert (
            item["fields"]["Region"] == "West"
            and item["cadence"] == "quarterly"
            and item["pull_request"].endswith("/42")
        )


asyncio.run(run())
