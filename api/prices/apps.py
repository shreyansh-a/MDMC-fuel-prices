"""The prices app: read-only views of the relational database."""

from django.apps import AppConfig


class PricesConfig(AppConfig):
    """App configuration."""

    name = "prices"
    default_auto_field = "django.db.models.BigAutoField"
