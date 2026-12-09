"""WSGI entry point, e.g. gunicorn --chdir api fuelapi.wsgi."""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "fuelapi.settings")
application = get_wsgi_application()
