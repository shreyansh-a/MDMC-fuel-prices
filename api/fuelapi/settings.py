"""Settings of the fuel prices API, from FUEL_PRICES_* environment variables.

The API only reads the relational database (docs/relational_db.md): it has no
Django apps that need tables of their own (no admin, auth or sessions) and runs
every query in a read-only transaction. Variables:

  FUEL_PRICES_API_DATABASE_URL   connection string, URI or key=value (default: FUEL_PRICES_DATABASE_URL,
                                 else postgresql:///fuel_prices); a missing password is read from PGPASSWORD
  FUEL_PRICES_SCHEMA             schema to read (default fuel_prices_relational)
  FUEL_PRICES_API_SECRET_KEY     Django secret key (default: a random one per process; nothing is signed)
  FUEL_PRICES_API_ALLOWED_HOSTS  host names, space separated (default: localhost 127.0.0.1)
  FUEL_PRICES_API_DEBUG          1 for Django's debug pages (never in production)
  FUEL_PRICES_UI_TILE_URL        map tiles of the web page, a Leaflet URL template
                                 (default: OpenStreetMap, https://tile.openstreetmap.org/{z}/{x}/{y}.png)
  FUEL_PRICES_UI_TILE_ATTRIBUTION  credit shown on the map (default: OpenStreetMap's)
  FUEL_PRICES_GEOCODER_URL       address suggestions of /api/geocode, a Photon API
                                 (default: https://photon.komoot.io/api/)
  FUEL_PRICES_GEOCODER_BBOX      area searched, min_lon,min_lat,max_lon,max_lat (default: Italy)
  FUEL_PRICES_NOMINATIM_URL      search of Enter in the address bar
                                 (default: https://nominatim.openstreetmap.org/search)
  FUEL_PRICES_ROAD_GRAPH         road network of /api/optimal (default: data/osm/fvg_drive.graphml
                                 of the repository, written by `python src/optimal_station.py download-map`)
"""

import os
import secrets
from pathlib import Path

from psycopg.conninfo import conninfo_to_dict

BASE_DIR = Path(__file__).resolve().parent.parent


def _env(name: str, default: str = "") -> str:
    return os.environ.get(f"FUEL_PRICES_{name}") or default


SECRET_KEY = _env("API_SECRET_KEY") or secrets.token_urlsafe(50)
DEBUG = _env("API_DEBUG") == "1"
ALLOWED_HOSTS = _env("API_ALLOWED_HOSTS", "localhost 127.0.0.1").split()

INSTALLED_APPS = ["prices"]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
# GET-only API without forms, cookies or sessions: no CSRF middleware to need.
# HTTPS (security.W004, W008) is the job of the reverse proxy in front (docs/server.md).
SILENCED_SYSTEM_CHECKS = ["security.W003"]
ROOT_URLCONF = "fuelapi.urls"
WSGI_APPLICATION = "fuelapi.wsgi.application"
TEMPLATES: list = []

SCHEMA = _env("SCHEMA", "fuel_prices_relational")
_db = conninfo_to_dict(_env("API_DATABASE_URL") or _env("DATABASE_URL") or "postgresql:///fuel_prices")
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": _db.get("dbname", "fuel_prices"),
        "USER": _db.get("user", ""),
        "PASSWORD": _db.get("password", ""),
        "HOST": _db.get("host", ""),
        "PORT": _db.get("port", ""),
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {"options": f"-c search_path={SCHEMA} -c default_transaction_read_only=on"},
    }
}

USE_TZ = True
TIME_ZONE = "Europe/Rome"
LANGUAGE_CODE = "en"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
APPEND_SLASH = False

SECURE_CONTENT_TYPE_NOSNIFF = True
# Tile servers such as OpenStreetMap's need the page's origin in the Referer of tile
# requests; Django's default ("same-origin") would leave it out.
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"

UI_TILE_URL = _env("UI_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
UI_TILE_ATTRIBUTION = _env(
    "UI_TILE_ATTRIBUTION",
    '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors')
GEOCODER_URL = _env("GEOCODER_URL", "https://photon.komoot.io/api/")
GEOCODER_BBOX = _env("GEOCODER_BBOX", "6.6,35.4,18.6,47.1")
NOMINATIM_URL = _env("NOMINATIM_URL", "https://nominatim.openstreetmap.org/search")
ROAD_GRAPH = _env("ROAD_GRAPH", str(BASE_DIR.parent / "data" / "osm" / "fvg_drive.graphml"))
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "INFO"},
}
