# Engineering dashboard for Plane Community v1.5.3

This branch extends the Django API and Celery worker. The web build adds an Engineering link in the workspace sidebar.
Test on a separate instance with a database backup before upgrading. Build the API, migrator,
worker and beat from the same revision, run migrations, then start those services. Migration
`db.0126_engineering_item` adds one table. Migration `db.0127_engineering_discovery` records manual opt-outs. Reversing both deletes the extension's data.
Regular work items, links and state changes made by the worker remain in Plane.

Sign in to Plane and visit `/api/workspaces/<slug>/engineering/` directly. Active members and
admins of both the workspace and project can read and edit. Expand a row to edit settings.
The sidebar link opens the same server-rendered page. Search by project identifier or title.
Summary counts cover all accessible projects regardless of the current filter.

## Work item settings

- Store up to 32 named fields per item. Saving replaces the whole field map.
- Set a daily, weekly, monthly, quarterly or yearly cadence. Every ten minutes the worker
  checks for completed recurring items. It creates a single successor in a backlog or
  unstarted state and transfers the cadence. It copies the title, description, priority,
  labels and custom fields. Assignments, modules, links and comments stay on the original.
  Dates advance from the target date, skipping missed intervals in the project timezone.
  Without a target date, the first run uses the current local date as the anchor.
- Paste a GitHub PR URL. Every ten minutes the worker checks GitHub and adds a Plane link
  after a successful lookup. An open PR moves backlog and unstarted items to a started
  state. Enable completion before merge detection to move the item to a completed state
  on merge. Cancelled items stay cancelled. Unlinking stops polling and keeps link history.
  Only one PR is tracked at a time. Polling remains available with signed delivery enabled.
- Set `PLANE_GITHUB_REPO_<KEY>` and `PLANE_GITHUB_DISCOVER_<KEY>=1` on the worker to
  scan open PR titles and same-repository branch names for a project key like DEMO-42.
  Discovery skips conflicting matches, fork branches, completed or cancelled items and
  existing links in the engineering settings. Unlinking opts that item out. Discovery
  never enables automatic completion. It skips repositories with over 500 open PRs.
- Public PRs use anonymous GitHub requests by default. For private repositories, set
  `PLANE_GITHUB_REPO_<KEY>` to `owner/repo` and `PLANE_GITHUB_TOKEN_<KEY>` to a read-only
  pull request token in the worker environment. KEY is the uppercase project UUID with
  hyphens replaced by underscores. Use one repository per project. Every eligible project
  member can see linked PR status. Failed requests are retried on the next scheduled run.
  Check worker logs for rate limits. Direct worker writes do not emit Plane activity events.

## Epics, dependencies and rules

Expand a work item and check Epic to make it a container. On a member, enter its epic key.
The separate membership field preserves Plane subtask parents. Each member belongs to at most
one same-project epic. Remove members before demoting an epic. Progress counts visible completed members.
Use the Epics and Blocked filters or API scopes `epics` and `blocked`.

PATCH the existing item endpoint with `{"is_epic":true}` or
`{"epic":"DEMO-1","blocked_by":["DEMO-4","DEMO-7"]}`. Omit properties to keep them.
An empty epic string removes membership. An empty blocker list removes visible same-project
dependencies. Engineering checks for cycles on writes and preserves unrelated native relations.
Other Plane clients can also write native relations. A cancelled blocker stays unresolved.

Project admins can preview and enable rules in Automations. GET `rules/` under the Engineering API
returns rule IDs, the next ten matches and the last five changes. POST a project UUID, trigger
and action to create a paused rule or return its existing configuration. POST
`{"rule_id":1,"enabled":true}` to enable it, or false to pause it.

- Conditions are `blocked`, `cleared` (has dependencies, all completed), `overdue` (project local date),
  `epic_ready` (nonempty and all members completed) and `merged`.
- Actions are `high`, `urgent`, `start` and `complete`. Priorities only rise. Blocked work cannot
  advance via rules. Only epic_ready can complete items. PR completion stays opt-in per item.
- Every ten minutes the worker checks up to 200 eligible open items per rule, including existing matches.
  Rules run in creation order and recheck the enabling admin's access. A rule acts once per item,
  even after pause and resume. Action history survives disabling the rule.
