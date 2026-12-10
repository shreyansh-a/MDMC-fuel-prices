"""The pages: the map (api/prices/ui/index.html), to search prices by day, fuel and area,
and the price trends (insights.html), monthly prices by province since 2015.

The page is static apart from the map tiles' URL and credit (settings
UI_TILE_URL, UI_TILE_ATTRIBUTION); its script reads the JSON API. The
Content-Security-Policy lets it load only its own files, the API and the tiles.
Their links to the scripts and app.css carry a hash of their content (?v=), so a browser
fetches a new version at once instead of running the copy in its cache.
"""

from __future__ import annotations

import functools
import hashlib
import html
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.views.decorators.http import require_safe

UI_DIR = Path(__file__).resolve().parent / "ui"
VERSIONED = ["app.js", "app.css", "insights.js"]  # linked with ?v={version}


def tile_origin(url: str) -> str:
    """The origin of a tile URL template, for the CSP: {s}.tile.example.org -> *.tile.example.org."""
    parts = urlsplit(url)
    host = parts.netloc.replace("{s}", "*")
    host = "*." + host.split(".", 1)[1] if "{" in host else host
    return f"{parts.scheme}://{host}"


@functools.cache
def _page(name: str, tile_url: str, attribution: str) -> str:
    template = (UI_DIR / f"{name}.html").read_text(encoding="utf-8")
    version = hashlib.sha256(b"".join((UI_DIR / f).read_bytes() for f in VERSIONED)).hexdigest()
    return (template.replace("{tile_url}", html.escape(tile_url))
            .replace("{tile_attribution}", html.escape(attribution))
            .replace("{version}", version[:12]))


def _response(name: str) -> HttpResponse:
    response = HttpResponse(_page(name, settings.UI_TILE_URL, settings.UI_TILE_ATTRIBUTION))
    response["Content-Security-Policy"] = "; ".join([
        "default-src 'self'",
        f"img-src 'self' data: {tile_origin(settings.UI_TILE_URL)}",
        "style-src 'self'",
        "script-src 'self'",
        "connect-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'none'",
        "form-action 'none'",
    ])
    response["Cache-Control"] = "no-cache"
    return response


@require_safe
def index(request: HttpRequest) -> HttpResponse:
    """The map page."""
    return _response("index")


@require_safe
def insights(request: HttpRequest) -> HttpResponse:
    """The price trends page."""
    return _response("insights")
