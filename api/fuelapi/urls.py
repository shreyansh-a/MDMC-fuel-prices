"""URLs: the map page at / (api/prices/ui/), the API under /api/ (docs/api.md)."""

from django.urls import include, path, re_path

from prices import ui

urlpatterns = [
    path("", ui.index, name="index"),
    # a few small files: served by Django itself, no collectstatic or web server needed
    re_path(r"^ui/(?P<path>.+)$", ui.static, name="ui-file"),
    path("api/", include("prices.urls")),
]