- Migration db.0128_engineering_workflows adds membership, rules and run history. For an application
  rollback to db.0127 code, retain the schema to keep the history. Reversing 0128 removes those data.
  Native work item changes and dependency links persist.

## Milestones and roadmap

Open Roadmap in Engineering. Project admins can create, reschedule, archive and restore milestones.
Use Work items to attach one milestone from the same project or clear the assignment. Archiving keeps
membership. The roadmap groups visible milestones and unassigned work with target dates by project.
It opens on a 90-day window starting on the first of this month. Choose any inclusive interval up to
732 days. The pink marker denotes today. Counts reflect accessible items. A nonempty milestone is
complete when every member is complete. Cancelled members do not count as completed.

Within the Engineering API, GET `roadmap/` accepts start, end, project_id and archived. POST
`milestones/` with project_id, name, start_date and target_date, plus milestone_id for edits and
archived for archiving. POST `assign/` with item_id and milestone_id (null to detach).
MCP equivalents are `roadmap`, `save_milestone` and `assign_milestone`.

## Agent sessions

Claim work from a work item or through `claim_work`. Plane records a named session and moves eligible
backlog or unstarted work to a started state when available. A row lock and a database constraint
prevent duplicate active claims. Existing human assignees are preserved. No process is launched.
Only the owning Plane account can update a session. Agent names are descriptive labels. Agents sharing
one API key act as the same user. Project admins can release abandoned claims. Sessions older than
24 hours without an update are flagged and remain reserved until explicitly finished or released.

GET `agents/` accepts scope (active, working, review, needs_input or history), item_id and page.
POST item_id and agent to claim, then item_id and session_id to update. Optional fields are branch,
reference, summary, verification and status. Include the decision needed in summary for needs_input.
Finished and released sessions move to history without changing the work item to Done. Use
`agent_sessions` and `update_session` over MCP. Keep credentials out of notes and session references.

Migration db.0129_engineering_planning adds a nullable milestone reference, milestones and sessions.
Retain it when reverting the application to 0128 code to preserve planning and session records.

## API and MCP

Use the existing X-API-Key header with `/api/v1/workspaces/<slug>/engineering/`.
GET lists 50 items per page with optional `q`, `page` and `scope` (open, all, recurring, review).
Append `<item-uuid>/` to GET one item or PATCH a subset of its settings.

```json
{
  "fields": { "Environment": "Staging", "Estimate": { "type": "number", "value": 3.5 } },
  "cadence": "monthly",
  "pull_request": "https://github.com/example/demo/pull/42",
  "complete_on_merge": false
}
```

Strings are text fields. Typed values use a type and value pair. Supported types are
number, boolean, date (YYYY-MM-DD) and url (HTTP or HTTPS).

## Build the images

From the repository root, use the pinned pnpm version and run the following commands.
The Dockerfiles overlay the fork changes on their matching v1.5.3 runtime images.
Review the API copy list when adding backend files or updating upstream.

```sh
pnpm --filter web... install --frozen-lockfile
VITE_ADMIN_BASE_PATH=/god-mode VITE_SPACE_BASE_PATH=/spaces VITE_LIVE_BASE_PATH=/live pnpm turbo run build --filter=web
docker buildx build --platform=linux/amd64 --load -f tools/engineering/Dockerfile.api -t plane-api:stage apps/api
docker buildx build --platform=linux/amd64 --load -f tools/engineering/Dockerfile.web -t plane-web:stage apps/web/build/client
```

## MCP setup

For an additional stdio MCP server run `uv run --script tools/engineering/server.py` from
the repository root. Provide PLANE_BASE_URL (origin), PLANE_WORKSPACE (slug) and PLANE_API_KEY
in its environment. For Cloudflare Access, also provide CF_ACCESS_CLIENT_ID and
CF_ACCESS_CLIENT_SECRET. Keep all credentials outside version control.

The other tools are `engineering_dashboard`, `engineering_item`, `set_engineering_fields`,
`set_recurrence`, `track_pull_request`, `plan_item`, `automation_rules`, `create_automation` and `set_automation_enabled`. An empty cadence or PR URL disables tracking.

## Local verification

