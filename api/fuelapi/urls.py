"""URLs: the API under /api/ (docs/api.md)."""

from django.urls import include, path

urlpatterns = [path("api/", include("prices.urls"))]
