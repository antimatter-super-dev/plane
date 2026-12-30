# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""plane URL Configuration"""

from django.apps import apps
from django.conf import settings
from django.urls import include, path, re_path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)

from plane.api.views.engineering import Board, BoardRules, DashboardAPI, EngineeringAPI, RulesAPI

from plane.api.views.desk import Desk
from plane.api.views.hub import Hub, Portal
from plane.api.views.insights import Insights
from plane.api.views.github_events import github_event
from plane.api.views.planning import PlanningAPI, PlanningBoard

handler404 = "plane.app.views.error_404.custom_404_view"

urlpatterns = [
    path("api/workspaces/<slug:slug>/engineering/desk/", Desk.as_view(), name="desk"),
    path("api/workspaces/<slug:slug>/engineering/hub/", Hub.as_view(), name="engineering-hub"),
    path("api/engineering/progress/<uuid:pk>/", Portal.as_view(), name="client-progress"),
    path("api/workspaces/<slug:slug>/engineering/insights/", Insights.as_view(), name="insights"),
    path("api/engineering/github/", github_event),
    path("api/workspaces/<slug:slug>/engineering/rules/", BoardRules.as_view(), name="engineering-rules"),
    path("api/v1/workspaces/<slug:slug>/engineering/rules/", RulesAPI.as_view()),
    path("api/workspaces/<slug:slug>/engineering/", Board.as_view(http_method_names=["get"]), name="engineering-board"),
    path(
        "api/workspaces/<slug:slug>/engineering/<uuid:pk>/",
        Board.as_view(http_method_names=["post"]),
        name="engineering-edit",
    ),
    path("api/v1/workspaces/<slug:slug>/engineering/", DashboardAPI.as_view()),
    path("api/v1/workspaces/<slug:slug>/engineering/<uuid:pk>/", EngineeringAPI.as_view()),
    path("api/", include("plane.app.urls")),
    path("api/public/", include("plane.space.urls")),
    path("api/instances/", include("plane.license.urls")),
    path("api/v1/", include("plane.api.urls")),
    path("auth/", include("plane.authentication.urls")),
    path("", include("plane.web.urls")),
]

for section, methods in {
    "sprints": ["get", "post"],
    "time": ["get", "post"],
    "releases": ["get", "post"],
    "portfolio": ["get"],
    "roadmap": ["get"],
    "milestones": ["post"],
    "assign": ["post"],
    "agents": ["get", "post"],
}.items():
    for prefix, view in [("api", PlanningBoard), ("api/v1", PlanningAPI)]:
        urlpatterns.insert(
            0,
            path(
                f"{prefix}/workspaces/<slug:slug>/engineering/{section}/",
                view.as_view(http_method_names=methods),
                {"section": section},
                name=("planning-" if view == PlanningBoard else "planning-api-") + section,
            ),
        )

if settings.ENABLE_DRF_SPECTACULAR:
    urlpatterns += [
        path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
        path(
            "api/schema/swagger-ui/",
            SpectacularSwaggerView.as_view(url_name="schema"),
            name="swagger-ui",
        ),
        path(
            "api/schema/redoc/",
            SpectacularRedocView.as_view(url_name="schema"),
            name="redoc",
        ),
    ]

if settings.DEBUG and apps.is_installed("debug_toolbar"):
    try:
        import debug_toolbar

        urlpatterns = [re_path(r"^__debug__/", include(debug_toolbar.urls))] + urlpatterns
    except ImportError:
        pass
