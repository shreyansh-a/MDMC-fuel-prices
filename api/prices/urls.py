"""URLs of the prices app, under /api/ (docs/api.md)."""

from django.urls import path

from . import views

urlpatterns = [
    path("health", views.health, name="health"),
    path("dates", views.dates, name="dates"),
    path("fuels", views.fuels, name="fuels"),
    path("prices", views.prices, name="prices"),
    path("optimal", views.optimal, name="optimal"),
    path("geocode", views.geocode_view, name="geocode"),
    path("insights", views.insights_view, name="insights"),
    path("stations/<int:station_id>", views.station, name="station"),
    path("stations/<int:station_id>/prices", views.station_prices, name="station-prices"),
]
