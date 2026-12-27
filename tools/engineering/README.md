# Engineering dashboard for Plane Community v1.5.3

This branch extends the Django API and Celery worker. The web frontend can stay on v1.5.3.
Test on a separate instance with a database backup before upgrading. Build the API, migrator,
worker and beat from the same revision, run migrations, then start those services. Migration
`db.0126_engineering_item` adds one table. Reversing it deletes the extension's data.
Regular work items, links and state changes made by the worker remain in Plane.

Sign in to Plane and visit `/api/workspaces/<slug>/engineering/` directly. Active members and
admins of both the workspace and project can read and edit. Expand a row to edit settings.
The page lives outside the main navigation. Search by project identifier or title.
Summary counts cover all accessible projects regardless of the current filter.

## Work item settings

- Store up to 32 named text fields per item. Saving replaces the whole field map.
- Set a daily, weekly, monthly, quarterly or yearly cadence. Every ten minutes the worker
  checks for completed recurring items. It creates a single successor in a backlog or
  unstarted state and transfers the cadence. It copies the title, description, priority,
  labels and text fields. Assignments, modules, links and comments stay on the original.
  Dates advance from the target date, skipping missed intervals in the project timezone.
  Without a target date, the first run uses the current local date as the anchor.
- Paste a GitHub PR URL. Every ten minutes the worker checks GitHub and adds a Plane link
  after a successful lookup. An open PR moves backlog and unstarted items to a started
  state. Enable completion before merge detection to move the item to a completed state
  on merge. Cancelled items stay cancelled. Unlinking stops polling and keeps link history.
  Only one PR is tracked at a time. There is no repository discovery or inbound webhook.
- Public PRs use anonymous GitHub requests by default. For private repositories, set
  `PLANE_GITHUB_REPO_<KEY>` to `owner/repo` and `PLANE_GITHUB_TOKEN_<KEY>` to a read-only
  pull request token in the worker environment. KEY is the uppercase project UUID with
  hyphens replaced by underscores. Use one repository per project. Every eligible project
  member can see linked PR status. Failed requests are retried on the next scheduled run.
  Check worker logs for rate limits. Direct worker writes do not emit Plane activity events.

## API and MCP

Use the existing X-API-Key header with `/api/v1/workspaces/<slug>/engineering/`.
GET lists 50 items per page with optional `q`, `page` and `scope` (open, all, recurring, review).
Append `<item-uuid>/` to GET one item or PATCH a subset of its settings.

```json
{
  "fields": {"Environment": "Staging"},
  "cadence": "monthly",
  "pull_request": "https://github.com/example/demo/pull/42",
  "complete_on_merge": false
}
```

For an additional stdio MCP server run `uv run --script tools/engineering/server.py` from
the repository root. Provide PLANE_BASE_URL (origin), PLANE_WORKSPACE (slug) and PLANE_API_KEY
in its environment. For Cloudflare Access, also provide CF_ACCESS_CLIENT_ID and
CF_ACCESS_CLIENT_SECRET. Keep all credentials outside version control.

Tools are `engineering_dashboard`, `engineering_item`, `set_engineering_fields`,
`set_recurrence` and `track_pull_request`. An empty cadence or PR URL disables tracking.

## Local verification

From apps/api with the repository's pinned uv, test database and Redis configured, run
`RUN_ENGINEERING_MCP=1 uv run pytest plane/tests/unit/test_engineering.py`.
The opt-in test starts the MCP server over stdio against Django's temporary live server.
GitHub responses are mocked. The test suite requires no GitHub credentials.