From apps/api with the repository's pinned uv, test database and Redis configured, run
`RUN_ENGINEERING_MCP=1 uv run pytest plane/tests/unit/test_engineering.py`.
The opt-in test starts the MCP server over stdio against Django's temporary live server.
GitHub responses are mocked. The test suite requires no GitHub credentials.

## Portfolio

Apply migration 0130. The Portfolio tab groups work by project and active milestone, with a
separate group for everything else. Forecasts divide remaining items in target-date order by
project throughput over 28 days. They are estimates and assume roughly equal item sizes.
Completed epics and their members are counted only at the member level.

Use the portfolio MCP tool to query this view across accessible projects.

## Signed GitHub deliveries

Set PLANE_HOOKS on the API to a JSON map of private owner/repository names to project UUIDs.
Send pull_request events as JSON to /api/engineering/github/ with a separate secret per repository
from plane.api.views.github_events.hook_secret(repo). Configure the secrets through a private
channel. Reprovision subscribers if the Django secret changes. The endpoint accepts signed pings
and ignores fork PRs. Delivery IDs, payload digests and per-PR event times suppress replay.
Only one unambiguous work item key is eligible for first discovery. An existing manual link
wins. Merged events respect the existing completion switch, which defaults to off.

## Delivery tools

Migration 0131 adds sprint plans, rule filters, personal time and release records. These
features use the existing project and workspace membership checks. Project admins can create
native Plane cycles, which enables Cycles in the selected project. Assign open items and set
sprint estimates in points. Zero means unestimated. Capacity is advisory. Carryover moves one
unfinished item to a later cycle and retains its estimate. Burndown uses membership dates,
carryover dates, current estimates and completion timestamps. It cannot reconstruct previous
estimate edits or reopenings. Velocity averages points delivered during the last three ended cycles.

Open Workflows to preview a trigger, optional priority and state filters, an action and an
optional Plane inbox notification. Pause before editing. Execution history and the once-per-item
guard survive edits. Enabling selects the admin who will receive future notifications.

Time is private to the current account. Log a start and elapsed minutes, using project local time
unless an offset is supplied. A working agent can call record_time with action pulse or update
its session during activity. Only gaps of 1–90 seconds count. Longer gaps, idle states and overlaps
are skipped. No background timer infers runtime from the age of a claim.

Draft a version from an active milestone. Notes list completed items and freeze on internal
publication. Moved or inaccessible items are omitted. Attach HTTPS deployment links with environment
and outcome. This records deployment history without triggering external deployments.

Use delivery_view to read sprints, time or releases. Write through manage_sprint, record_time,
manage_release and edit_workflow. The browser pages are under the Engineering navigation.

## My Day and insights

Migration 0132 adds private saved views, build results and work item events. Open
`/api/workspaces/<slug>/engineering/insights/` in an authenticated session. Filter by
project, assignment or priority before saving a named view. Filters recheck membership
on each visit. Search includes item keys, titles, descriptions, comments, milestones
and release versions. My Day uses the account timezone and includes open pull requests,
agent reviews, input requests, blocked work, approaching deadlines and work in progress.

Reports group the last 28 days into four weeks. Cycle time requires a recorded transition
into a started state. Workload counts scheduled open tasks per assignee, including
overdue work today. Capacity is a per-view planning assumption. Both exclude epics.
The audit log combines the latest 300 visible native work item activities, rule runs,
template actions, item settings changes and agent transitions. It is an operational
history, not a compliance archive. Project admins can apply a launch, pilot or operations
template to an existing project. New workflows stay paused. Reapplying preserves dates.

Subscribe signed private repository hooks to pull_request, check_run, workflow_run and
deployment_status. The board shows checks under linked work items. Incoming PR events
associate head and merge commits with the PR. Deployments require a matching commit.
Only new events are collected. The webhook does not request GitHub credentials, run
jobs, or trigger deployments. Leave migration 0132 applied when rolling back the overlay.

## Dashboards and tools

Migration 0133 adds private per-project widget selections, document links, subscriptions,
GitHub issue mappings and curated progress pages. In Engineering use Cmd/Ctrl K to search
commands, navigate or search work. Open `/api/workspaces/<slug>/engineering/hub/` to
choose widgets and inspect open dependency chains. The highlighted chain sums inclusive
scheduled days or one day per undated item. Cycles and affected successors are flagged.

