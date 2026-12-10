"""The map page (api/prices/ui/index.html): search prices by day, fuel and area.

The page is static apart from the map tiles' URL and credit (settings
UI_TILE_URL, UI_TILE_ATTRIBUTION); its script reads the JSON API. The
Content-Security-Policy lets it load only its own files, the API and the tiles.
"""

from __future__ import annotations

import functools
import html
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.views.decorators.http import require_safe
from django.views.static import serve

UI_DIR = Path(__file__).resolve().parent / "ui"


def tile_origin(url: str) -> str:
    """The origin of a tile URL template, for the CSP: {s}.tile.example.org -> *.tile.example.org."""
    parts = urlsplit(url)
    host = parts.netloc.replace("{s}", "*")
    host = "*." + host.split(".", 1)[1] if "{" in host else host
    return f"{parts.scheme}://{host}"


@functools.cache
def _page(tile_url: str, attribution: str) -> str:
    template = (UI_DIR / "index.html").read_text(encoding="utf-8")
    return (template.replace("{tile_url}", html.escape(tile_url))
            .replace("{tile_attribution}", html.escape(attribution)))


@require_safe
def index(request: HttpRequest) -> HttpResponse:
    """The map page."""
    response = HttpResponse(_page(settings.UI_TILE_URL, settings.UI_TILE_ATTRIBUTION))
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
def static(request: HttpRequest, path: str) -> HttpResponse:
    """A file of the page (app.js, app.css, Leaflet). The browser checks it is still current
    on every load (a cheap 304 Not Modified), so a new version is used at once."""
    response = serve(request, path, document_root=UI_DIR)
    response["Cache-Control"] = "no-cache"
    return response
