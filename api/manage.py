#!/usr/bin/env python
"""Django command line of the fuel prices API (docs/api.md).

Usage:
    python api/manage.py runserver          # development server on 127.0.0.1:8000
    python api/manage.py check --deploy
"""

import os
import sys

if __name__ == "__main__":
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "fuelapi.settings")
    from django.core.management import execute_from_command_line

    execute_from_command_line(sys.argv)