Project admins can link HTTPS documents on PLANE_APPFLOWY_HOST, publish a title,
summary and percentage to named verified accounts, and revoke the page. Blank viewers
allow a private preview. A viewer must pass the deployment's access policy and sign into
Plane. No project membership is granted. Portal content is independent of internal tasks.

The ten-minute refresh checks optional daily and Monday digests at or after 08:00 local
time. Unverified accounts confirm a project subscription with a one-time email code.
Slack incoming webhooks are encrypted with the instance key. Project admins can opt
into aggregate update, completion, blocker, deadline and release counts. No messages
are sent by default. Workflow previews support stale work (14 days), approaching due
dates (today through three days ahead) and failed linked checks or workflows.

For mapped private projects, the GitHub tab queues a new branch from the default branch
or connects an existing GitHub issue by number. Choose the authoritative initial title
and open/closed state. Later changes propagate in both directions. When both sides
diverge, choose the source again. Disconnecting removes the link without deleting the
branch or issue. A separate host process must implement the stdin bridge in
`plane/db/engineering_remote.py`. Keep credentials outside Plane. PR webhooks and
read-only discovery do not authorize writes.

### Repository catalog

With migration 0134, configure PLANE_GITHUB_WORKSPACE and PLANE_GITHUB_OPERATOR
(the workspace slug and trusted project administrator UUID) on the API and worker.
The host bridge supplies a catalog of repository full names and numeric GitHub IDs.
Plane caches it for 30 minutes. Only the operator can select a repository for an
issue or branch. A repository ID change suspends the link until reconnection.
Each item has a single repository. Disconnect before switching. Repository discovery
does not enroll projects in CI or create work items. Without an operator configured,
the existing PLANE_HOOKS project defaults remain available in the UI.

### Delivery checks

In the hub, Actions & reviews groups signed check, workflow and deployment events by
linked PR. Latest unassociated workflows and environments appear separately. The
private polling bridge may cache reduced review summaries at engineering-reviews:<project UUID>
for 30 minutes, keyed by PR URL. An approval applies only to its reviewed head.
The release view is advisory. It checks non-cancelled work by milestone, blockers,
PR state and current CI evidence. Unlinked work is counted separately from PR coverage.

Admins can create labeled tasks from four structured forms and apply three additional
project kits under Insights. Sprint summaries measure completion in the sprint window,
including carried work in scope. Median cycle time uses recorded starts only.
Automation history stores failure classes in the existing event log. Retry re-enters
the locked evaluator, retaining permission checks and the unique rule and issue constraint.

Set PLANE_CHECK_UPSTREAM=1 on the scheduled worker to check the public stable release
daily. Update the comparison base in upstream_report when changing the image base.
The report highlights sensitive paths and warns about truncated or divergent comparisons.
No upgrade or deploy is automatic. This overlay requires migration 0134.

### Inbox, schedule and project workflows

Migration 0135 adds project policies, personal capacity limits, workflow branches
and encrypted per-user Google calendar connections. Open Engineering → Inbox &
planning or use the native sidebar link. Work item details and quick previews fetch
a session-authenticated summary and link directly to the project workflow.

The schedule moves one project at a time. Dropping a bar or entering a date
previews the moves. Confirmation revalidates the dependency graph, authorizations
and original dates. Child items move only to avoid overlaps. Capacity counts daily
simultaneous assignments in visible projects, using five as the default limit.
Roles delegate specific Engineering actions to existing project members. They
cannot grant project membership or change native permissions. Custom types use
Plane issue types and ordered states. The advance action enforces the configured
path within Engineering. Native state editing remains available.

Reports store the latest scheduled project snapshot for authorized downloads.
PDF is a compact Western European text summary. Use CSV for full Unicode titles.
The Google Calendar connection is optional. Register the redirect URI displayed
on the Calendar page, enable the Calendar API and set PLANE_CALENDAR_CLIENT_ID
and PLANE_CALENDAR_CLIENT_SECRET in the API and worker environments. Each
authorization creates a secondary calendar for that user and project with the
calendar.app.created scope. Open work with due dates is synchronized every ten
minutes, up to 40 changed events per pass. Disconnecting forgets the credential
and leaves the calendar intact. No Google events are imported.
