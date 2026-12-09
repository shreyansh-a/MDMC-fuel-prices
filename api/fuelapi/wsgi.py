"""WSGI entry point, e.g. gunicorn --chdir api fuelapi.wsgi.

The road network of /api/optimal is loaded here, before gunicorn (with --preload)
starts its workers, so that they share it instead of loading one each.
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "fuelapi.settings")
application = get_wsgi_application()

from prices import routing  # noqa: E402  (needs the settings above)

routing.warm_up()
