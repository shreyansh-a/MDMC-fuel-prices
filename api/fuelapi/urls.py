"""URLs: the map page at / (api/prices/ui/), the API under /api/ (docs/api.md)."""

from django.urls import include, path, re_path
from django.views.static import serve

from prices import ui

urlpatterns = [
    path("", ui.index, name="index"),
    # a few small files: served by Django itself, no collectstatic or web server needed
    re_path(r"^ui/(?P<path>.+)$", serve, {"document_root": ui.UI_DIR}),
    path("api/", include("prices.urls")),
]
