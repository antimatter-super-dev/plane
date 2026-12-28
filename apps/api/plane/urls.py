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

handler404 = "plane.app.views.error_404.custom_404_view"

urlpatterns = [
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
